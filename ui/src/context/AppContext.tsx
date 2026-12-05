import { useState, useEffect, useCallback, type ReactNode } from 'react';
import type { Profile } from '../api/types';
import { listProfiles, switchProfile } from '../api/profiles';
import { AppContext } from './useAppContext';

export function AppProvider({ children }: { children: ReactNode }) {
  const [activeProfile, setActiveProfileState] = useState('');
  const [profiles, setProfiles] = useState<Profile[]>([]);
  const [isConnected, setIsConnected] = useState(false);

  // Store a fetched list; if no profile is active yet, default to the first.
  const applyProfiles = useCallback((list: Profile[]) => {
    setProfiles(list);
    setActiveProfileState(current => current || (list[0]?.name ?? ''));
  }, []);

  const refreshProfiles = useCallback(async () => {
    try {
      const res = await listProfiles();
      applyProfiles(res.profiles);
    } catch {
      setProfiles([]);
    }
  }, [applyProfiles]);

  const handleSetActiveProfile = useCallback(async (name: string) => {
    try {
      await switchProfile(name);
      setActiveProfileState(name);
    } catch (err) {
      console.error('Failed to switch profile:', err);
    }
  }, []);

  // Initial load. State is only set from the promise callbacks, never
  // synchronously in the effect body.
  useEffect(() => {
    let cancelled = false;
    listProfiles()
      .then(res => { if (!cancelled) applyProfiles(res.profiles); })
      .catch(() => { if (!cancelled) setProfiles([]); });
    return () => { cancelled = true; };
  }, [applyProfiles]);

  return (
    <AppContext.Provider value={{
      activeProfile,
      setActiveProfile: handleSetActiveProfile,
      profiles,
      refreshProfiles,
      isConnected,
      setIsConnected,
    }}>
      {children}
    </AppContext.Provider>
  );
}
