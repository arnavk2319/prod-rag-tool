import { useRef, useState, type KeyboardEvent } from 'react';
import { Link, NavLink, useMatch } from 'react-router';
import { useIsNarrow } from '../hooks/useMediaQuery';

export interface TabDef {
  to: string;
  label: string;
  adminOnly?: boolean;
}

export const TABS: TabDef[] = [
  { to: '/chat', label: 'Chat' },
  { to: '/documents', label: 'Documents' },
  { to: '/index-versions', label: 'Index versions', adminOnly: true },
  { to: '/traces', label: 'Traces' },
  { to: '/system', label: 'System', adminOnly: true },
];

const linkBase = 'px-3 py-2 border-b-2 whitespace-nowrap';
const activeCls = 'border-accent text-accent font-medium';
const idleCls = 'border-transparent text-ink-muted';

export function TabNav({ admin }: { admin: boolean }) {
  const narrow = useIsNarrow();
  const [menuOpen, setMenuOpen] = useState(false);
  const listRef = useRef<HTMLDivElement>(null);
  const tabs = TABS.filter((t) => admin || !t.adminOnly);

  if (narrow) {
    return (
      <nav aria-label="Console sections" className="relative">
        <button
          type="button"
          aria-expanded={menuOpen}
          aria-controls="console-menu"
          onClick={() => setMenuOpen((o) => !o)}
          onKeyDown={(e) => {
            if (e.key === 'Escape') setMenuOpen(false);
          }}
          className="rounded-console-sm border border-edge bg-panel px-3 py-1.5"
        >
          Menu
        </button>
        {menuOpen && (
          <ul
            id="console-menu"
            className="absolute left-0 top-full z-10 mt-2 min-w-48 rounded-console border border-hairline bg-panel p-1.5 shadow-console-md"
            onKeyDown={(e) => {
              if (e.key === 'Escape') setMenuOpen(false);
            }}
          >
            {tabs.map((t) => (
              <li key={t.to}>
                <NavLink
                  to={t.to}
                  onClick={() => setMenuOpen(false)}
                  className="block rounded-console-sm px-3 py-2 aria-[current=page]:text-accent aria-[current=page]:font-medium"
                >
                  {t.label}
                </NavLink>
              </li>
            ))}
          </ul>
        )}
      </nav>
    );
  }

  function onKeyDown(e: KeyboardEvent<HTMLDivElement>) {
    const els = Array.from(listRef.current?.querySelectorAll<HTMLElement>('[role="tab"]') ?? []);
    const i = els.indexOf(document.activeElement as HTMLElement);
    if (i < 0 || els.length === 0) return;
    let next = -1;
    if (e.key === 'ArrowRight') next = (i + 1) % els.length;
    else if (e.key === 'ArrowLeft') next = (i - 1 + els.length) % els.length;
    else if (e.key === 'Home') next = 0;
    else if (e.key === 'End') next = els.length - 1;
    if (next < 0) return;
    e.preventDefault();
    els[next]?.focus();
  }

  return (
    <div ref={listRef} role="tablist" aria-label="Console sections" className="flex gap-1" onKeyDown={onKeyDown}>
      {tabs.map((t) => (
        <Tab key={t.to} def={t} />
      ))}
    </div>
  );
}

function Tab({ def }: { def: TabDef }) {
  const active = !!useMatch({ path: def.to, end: false });
  return (
    <Link
      to={def.to}
      role="tab"
      aria-selected={active}
      // roving tabindex: only the active tab is in the Tab order, arrow keys move between tabs
      tabIndex={active ? 0 : -1}
      className={`${linkBase} ${active ? activeCls : idleCls}`}
    >
      {def.label}
    </Link>
  );
}
