import { useState, type FormEvent } from 'react';
import { useOutletContext } from 'react-router';
import { describeError } from '../api/errors';
import {
  canUpload,
  useDeleteDocument,
  useDocuments,
  useJob,
  useQuarantine,
  useQuarantineAction,
  useUploadDocument,
  type Document,
} from '../api/queries';
import { Banner } from '../components/Banner';
import { useQueryClient } from '@tanstack/react-query';
import { useEffect } from 'react';

interface ShellContext {
  admin: boolean;
  meLoading: boolean;
  roles: string[];
  labels: string[];
}

const statusCls: Record<string, string> = {
  live: 'bg-accent-soft text-accent-soft-ink',
  quarantined: 'bg-danger-soft text-danger',
  failed: 'bg-danger-soft text-danger',
};

function StatusBadge({ status }: { status: string }) {
  return (
    <span className={`rounded-full px-2.5 py-0.5 text-sm ${statusCls[status] ?? 'bg-panel-muted text-ink'}`}>{status}</span>
  );
}

function readBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result).replace(/^data:[^,]*,/, ''));
    reader.onerror = () => reject(reader.error ?? new Error('Could not read the file'));
    reader.readAsDataURL(file);
  });
}

/** One uploaded file: sends it, then polls its ingest job and shows the state or the quarantine reason. */
function UploadRow({ file, labels }: { file: File; labels: string[] }) {
  const qc = useQueryClient();
  const upload = useUploadDocument();
  const [jobId, setJobId] = useState<string | null>(null);
  const [readError, setReadError] = useState<string | null>(null);
  const job = useJob(jobId);
  const { mutate } = upload;

  useEffect(() => {
    let cancelled = false;
    readBase64(file)
      .then((contentBase64) => {
        if (cancelled) return;
        mutate(
          { filename: file.name, contentType: file.type || 'application/octet-stream', contentBase64, aclLabels: labels },
          { onSuccess: (r) => setJobId(r.job_id) },
        );
      })
      .catch(() => {
        if (!cancelled) setReadError('Could not read the file');
      });
    return () => {
      cancelled = true;
    };
    // an upload row sends its file once, when it is created
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const state = job.data?.state;
  useEffect(() => {
    if (state === 'succeeded' || state === 'failed') {
      void qc.invalidateQueries({ queryKey: ['documents'] });
      void qc.invalidateQueries({ queryKey: ['quarantine'] });
    }
  }, [state, qc]);

  let text = 'Uploading…';
  let reason: string | null = null;
  if (readError) {
    text = 'Upload failed';
    reason = readError;
  } else if (upload.error) {
    text = 'Upload failed';
    reason = describeError(upload.error).text;
  } else if (job.data) {
    text = job.data.state;
    reason = job.data.error;
  } else if (jobId) {
    text = 'queued';
  }
  const bad = !!readError || !!upload.error || state === 'failed';

  return (
    <li className="rounded-console-sm border border-hairline bg-panel px-3 py-2">
      <div className="flex flex-wrap items-center gap-2">
        <span className="break-all">{file.name}</span>
        <span
          role="status"
          className={`ml-auto rounded-full px-2.5 py-0.5 text-sm ${bad ? 'bg-danger-soft text-danger' : 'bg-panel-muted text-ink'}`}
        >
          {text}
        </span>
      </div>
      {reason && <p className="mt-1.5 rounded-console-sm bg-danger-soft px-3 py-1.5 text-sm text-danger">Reason: {reason}</p>}
    </li>
  );
}

function UploadPanel({ labels }: { labels: string[] }) {
  const [files, setFiles] = useState<{ key: number; file: File }[]>([]);
  const [picked, setPicked] = useState<File[]>([]);
  // null until the user edits the field; then the default (own labels) no longer applies
  const [aclEdit, setAclEdit] = useState<string | null>(null);
  const aclText = aclEdit ?? labels.join(', ');
  const [sent, setSent] = useState<string[]>(labels);

  function onSubmit(e: FormEvent) {
    e.preventDefault();
    if (picked.length === 0) return;
    const acl = aclText
      .split(',')
      .map((l) => l.trim())
      .filter(Boolean);
    setSent(acl);
    setFiles((f) => [...f, ...picked.map((file, i) => ({ key: Date.now() + i, file }))]);
    setPicked([]);
    (e.target as HTMLFormElement).reset();
  }

  return (
    <section aria-labelledby="upload-heading" className="rounded-console border border-hairline bg-panel p-5">
      <h2 id="upload-heading" className="mb-3 text-lg font-semibold">
        Upload
      </h2>
      <form onSubmit={onSubmit} className="flex flex-wrap items-end gap-3">
        <div>
          <label htmlFor="upload-files" className="mb-1 block text-sm font-medium">
            Files
          </label>
          <input
            id="upload-files"
            type="file"
            multiple
            onChange={(e) => setPicked(Array.from(e.target.files ?? []))}
            className="block max-w-full text-sm"
          />
        </div>
        <div>
          <label htmlFor="upload-labels" className="mb-1 block text-sm font-medium">
            Access labels (comma separated)
          </label>
          <input
            id="upload-labels"
            value={aclText}
            onChange={(e) => setAclEdit(e.target.value)}
            className="rounded-console-sm border border-edge bg-panel px-3 py-1.5"
          />
        </div>
        <button
          type="submit"
          disabled={picked.length === 0}
          className="rounded-console-sm bg-accent px-4 py-2 text-accent-ink disabled:cursor-not-allowed disabled:bg-panel-muted disabled:text-ink-muted"
        >
          Upload
        </button>
      </form>
      {files.length > 0 && (
        <ul aria-label="Uploads" className="mt-4 space-y-2">
          {files.map((f) => (
            <UploadRow key={f.key} file={f.file} labels={sent} />
          ))}
        </ul>
      )}
    </section>
  );
}

function DocumentsTable({ docs, admin }: { docs: Document[]; admin: boolean }) {
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const del = useDeleteDocument();
  const [bulkFailed, setBulkFailed] = useState(0);

  function toggle(id: string) {
    setSelected((s) => {
      const next = new Set(s);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }

  if (docs.length === 0) return <p className="text-ink-muted">No documents yet.</p>;
  return (
    <>
      <div className="overflow-x-auto">
        <table className="w-full border-collapse text-left">
          <caption className="sr-only">Documents</caption>
          <thead>
            <tr className="text-sm text-ink-muted">
              <th scope="col" className="py-2 pr-2">
                <span className="sr-only">Select</span>
              </th>
              <th scope="col" className="py-2 pr-2 font-medium">
                Title
              </th>
              <th scope="col" className="py-2 pr-2 font-medium">
                Status
              </th>
              <th scope="col" className="py-2 pr-2 font-medium">
                Labels
              </th>
              <th scope="col" className="py-2 font-medium">
                <span className="sr-only">Actions</span>
              </th>
            </tr>
          </thead>
          <tbody>
            {docs.map((d) => (
              <DocRow key={d.id} doc={d} admin={admin} checked={selected.has(d.id)} onToggle={() => toggle(d.id)} del={del} />
            ))}
          </tbody>
        </table>
      </div>
      {del.error && bulkFailed === 0 && (
        <div className="mt-3">
          <Banner kind="error">{describeError(del.error).text}</Banner>
        </div>
      )}
      {bulkFailed > 0 && (
        <div className="mt-3">
          <Banner kind="error">{bulkFailed} document(s) could not be deleted.</Banner>
        </div>
      )}
      {admin && selected.size > 0 && (
        <button
          type="button"
          className="mt-3 rounded-console-sm border border-edge bg-panel px-3 py-1.5 text-danger"
          onClick={() => {
            const ids = Array.from(selected);
            setSelected(new Set());
            setBulkFailed(0);
            void Promise.allSettled(ids.map((id) => del.mutateAsync(id))).then((rs) =>
              setBulkFailed(rs.filter((r) => r.status === 'rejected').length),
            );
          }}
        >
          Delete {selected.size} selected
        </button>
      )}
    </>
  );
}

function DocRow({
  doc,
  admin,
  checked,
  onToggle,
  del,
}: {
  doc: Document;
  admin: boolean;
  checked: boolean;
  onToggle: () => void;
  del: ReturnType<typeof useDeleteDocument>;
}) {
  return (
    <>
      <tr className="border-t border-hairline">
        <td className="py-2.5 pr-2">
          {admin && <input type="checkbox" aria-label={`Select ${doc.title}`} checked={checked} onChange={onToggle} />}
        </td>
        <td className="py-2.5 pr-2 break-words">{doc.title}</td>
        <td className="py-2.5 pr-2">
          <StatusBadge status={doc.status} />
        </td>
        <td className="py-2.5 pr-2 font-mono text-sm">{doc.acl_labels.join(', ')}</td>
        <td className="py-2.5 text-right">
          {admin && (
            <button
              type="button"
              aria-label={`Delete ${doc.title}`}
              disabled={del.isPending}
              onClick={() => del.mutate(doc.id)}
              className="rounded-console-sm border border-edge bg-panel px-3 py-1 text-sm"
            >
              Delete
            </button>
          )}
        </td>
      </tr>
      {doc.quarantine_reason && (
        <tr>
          <td />
          <td colSpan={4} className="pb-2.5">
            <p className="rounded-console-sm bg-danger-soft px-3 py-1.5 text-sm text-danger">
              Quarantined: {doc.quarantine_reason}
            </p>
          </td>
        </tr>
      )}
    </>
  );
}

function QuarantineQueue() {
  const q = useQuarantine(true);
  const act = useQuarantineAction();
  return (
    <section aria-labelledby="quarantine-heading" className="rounded-console border border-hairline bg-panel p-5">
      <h2 id="quarantine-heading" className="mb-3 text-lg font-semibold">
        Quarantine queue
      </h2>
      {q.isLoading && <p role="status">Loading&hellip;</p>}
      {q.isError && <Banner kind="error">Could not load the quarantine queue.</Banner>}
      {q.data?.items.length === 0 && <p className="text-ink-muted">Nothing in quarantine.</p>}
      <ul className="space-y-2">
        {q.data?.items.map((item) => (
          <li key={item.id} className="rounded-console-sm border border-hairline p-3">
            <div className="flex flex-wrap items-center gap-2">
              <span className="font-mono text-sm">{item.document_id}</span>
              <span className="rounded-full bg-danger-soft px-2.5 py-0.5 text-sm text-danger">{item.reason}</span>
              <span className="ml-auto flex gap-2">
                <button
                  type="button"
                  aria-label={`Release ${item.document_id}`}
                  disabled={act.isPending}
                  onClick={() => act.mutate({ id: item.id, action: 'release' })}
                  className="rounded-console-sm border border-edge bg-panel px-3 py-1 text-sm"
                >
                  Release
                </button>
                <button
                  type="button"
                  aria-label={`Delete quarantined ${item.document_id}`}
                  disabled={act.isPending}
                  onClick={() => act.mutate({ id: item.id, action: 'delete' })}
                  className="rounded-console-sm border border-edge bg-panel px-3 py-1 text-sm text-danger"
                >
                  Delete
                </button>
              </span>
            </div>
            <p className="mt-1.5 text-sm text-ink-muted">{item.detail}</p>
          </li>
        ))}
      </ul>
      {act.error && (
        <div className="mt-3">
          <Banner kind="error">{describeError(act.error).text}</Banner>
        </div>
      )}
    </section>
  );
}

export function DocumentsPage() {
  const { admin, roles, labels } = useOutletContext<ShellContext>();
  const docs = useDocuments();
  return (
    <div className="space-y-4">
      <h1 className="text-xl font-semibold">Documents</h1>
      {canUpload(roles) ? (
        <UploadPanel labels={labels} />
      ) : (
        <p className="text-ink-muted">Your role can read documents but not upload them.</p>
      )}
      <section aria-labelledby="doclist-heading" className="rounded-console border border-hairline bg-panel p-5">
        <h2 id="doclist-heading" className="mb-3 text-lg font-semibold">
          Library
        </h2>
        {docs.isLoading && <p role="status">Loading documents&hellip;</p>}
        {docs.isError && <Banner kind="error">{describeError(docs.error).text}</Banner>}
        {docs.data && <DocumentsTable docs={docs.data.items} admin={admin} />}
      </section>
      {admin && <QuarantineQueue />}
    </div>
  );
}
