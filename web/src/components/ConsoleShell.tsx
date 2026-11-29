import { useCallback, useMemo, useState, type ReactNode } from 'react';
import { Outlet } from 'react-router';
import { isAdmin, useMe } from '../api/queries';
import { Drawer } from './Drawer';
import { DrawerContext } from './DrawerContext';
import { Footer } from './Footer';
import { TabNav } from './TabNav';

interface DrawerState {
  title: string;
  content: ReactNode;
}

export function ConsoleShell() {
  const me = useMe();
  const admin = isAdmin(me.data?.roles);
  const [drawer, setDrawer] = useState<DrawerState | null>(null);
  const closeDrawer = useCallback(() => setDrawer(null), []);
  const api = useMemo(
    () => ({ openDrawer: (title: string, content: ReactNode) => setDrawer({ title, content }), closeDrawer }),
    [closeDrawer],
  );

  return (
    <DrawerContext.Provider value={api}>
      <div className="flex min-h-screen flex-col bg-canvas font-sans text-ink">
        <header className="flex items-center gap-4 border-b border-hairline bg-panel px-5 py-2.5">
          <span className="font-semibold">RAG Console</span>
          <TabNav admin={admin} />
          <span className="flex-1" />
          {me.data && (
            <span className="rounded-full bg-accent-soft px-2.5 py-0.5 text-sm font-medium text-accent-soft-ink">
              {me.data.roles.join(', ')} &middot; {me.data.tenant_id}
            </span>
          )}
        </header>
        <div className={`mx-auto grid w-full max-w-[1400px] flex-1 gap-4 p-4 ${drawer ? 'md:grid-cols-[minmax(0,1fr)_380px]' : ''}`}>
          <main id="main" className="min-w-0">
            <Outlet context={{ admin, meLoading: me.isLoading }} />
          </main>
          <Drawer open={!!drawer} title={drawer?.title ?? ''} onClose={closeDrawer}>
            {drawer?.content}
          </Drawer>
        </div>
        <Footer />
      </div>
    </DrawerContext.Provider>
  );
}
