import { useAppContext } from '../context/useAppContext';

export function useProfiles() {
  const { profiles, refreshProfiles, activeProfile, setActiveProfile } = useAppContext();
  return { profiles, refreshProfiles, activeProfile, setActiveProfile };
}
