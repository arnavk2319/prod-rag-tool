import { useSyncExternalStore } from 'react';

export const NARROW_QUERY = '(max-width: 767px)';

export function useMediaQuery(query: string): boolean {
  return useSyncExternalStore(
    (onChange) => {
      const mql = window.matchMedia(query);
      mql.addEventListener('change', onChange);
      return () => mql.removeEventListener('change', onChange);
    },
    () => window.matchMedia(query).matches,
    () => false,
  );
}

/** True below 768px: tabs collapse to a menu, the drawer becomes a full-screen sheet. */
export function useIsNarrow(): boolean {
  return useMediaQuery(NARROW_QUERY);
}
