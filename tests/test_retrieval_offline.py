"""
Offline regression tests for retrieval and OpenAPI ingestion.

Unlike the other scripts in this folder, these need no running server, no
Ollama and no embedding model download: a tiny deterministic embedder stands in
for sentence-transformers.

    python tests/test_retrieval_offline.py
"""
import sys
import tempfile
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

CONCEPTS = [
    ("refund", "reimburse"),      # dim 0: same meaning, no shared token
    ("webhook", "callback"),      # dim 1
    ("pet", "petid"),             # dim 2
]
DIM = len(CONCEPTS) + 1           # last dim = "everything else"


class FakeEmbedder:
    """Maps text to a concept axis, so synonyms are close and keywords are irrelevant."""

    def encode(self, texts, **_kwargs):
        out = np.zeros((len(texts), DIM), dtype=np.float32)
        for row, text in enumerate(texts):
            words = set(text.lower().replace("(", " ").replace(")", " ").split())
            hits = [i for i, group in enumerate(CONCEPTS) if words & set(group)]
            for i in hits:
                out[row, i] = 1.0
            if not hits:
                out[row, DIM - 1] = 1.0
            out[row] /= np.linalg.norm(out[row])
        return out


def _patch_embedder():
    from docsai.retriever import search, ingest
    fake = FakeEmbedder()
    search._get_embedder = lambda name: fake
    ingest._get_embedder = lambda name: fake
    return fake


CFG = {
    "retrieval": {"k_bm25": 40, "k_embed": 40, "combine_top_k": 10},
    "ingest": {"chunk_tokens": 800, "chunk_overlap": 120, "min_text_len": 20},
    "model": {"embedding": {"hf_name": "fake"}},
}


def _build_collection(chroma_dir: Path, fake: FakeEmbedder):
    import chromadb
    from chromadb.config import Settings

    client = chromadb.Client(Settings(is_persistent=True, persist_directory=str(chroma_dir)))
    coll = client.get_or_create_collection("docs")
    # 300 filler chunks that all mention "customer", so a keyword query for
    # "customer" has far more than combine_top_k BM25 hits.
    texts = [f"filler chunk number {i} about a customer account and billing" for i in range(300)]
    texts[5] = "refund policy: money is returned within ten days"       # semantic target
    # Weaker semantic neighbours of "refund"/"reimburse" (they also sit on the
    # webhook axis), so the vector ranking has a real order behind its top hit.
    for i in range(100, 150):
        texts[i] = f"note {i}: a refund triggers a webhook"
    texts[250] = "the zebracorn setting controls retry backoff"         # past the old 200 cap
    ids = [f"c{i:03d}" for i in range(300)]
    coll.add(
        ids=ids,
        documents=texts,
        metadatas=[{"source_url": f"https://example.test/{i}"} for i in range(300)],
        embeddings=fake.encode(texts).tolist(),
    )


def test_search_sees_whole_corpus(paths):
    from docsai.retriever.search import search
    results = search(CFG, paths, "zebracorn")
    assert "c250" in [r[0] for r in results], "chunk past position 200 was not searchable"
    doc_id, text, meta = results[0]
    assert doc_id == "c250" and "zebracorn" in text and meta["source_url"].endswith("/250")


def test_embedding_hits_survive_fusion(paths):
    from docsai.retriever.search import search
    # "reimburse" shares no token with chunk 5 ("refund ..."); only the vector
    # index can find it. "customer" gives BM25 hundreds of competing hits.
    results = search(CFG, paths, "reimburse customer")
    got = [r[0] for r in results]
    assert "c005" in got, f"embedding-only match was crowded out by keyword hits: {got}"
    assert len(results) == CFG["retrieval"]["combine_top_k"]
    assert any("customer" in r[1] for r in results), "keyword hits should still be present"


SPEC = """
openapi: 3.0.0
info: {title: Petstore, version: "1.0"}
paths:
  /pet/{petId}:
    parameters:
      - {name: petId, in: path, required: true, schema: {type: integer}, description: ID of pet to return}
    get:
      operationId: getPetById
      summary: Find pet by ID
      description: Returns a single pet from the store by its numeric identifier.
      tags: [pet]
      responses:
        "200":
          description: successful operation
          content:
            application/json:
              schema: {$ref: "#/components/schemas/Pet"}
        "404": {description: Pet not found}
  /pet:
    post:
      summary: Add a new pet to the store
      requestBody:
        required: true
        content:
          application/json:
            schema: {$ref: "#/components/schemas/Pet"}
      responses:
        "405": {description: Invalid input}
components:
  schemas:
    Pet:
      type: object
      required: [name]
      properties:
        id: {type: integer}
        name: {type: string, description: Display name of the pet}
        friends:
          type: array
          items: {$ref: "#/components/schemas/Pet"}
"""


def test_load_openapi(tmp: Path):
    from docsai.retriever.openapi_loader import load_openapi
    spec_file = tmp / "petstore.yaml"
    spec_file.write_text(SPEC, encoding="utf-8")
    docs = load_openapi([str(spec_file)])
    assert set(docs) == {"petstore.yaml#GET /pet/{petId}", "petstore.yaml#POST /pet"}, set(docs)
    get_md = docs["petstore.yaml#GET /pet/{petId}"]
    for needle in ("GET /pet/{petId}", "Find pet by ID", "getPetById", "petId", "path",
                   "200", "404", "Pet not found", "Display name of the pet"):
        assert needle in get_md, f"{needle!r} missing from:\n{get_md}"
    assert "Request body" in docs["petstore.yaml#POST /pet"]


def test_openapi_ingest_end_to_end(tmp: Path):
    import chromadb
    from chromadb.config import Settings
    from docsai.retriever.ingest import ingest_profile
    from docsai.retriever.search import search

    base = tmp / "profile"
    paths = {"base": base, "chroma": base / "chroma", "cache": base / "cache"}
    paths["chroma"].mkdir(parents=True)
    (base / "petstore.yaml").write_text(SPEC, encoding="utf-8")
    cfg = {**CFG, "source": {"type": "openapi", "files": ["petstore.yaml"]}}

    ingest_profile("petstore", cfg, paths)

    client = chromadb.Client(Settings(is_persistent=True, persist_directory=str(paths["chroma"])))
    coll = client.get_collection("docs")
    assert coll.count() == 2, coll.count()
    stored = coll.get(include=["embeddings"])["embeddings"]
    assert len(stored[0]) == DIM, "chunks must be embedded with the profile's model, not Chroma's default"

    results = search(cfg, paths, "find pet by id")
    assert results and results[0][2]["source_url"] == "petstore.yaml#GET /pet/{petId}", results[:1]


def main():
    fake = _patch_embedder()
    failures = 0
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
        tmp = Path(d)
        paths = {"chroma": tmp / "chroma"}
        paths["chroma"].mkdir()
        _build_collection(paths["chroma"], fake)
        tests = [
            (test_search_sees_whole_corpus, paths),
            (test_embedding_hits_survive_fusion, paths),
            (test_load_openapi, tmp),
            (test_openapi_ingest_end_to_end, tmp),
        ]
        for fn, arg in tests:
            try:
                fn(arg)
                print(f"PASS  {fn.__name__}")
            except Exception as e:  # report every failure, not just the first
                failures += 1
                print(f"FAIL  {fn.__name__}: {type(e).__name__}: {e}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
