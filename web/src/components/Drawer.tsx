import { useEffect, useRef, type KeyboardEvent, type ReactNode } from 'react';
import { useIsNarrow } from '../hooks/useMediaQuery';

export interface DrawerTab {
  id: string;
  label: string;
  content: ReactNode;
}

interface DrawerProps {
  open: boolean;
  title: string;
  tabs: DrawerTab[];
  active: string;
  onTab: (id: string) => void;
  onClose: () => void;
  /** Changes every time the drawer is (re)opened, so focus moves into it each time. */
  openCount: number;
}

/** Right drawer: a side panel when wide, a full-screen sheet (dialog) when narrow. Escape closes it. */
export function Drawer({ open, title, tabs, active, onTab, onClose, openCount }: DrawerProps) {
  const narrow = useIsNarrow();
  const activeTabRef = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent | globalThis.KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [open, onClose]);

  useEffect(() => {
    if (open) activeTabRef.current?.focus();
    // only when the drawer is opened again, not on every tab switch
  }, [open, openCount]);

  if (!open) return null;

  function onTabKey(e: KeyboardEvent<HTMLDivElement>) {
    const i = tabs.findIndex((t) => t.id === active);
    let next = -1;
    if (e.key === 'ArrowRight') next = (i + 1) % tabs.length;
    else if (e.key === 'ArrowLeft') next = (i - 1 + tabs.length) % tabs.length;
    else if (e.key === 'Home') next = 0;
    else if (e.key === 'End') next = tabs.length - 1;
    if (next < 0) return;
    e.preventDefault();
    const id = tabs[next]!.id;
    onTab(id);
    requestAnimationFrame(() => document.getElementById(`drawer-tab-${id}`)?.focus());
  }

  // the narrow sheet is modal: keep Tab inside it
  function trapTab(e: KeyboardEvent<HTMLElement>) {
    if (!narrow || e.key !== 'Tab') return;
    const items = Array.from(
      e.currentTarget.querySelectorAll<HTMLElement>('button:not([disabled]), a[href], input, [tabindex]:not([tabindex="-1"])'),
    );
    if (items.length === 0) return;
    const first = items[0]!;
    const last = items[items.length - 1]!;
    if (e.shiftKey && document.activeElement === first) {
      e.preventDefault();
      last.focus();
    } else if (!e.shiftKey && document.activeElement === last) {
      e.preventDefault();
      first.focus();
    }
  }

  const cls = narrow
    ? 'fixed inset-0 z-20 overflow-auto bg-panel p-4'
    : 'self-start rounded-console border border-hairline bg-panel p-4';
  const current = tabs.find((t) => t.id === active) ?? tabs[0];

  return (
    <aside
      aria-label={title}
      role={narrow ? 'dialog' : 'complementary'}
      aria-modal={narrow ? true : undefined}
      onKeyDown={trapTab}
      data-testid="drawer"
      data-mode={narrow ? 'sheet' : 'panel'}
      className={cls}
    >
      <div className="mb-3 flex items-center gap-2">
        <div role="tablist" aria-label="Drawer sections" className="flex gap-1" onKeyDown={onTabKey}>
          {tabs.map((t) => {
            const selected = t.id === current?.id;
            return (
              <button
                key={t.id}
                id={`drawer-tab-${t.id}`}
                ref={selected ? activeTabRef : undefined}
                type="button"
                role="tab"
                aria-selected={selected}
                aria-controls={`drawer-panel-${t.id}`}
                tabIndex={selected ? 0 : -1}
                onClick={() => onTab(t.id)}
                className={`border-b-2 px-2.5 py-1 ${selected ? 'border-accent font-medium text-accent' : 'border-transparent text-ink-muted'}`}
              >
                {t.label}
              </button>
            );
          })}
        </div>
        <button
          type="button"
          onClick={onClose}
          className="ml-auto rounded-console-sm border border-edge bg-panel px-3 py-1 text-sm"
        >
          Close
        </button>
      </div>
      {current && (
        <div role="tabpanel" id={`drawer-panel-${current.id}`} aria-labelledby={`drawer-tab-${current.id}`}>
          {current.content}
        </div>
      )}
    </aside>
  );
}
