import { createContext, useContext } from 'react';
import type { Profile } from '../api/types';

export interface AppContextValue {
  activeProfile: string;
  setActiveProfile: (name: string) => Promise<void>;
  profiles: Profile[];
  refreshProfiles: () => Promise<void>;
  isConnected: boolean;
  setIsConnected: (v: boolean) => void;
}

export const AppContext = createContext<AppContextValue | null>(null);

export function useAppContext() {
  const ctx = useContext(AppContext);
  if (!ctx) throw new Error('useAppContext must be inside AppProvider');
  return ctx;
}
