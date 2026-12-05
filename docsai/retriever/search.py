from typing import List, Tuple, Dict
import hashlib
import logging

import chromadb
from chromadb.config import Settings
from rank_bm25 import BM25Okapi
import numpy as np

log = logging.getLogger(__name__)

# Reciprocal Rank Fusion constant (the conventional value). A chunk's fused
# score is the sum over both rankings of 1 / (RRF_K + rank).
RRF_K = 60

_embedders: Dict[str, object] = {}
# chroma path -> (fingerprint of ids, ids, docs, metadatas, BM25 index or None)
_corpus_cache: Dict[str, tuple] = {}


def _get_embedder(hf_name: str):
    """Load the embedding model once per process instead of once per query."""
    if hf_name not in _embedders:
        from sentence_transformers import SentenceTransformer
        _embedders[hf_name] = SentenceTransformer(hf_name)
    return _embedders[hf_name]


def _load_corpus(coll, cache_key: str):
    """Return (ids, docs, metadatas, bm25) for the WHOLE collection.

    BM25 needs every chunk's text, so the full corpus is read once and reused
    until the set of chunk ids changes (ids embed a content hash, so a re-ingest
    that changes text changes the fingerprint).
    """
    ids = coll.get(include=[])["ids"]
    fingerprint = hashlib.sha1("\n".join(sorted(ids)).encode("utf-8")).hexdigest()
    cached = _corpus_cache.get(cache_key)
    if cached and cached[0] == fingerprint:
        return cached[1:]

    res = coll.get(include=["documents", "metadatas"])
    ids = res.get("ids") or []
    docs = [d or "" for d in (res.get("documents") or [])]
    metadatas = [m or {} for m in (res.get("metadatas") or [{}] * len(ids))]
    tokenized = [d.split() for d in docs]
    bm25 = BM25Okapi(tokenized) if any(tokenized) else None
    fingerprint = hashlib.sha1("\n".join(sorted(ids)).encode("utf-8")).hexdigest()
    _corpus_cache[cache_key] = (fingerprint, ids, docs, metadatas, bm25)
    return ids, docs, metadatas, bm25


def _bm25_rank(bm25, query: str, top_k: int) -> List[int]:
    """Indices of the best keyword matches; chunks sharing no term are left out."""
    if bm25 is None:
        return []
    scores = bm25.get_scores(query.split())
    order = np.argsort(scores)[::-1][:top_k]
    return [int(i) for i in order if scores[i] > 0]


def _vector_rank(coll, query: str, top_k: int, embedder) -> List[str]:
    """Ids of the nearest chunks, from Chroma's vector index.

    The query is encoded the same way the ingestion paths encode documents.
    """
    qv = embedder.encode([query], show_progress_bar=False)[0]
    res = coll.query(query_embeddings=[np.asarray(qv).tolist()], n_results=top_k, include=["distances"])
    return list((res.get("ids") or [[]])[0])


def _rrf(rankings: List[List[str]], top_k: int) -> List[str]:
    scores: Dict[str, float] = {}
    for ranking in rankings:
        for rank, cid in enumerate(ranking, start=1):
            scores[cid] = scores.get(cid, 0.0) + 1.0 / (RRF_K + rank)
    return sorted(scores, key=scores.get, reverse=True)[:top_k]


def search(cfg: Dict, paths: Dict, question: str) -> List[Tuple[str, str, Dict]]:
    client = chromadb.Client(Settings(is_persistent=True, persist_directory=str(paths["chroma"])))
    coll = client.get_or_create_collection("docs")

    count = coll.count()
    if count == 0:
        return []

    ids, docs, metadatas, bm25 = _load_corpus(coll, str(paths["chroma"]))
    if not ids:
        return []

    k_bm25 = cfg["retrieval"]["k_bm25"]
    k_embed = cfg["retrieval"]["k_embed"]
    combine_top_k = cfg["retrieval"]["combine_top_k"]

    bm_ids = [ids[i] for i in _bm25_rank(bm25, question, min(k_bm25, len(ids)))]

    try:
        embedder = _get_embedder(cfg["model"]["embedding"]["hf_name"])
        em_ids = _vector_rank(coll, question, min(k_embed, len(ids)), embedder)
    except Exception as e:
        # Typically a collection whose stored vectors were not produced by the
        # configured model (wrong dimension). Say so rather than quietly
        # presenting keyword-only results as hybrid.
        log.warning(
            "Vector search failed (%s: %s); returning keyword-only results. "
            "If this is a dimension mismatch, clear the profile's vector store "
            "(scripts/clear_chroma.py) and re-ingest.", type(e).__name__, e,
        )
        em_ids = []

    by_id = {cid: i for i, cid in enumerate(ids)}
    merged = [cid for cid in _rrf([bm_ids, em_ids], len(bm_ids) + len(em_ids)) if cid in by_id]
    return [(cid, docs[by_id[cid]], metadatas[by_id[cid]]) for cid in merged[:combine_top_k]]
