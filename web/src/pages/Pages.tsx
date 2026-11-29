import { Navigate, useOutletContext } from 'react-router';
import { useDrawer } from '../components/DrawerContext';

interface ShellContext {
  admin: boolean;
  meLoading: boolean;
}

function Placeholder({ title, note }: { title: string; note: string }) {
  return (
    <section className="rounded-console border border-hairline bg-panel p-5">
      <h1 className="mb-2 text-xl font-semibold">{title}</h1>
      <p className="text-ink-muted">{note}</p>
    </section>
  );
}

export function ChatPage() {
  const { openDrawer } = useDrawer();
  return (
    <>
      <Placeholder title="Chat" note="The chat screen arrives in T-029." />
      <button
        type="button"
        className="mt-3 rounded-console-sm border border-edge bg-panel px-3 py-1.5"
        onClick={() => openDrawer('Source', <p>Source passages appear here.</p>)}
      >
        Open drawer
      </button>
    </>
  );
}

export const DocumentsPage = () => <Placeholder title="Documents" note="The documents screen arrives in T-029." />;
export const TracesPage = () => <Placeholder title="Traces" note="The traces screen arrives in T-030." />;

function AdminOnly({ title, note }: { title: string; note: string }) {
  const { admin, meLoading } = useOutletContext<ShellContext>();
  if (meLoading) return <p className="text-ink-muted">Loading&hellip;</p>;
  if (!admin) return <Navigate to="/chat" replace />;
  return <Placeholder title={title} note={note} />;
}

export const IndexVersionsPage = () => (
  <AdminOnly title="Index versions" note="The index versions screen arrives in T-030." />
);
export const SystemPage = () => <AdminOnly title="System" note="The system screen arrives in T-030." />;
