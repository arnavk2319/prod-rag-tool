import { useEffect, useRef, useState, type KeyboardEvent, type ReactNode } from 'react';

interface ConfirmDialogProps {
  title: string;
  /** Plain text or simple nodes; must name the thing being changed. */
  children: ReactNode;
  confirmLabel: string;
  /** Resolve to close the dialog; reject (throw) to keep it open and show `errorText`. */
  onConfirm: () => Promise<unknown>;
  onCancel: () => void;
  errorText: (err: unknown) => string;
}

/** Modal confirmation: focus moves in and is trapped, Escape cancels, a failed call keeps it open with the error. */
export function ConfirmDialog({ title, children, confirmLabel, onConfirm, onCancel, errorText }: ConfirmDialogProps) {
  const ref = useRef<HTMLDivElement>(null);
  const cancelRef = useRef<HTMLButtonElement>(null);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const opener = document.activeElement as HTMLElement | null;
    cancelRef.current?.focus();
    return () => {
      if (opener?.isConnected) opener.focus();
    };
  }, []);

  async function confirm() {
    setPending(true);
    setError(null);
    try {
      await onConfirm();
    } catch (e) {
      setError(errorText(e));
      setPending(false);
    }
  }

  function onKeyDown(e: KeyboardEvent<HTMLDivElement>) {
    if (e.key === 'Escape') {
      e.stopPropagation();
      if (!pending) onCancel();
      return;
    }
    if (e.key !== 'Tab') return;
    const items = Array.from(ref.current?.querySelectorAll<HTMLElement>('button:not([disabled])') ?? []);
    if (items.length === 0) return;
    const first = items[0]!;
    const last = items[items.length - 1]!;
    if (e.shiftKey && document.activeElement === first) {
      e.preventDefault();
      last.focus();
    } else if (!e.shiftKey && document.activeElement === last) {
      e.preventDefault();
      first.focus();
    } else if (!ref.current?.contains(document.activeElement)) {
      e.preventDefault();
      first.focus();
    }
  }

  return (
    <div className="fixed inset-0 z-30 flex items-center justify-center bg-ink/40 p-4">
      <div
        ref={ref}
        role="dialog"
        aria-modal="true"
        aria-labelledby="confirm-title"
        aria-describedby="confirm-body"
        onKeyDown={onKeyDown}
        className="w-full max-w-md rounded-console border border-hairline bg-panel p-5 shadow-console-md"
      >
        <h2 id="confirm-title" className="mb-2 text-lg font-semibold">
          {title}
        </h2>
        <div id="confirm-body" className="mb-4">
          {children}
        </div>
        {error && (
          <p role="alert" className="mb-3 rounded-console-sm bg-danger-soft px-3 py-2 text-sm text-danger">
            {error}
          </p>
        )}
        <div className="flex justify-end gap-2">
          <button
            ref={cancelRef}
            type="button"
            onClick={onCancel}
            disabled={pending}
            className="rounded-console-sm border border-edge bg-panel px-3 py-1.5 disabled:cursor-not-allowed"
          >
            Cancel
          </button>
          <button
            type="button"
            onClick={() => void confirm()}
            disabled={pending}
            className="rounded-console-sm bg-accent px-3 py-1.5 text-accent-ink disabled:cursor-not-allowed disabled:bg-panel-muted disabled:text-ink-muted"
          >
            {pending ? 'Working…' : confirmLabel}
          </button>
        </div>
      </div>
    </div>
  );
}
