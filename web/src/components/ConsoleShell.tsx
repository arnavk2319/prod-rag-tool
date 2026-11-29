import { useCallback, useMemo, useState } from 'react';
import { Outlet } from 'react-router';
import { markUnauthorized } from '../api/auth';
import { isAdmin, useMe } from '../api/queries';
import { Drawer } from './Drawer';
import { DrawerContext, type SourceRef, type TraceRef } from './DrawerContext';
import { Footer } from './Footer';
import { SourcePane } from './SourcePane';
import { TabNav } from './TabNav';
import { TracePane } from './TracePane';

interface DrawerState {
  tab: 'source' | 'trace';
  source: SourceRef | null;
  trace: TraceRef | null;
}

export function ConsoleShell() {
  const me = useMe();
  const admin = isAdmin(me.data?.roles);
  const [drawer, setDrawer] = useState<DrawerState | null>(null);
  const [openCount, setOpenCount] = useState(0);
  const [opener, setOpener] = useState<HTMLElement | null>(null);

  const closeDrawer = useCallback(() => {
    setDrawer(null);
    if (opener?.isConnected) opener.focus();
  }, [opener]);

  const api = useMemo(
    () => ({
      openSource: (source: SourceRef, el: HTMLElement | null) => {
        setDrawer((d) => ({ tab: 'source', source, trace: d?.trace ?? null }));
        setOpener(el);
        setOpenCount((n) => n + 1);
      },
      openTrace: (trace: TraceRef, el: HTMLElement | null) => {
        setDrawer((d) => ({ tab: 'trace', trace, source: d?.source ?? null }));
        setOpener(el);
        setOpenCount((n) => n + 1);
      },
      closeDrawer,
    }),
    [closeDrawer],
  );

  const tabs = [
    {
      id: 'source',
      label: 'Source',
      content: drawer?.source ? (
        <SourcePane source={drawer.source} />
      ) : (
        <p className="text-ink-muted">Select a citation to read its source.</p>
      ),
    },
    {
      id: 'trace',
      label: 'Trace',
      content: drawer?.trace ? (
        <TracePane trace={drawer.trace} />
      ) : (
        <p className="text-ink-muted">Select a model badge to see how the answer was made.</p>
      ),
    },
  ];

  return (
    <DrawerContext.Provider value={api}>
      <div className="flex min-h-screen flex-col bg-canvas font-sans text-ink">
        <header className="flex items-center gap-3 border-b border-hairline bg-panel px-5 py-2.5">
          <span className="font-semibold">RAG Console</span>
          <TabNav admin={admin} />
          <span className="flex-1" />
          {me.data && (
            <>
              <span className="hidden text-sm text-ink-muted sm:inline" data-testid="user-id">
                {me.data.user_id}
              </span>
              <span className="rounded-full bg-accent-soft px-2.5 py-0.5 text-sm font-medium text-accent-soft-ink">
                {me.data.roles.join(', ')} &middot; {me.data.tenant_id}
              </span>
              <button
                type="button"
                onClick={markUnauthorized}
                className="rounded-console-sm border border-edge bg-panel px-3 py-1 text-sm"
              >
                Sign out
              </button>
            </>
          )}
        </header>
        <div
          className={`mx-auto grid w-full max-w-[1400px] flex-1 gap-4 p-4 ${drawer ? 'md:grid-cols-[minmax(0,1fr)_380px]' : ''}`}
        >
          <main id="main" className="min-w-0">
            <Outlet context={{ admin, meLoading: me.isLoading, roles: me.data?.roles ?? [], labels: me.data?.labels ?? [] }} />
          </main>
          <Drawer
            open={!!drawer}
            title="Details"
            tabs={tabs}
            active={drawer?.tab ?? 'source'}
            onTab={(tab) => setDrawer((d) => (d ? { ...d, tab: tab as 'source' | 'trace' } : d))}
            onClose={closeDrawer}
            openCount={openCount}
          />
        </div>
        <Footer />
      </div>
    </DrawerContext.Provider>
  );
}
