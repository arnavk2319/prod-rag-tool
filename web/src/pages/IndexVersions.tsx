import { useState } from 'react';
import { describeError } from '../api/errors';
import { useIndexAction, useIndexVersions, type IndexAction, type IndexVersion } from '../api/queries';
import { Banner } from '../components/Banner';
import { ConfirmDialog } from '../components/ConfirmDialog';

interface Pending {
  action: IndexAction;
  /** Version sent to the API (for rollback this is the parent version, the one to return to). */
  version: string;
  from?: string;
}

const verbs: Record<IndexAction, { label: string; title: string }> = {
  stage: { label: 'Stage', title: 'Stage index version' },
  commit: { label: 'Commit', title: 'Commit index version' },
  rollback: { label: 'Roll back', title: 'Roll back index' },
};

function describe(p: Pending): string {
  if (p.action === 'stage') return `Stage ${p.version}? It will be built and held for review; the live index does not change.`;
  if (p.action === 'commit') return `Commit ${p.version}? It becomes the live index for every user in this tenant.`;
  return `Roll back to ${p.version}? The live index returns to ${p.version}${p.from ? ` and ${p.from} stops serving` : ''}.`;
}

function Gate({ v }: { v: IndexVersion }) {
  const metrics = Object.entries(v.gate_metrics);
  const verdict = v.gate_passed === true ? 'Gate passed' : v.gate_passed === false ? 'Gate failed' : 'Gate runs on commit';
  return (
    <div>
      <span className={v.gate_passed === false ? 'text-danger' : ''}>{verdict}</span>
      {metrics.length > 0 && (
        <ul className="font-mono text-sm text-ink-muted">
          {metrics.map(([k, n]) => (
            <li key={k}>
              {k}: {n}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

const btn = 'rounded-console-sm border border-edge bg-panel px-3 py-1 text-sm aria-disabled:cursor-not-allowed aria-disabled:text-ink-muted';

export function IndexVersionsPage() {
  const versions = useIndexVersions(true);
  const act = useIndexAction();
  const [pending, setPending] = useState<Pending | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const items = versions.data?.items ?? [];
  const live = items.find((v) => v.status === 'committed');

  function rows(v: IndexVersion) {
    const out: { key: string; label: string; aria: string; disabledReason?: string; run: Pending }[] = [];
    if (v.status === 'building') {
      out.push({ key: 'stage', label: 'Stage', aria: `Stage ${v.version}`, run: { action: 'stage', version: v.version } });
    }
    if (v.status === 'staged') {
      out.push({
        key: 'commit',
        label: 'Commit',
        aria: `Commit ${v.version}`,
        disabledReason: v.gate_passed === false ? 'The data gate failed, so this version cannot be committed.' : undefined,
        run: { action: 'commit', version: v.version },
      });
    }
    if (v.status === 'committed' && v.parent) {
      out.push({
        key: 'rollback',
        label: `Roll back to ${v.parent}`,
        aria: `Roll back ${v.version} to ${v.parent}`,
        run: { action: 'rollback', version: v.parent, from: v.version },
      });
    }
    return out;
  }

  return (
    <section aria-labelledby="iv-heading" className="space-y-4">
      <h1 id="iv-heading" className="text-xl font-semibold">
        Index versions
      </h1>
      {notice && <Banner kind="info">{notice}</Banner>}
      {versions.isLoading && <p role="status">Loading index versions&hellip;</p>}
      {versions.isError && <Banner kind="error">{describeError(versions.error).text}</Banner>}
      {versions.data && items.length === 0 && <p className="text-ink-muted">No index versions yet.</p>}
      {items.length > 0 && (
        <div className="overflow-x-auto rounded-console border border-hairline bg-panel" tabIndex={0} role="region" aria-label="Index versions table">
          <table className="w-full min-w-[640px] text-left">
            <caption className="px-3 py-2 text-left text-sm text-ink-muted">
              Index versions with their data gate result. Live version: {live?.version ?? 'none'}.
            </caption>
            <thead className="bg-panel-muted">
              <tr>
                <th scope="col" className="px-3 py-2">Version</th>
                <th scope="col" className="px-3 py-2">Status</th>
                <th scope="col" className="px-3 py-2">Parent</th>
                <th scope="col" className="px-3 py-2">Data gate</th>
                <th scope="col" className="px-3 py-2">Actions</th>
              </tr>
            </thead>
            <tbody>
              {items.map((v) => (
                <tr key={v.version} className="border-t border-hairline align-top">
                  <th scope="row" className="px-3 py-2 font-mono text-sm font-medium">{v.version}</th>
                  <td className="px-3 py-2">{v.status}</td>
                  <td className="px-3 py-2 font-mono text-sm">{v.parent ?? 'none'}</td>
                  <td className="px-3 py-2"><Gate v={v} /></td>
                  <td className="px-3 py-2">
                    <div className="flex flex-wrap gap-2">
                      {rows(v).map((r) => {
                        const reasonId = `iv-reason-${v.version}-${r.key}`;
                        return (
                          <span key={r.key} className="flex flex-col gap-1">
                            <button
                              type="button"
                              aria-label={r.aria}
                              aria-disabled={r.disabledReason ? true : undefined}
                              aria-describedby={r.disabledReason ? reasonId : undefined}
                              onClick={() => {
                                if (r.disabledReason) return;
                                act.reset();
                                setNotice(null);
                                setPending(r.run);
                              }}
                              className={btn}
                            >
                              {r.label}
                            </button>
                            {r.disabledReason && (
                              <span id={reasonId} className="text-sm text-ink-muted">
                                {r.disabledReason}
                              </span>
                            )}
                          </span>
                        );
                      })}
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <p className="text-sm text-ink-muted">
        Gate thresholds are enforced by the API when you commit; it answers 409 if the gate fails. Metric values are
        shown as recorded.
      </p>
      {pending && (
        <ConfirmDialog
          title={verbs[pending.action].title}
          confirmLabel={verbs[pending.action].label}
          onCancel={() => setPending(null)}
          errorText={(e) => describeError(e).text}
          onConfirm={async () => {
            await act.mutateAsync({ version: pending.version, action: pending.action });
            setNotice(`${verbs[pending.action].label} of ${pending.version} succeeded.`);
            setPending(null);
          }}
        >
          <p>{describe(pending)}</p>
        </ConfirmDialog>
      )}
    </section>
  );
}
