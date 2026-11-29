import { useEffect, type ReactNode } from 'react';
import { useIsNarrow } from '../hooks/useMediaQuery';

interface DrawerProps {
  open: boolean;
  title: string;
  onClose: () => void;
  children: ReactNode;
}

/** Right drawer slot: a side panel when wide, a full-screen sheet when narrow. Escape closes it. */
export function Drawer({ open, title, onClose, children }: DrawerProps) {
  const narrow = useIsNarrow();

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [open, onClose]);

  if (!open) return null;

  const cls = narrow
    ? 'fixed inset-0 z-20 overflow-auto bg-panel p-4'
    : 'self-start rounded-console border border-hairline bg-panel p-4';
  return (
    <aside
      aria-label={title}
      role={narrow ? 'dialog' : 'complementary'}
      aria-modal={narrow ? true : undefined}
      data-testid="drawer"
      data-mode={narrow ? 'sheet' : 'panel'}
      className={cls}
    >
      <div className="mb-3 flex items-center gap-2">
        <h2 className="text-base font-semibold">{title}</h2>
        <button
          type="button"
          onClick={onClose}
          className="ml-auto rounded-console-sm border border-edge bg-panel px-3 py-1 text-sm"
        >
          Close
        </button>
      </div>
      {children}
    </aside>
  );
}
