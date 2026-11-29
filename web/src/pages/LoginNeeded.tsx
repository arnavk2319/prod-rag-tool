import { useQueryClient } from '@tanstack/react-query';
import { clearLoginRequired } from '../api/auth';

/** Minimal placeholder shown after a 401. The real login form arrives with the Chat work (T-029). */
export function LoginNeeded() {
  const qc = useQueryClient();
  return (
    <main className="mx-auto mt-24 max-w-md rounded-console border border-hairline bg-panel p-6 font-sans text-ink">
      <h1 className="mb-2 text-xl font-semibold">Sign in required</h1>
      <p className="mb-4 text-ink-muted">Your session is missing or has expired. The login form arrives in T-029.</p>
      <button
        type="button"
        className="rounded-console-sm bg-accent px-4 py-2 text-accent-ink"
        onClick={() => {
          clearLoginRequired();
          void qc.invalidateQueries();
        }}
      >
        Try again
      </button>
    </main>
  );
}
