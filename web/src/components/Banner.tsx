import { useEffect, useState, type ReactNode } from 'react';

/** Informational banner (`status`) or error banner (`alert`). Text only. */
export function Banner({ kind, children }: { kind: 'info' | 'error'; children: ReactNode }) {
  const cls =
    kind === 'error'
      ? 'bg-danger-soft text-danger'
      : 'border border-hairline bg-accent-soft text-accent-soft-ink';
  return (
    <div role={kind === 'error' ? 'alert' : 'status'} className={`rounded-console-sm px-3 py-2 text-sm ${cls}`}>
      {children}
    </div>
  );
}

/** Loading skeleton with an elapsed-seconds timer (no streaming, so waiting can be long). */
export function WaitingSkeleton() {
  const [seconds, setSeconds] = useState(0);
  useEffect(() => {
    const id = setInterval(() => setSeconds((s) => s + 1), 1000);
    return () => clearInterval(id);
  }, []);
  return (
    <div role="status" aria-live="polite" className="rounded-console border border-hairline bg-panel p-4">
      <div className="mb-3 space-y-2" aria-hidden="true">
        <div className="h-3 w-3/4 animate-pulse rounded-console-sm bg-panel-muted" />
        <div className="h-3 w-1/2 animate-pulse rounded-console-sm bg-panel-muted" />
      </div>
      <p className="text-sm text-ink-muted">
        Waiting for an answer&hellip; {seconds} s elapsed. Local models can take 10 to 60 s.
      </p>
    </div>
  );
}
