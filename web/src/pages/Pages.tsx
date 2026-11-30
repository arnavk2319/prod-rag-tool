import { Link, useOutletContext } from 'react-router';
import type { ReactNode } from 'react';
import { IndexVersionsPage } from './IndexVersions';
import { SystemPage } from './System';
import { TracesPage } from './Traces';

interface ShellContext {
  admin: boolean;
  meLoading: boolean;
}

export function NotFound() {
  return (
    <section aria-labelledby="nf-heading" className="rounded-console border border-hairline bg-panel p-5">
      <h1 id="nf-heading" className="mb-2 text-xl font-semibold">
        Not found
      </h1>
      <p className="mb-3 text-ink-muted">This page does not exist, or your role cannot open it.</p>
      <Link to="/chat" className="text-accent underline">
        Back to Chat
      </Link>
    </section>
  );
}

/** Mounts its page only for admins, so non-admins never render it or call its endpoints. */
function AdminOnly({ children }: { children: ReactNode }) {
  const { admin, meLoading } = useOutletContext<ShellContext>();
  if (meLoading) return <p role="status">Loading&hellip;</p>;
  return admin ? children : <NotFound />;
}

export const AdminIndexVersions = () => (
  <AdminOnly>
    <IndexVersionsPage />
  </AdminOnly>
);
export const AdminSystem = () => (
  <AdminOnly>
    <SystemPage />
  </AdminOnly>
);
export { TracesPage };
