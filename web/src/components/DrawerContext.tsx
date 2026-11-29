import { createContext, useContext } from 'react';
import type { ReactNode } from 'react';

export interface DrawerApi {
  openDrawer: (title: string, content: ReactNode) => void;
  closeDrawer: () => void;
}

export const DrawerContext = createContext<DrawerApi | null>(null);

export function useDrawer(): DrawerApi {
  const ctx = useContext(DrawerContext);
  if (!ctx) throw new Error('useDrawer must be used inside the Console shell');
  return ctx;
}
