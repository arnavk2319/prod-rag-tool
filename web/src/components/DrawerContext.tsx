import { createContext, useContext } from 'react';
import type { Versions } from '../api/queries';

export interface SourceRef {
  documentId: string;
  chunkId: string;
  span: { start: number; end: number };
}

export interface TraceRef {
  chatId: string;
  messageId: string;
  versions: Versions;
}

export interface DrawerApi {
  /** Open the Source tab; `opener` gets focus back when the drawer closes. */
  openSource: (ref: SourceRef, opener: HTMLElement | null) => void;
  openTrace: (ref: TraceRef, opener: HTMLElement | null) => void;
  closeDrawer: () => void;
}

export const DrawerContext = createContext<DrawerApi | null>(null);

export function useDrawer(): DrawerApi {
  const ctx = useContext(DrawerContext);
  if (!ctx) throw new Error('useDrawer must be used inside the Console shell');
  return ctx;
}
