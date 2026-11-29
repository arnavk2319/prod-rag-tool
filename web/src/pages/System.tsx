import { useState } from 'react';
import { ApiError, describeError } from '../api/errors';
import {
  KILL_SWITCH,
  useAuditVerify,
  useConfig,
  useFlag,
  usePutFlag,
  usePutRegistryPointers,
  useRegistryPointers,
  useSystemHealth,
  type ServiceHealth,
} from '../api/queries';
import { Banner } from '../components/Banner';
import { ConfirmDialog } from '../components/ConfirmDialog';

/** Services with a dashboard the System tab links out to. */
const LINKED: Record<string, string> = { grafana: 'Grafana', prometheus: 'Prometheus', mlflow: 'MLflow' };

const STATUS_TEXT: Record<string, string> = {
  ok: 'ok',
  degraded: 'degraded',
  down: 'down',
  not_started: 'not started',
};

const statusCls: Record<string, string> = {
  ok: 'bg-accent-soft text-accent-soft-ink',
  degraded: 'bg-highlight text-highlight-ink',
  down: 'bg-danger-soft text-danger',
};

/** Only plain http(s) links from the API become hrefs. */
function safeHref(link: string | null): string | null {
  if (!link) return null;
  try {
    const u = new URL(link);
    return u.protocol === 'http:' || u.protocol === 'https:' ? u.href : null;
  } catch {
    return null;
  }
}

const btn = 'rounded-console-sm border border-edge bg-panel px-3 py-1 text-sm aria-disabled:cursor-not-allowed aria-disabled:text-ink-muted';
const card = 'rounded-console border border-hairline bg-panel p-4';

function LinkButton({ svc }: { svc: ServiceHealth }) {
  const label = LINKED[svc.name];
  if (!label) return null;
  // the API also reports "not_started", which the generated enum does not list
  const status: string = svc.status;
  const running = status === 'ok' || status === 'degraded';
  const href = running ? safeHref(svc.link) : null;
  if (href) {
    return (
      <a href={href} target="_blank" rel="noopener noreferrer" className={`${btn} inline-block`}>
        Open {label}
      </a>
    );
  }
  const reason = status === 'not_started' ? 'not started' : running ? 'no link available' : 'service is down';
  return (
    <button type="button" aria-disabled="true" aria-label={`Open ${label} (${reason})`} className={btn}>
      Open {label}
    </button>
  );
}

function Health() {
  const health = useSystemHealth(true);
  const services = health.data?.services ?? [];
  return (
    <section aria-labelledby="health-heading" className="space-y-2">
      <h2 id="health-heading" className="text-lg font-semibold">
        Service health
      </h2>
      {health.isLoading && <p role="status">Checking services&hellip;</p>}
      {health.isError && <Banner kind="error">{describeError(health.error).text}</Banner>}
      {services.length > 0 && (
        <div className="overflow-x-auto rounded-console border border-hairline bg-panel" tabIndex={0} role="region" aria-label="Service health table">
          <table className="w-full min-w-[560px] text-left">
            <caption className="px-3 py-2 text-left text-sm text-ink-muted">Live status of each service, probed by the API.</caption>
            <thead className="bg-panel-muted">
              <tr>
                <th scope="col" className="px-3 py-2">Service</th>
                <th scope="col" className="px-3 py-2">Status</th>
                <th scope="col" className="px-3 py-2">Detail</th>
                <th scope="col" className="px-3 py-2">Dashboard</th>
              </tr>
            </thead>
            <tbody>
              {services.map((s) => (
                <tr key={s.name} className="border-t border-hairline">
                  <th scope="row" className="px-3 py-2 font-medium">{s.name}</th>
                  <td className="px-3 py-2">
                    <span className={`rounded-full px-2.5 py-0.5 text-sm ${statusCls[s.status] ?? 'bg-panel-muted text-ink'}`}>
                      {STATUS_TEXT[s.status] ?? s.status}
                    </span>
                  </td>
                  <td className="px-3 py-2 text-ink-muted">{s.detail ?? ''}</td>
                  <td className="px-3 py-2"><LinkButton svc={s} /></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

function KillSwitch() {
  const flag = useFlag(KILL_SWITCH, true);
  const put = usePutFlag(KILL_SWITCH);
  const [confirming, setConfirming] = useState(false);
  const on = flag.data?.value === true;
  return (
    <section aria-labelledby="flag-heading" className={`${card} space-y-2`}>
      <h2 id="flag-heading" className="text-lg font-semibold">
        Kill switch
      </h2>
      {flag.isError && <Banner kind="error">{describeError(flag.error).text}</Banner>}
      {flag.data && (
        <>
          <p>
            Answer generation is <strong>{on ? 'enabled' : 'disabled'}</strong>.
            {!on && ' Chat returns evidence only until it is switched back on.'}
          </p>
          <button type="button" className={btn} onClick={() => setConfirming(true)}>
            {on ? 'Disable generation' : 'Enable generation'}
          </button>
        </>
      )}
      {confirming && (
        <ConfirmDialog
          title={on ? 'Disable generation' : 'Enable generation'}
          confirmLabel={on ? 'Disable' : 'Enable'}
          onCancel={() => setConfirming(false)}
          errorText={(e) => describeError(e).text}
          onConfirm={async () => {
            await put.mutateAsync(!on);
            setConfirming(false);
          }}
        >
          <p>
            {on
              ? `Turn ${KILL_SWITCH} off? No model will be called; users get evidence only.`
              : `Turn ${KILL_SWITCH} on? Models will answer questions again.`}
          </p>
        </ConfirmDialog>
      )}
    </section>
  );
}

function Registry() {
  const pointers = useRegistryPointers(true);
  const put = usePutRegistryPointers();
  const [edits, setEdits] = useState<Record<string, string>>({});
  const notWired = pointers.error instanceof ApiError && pointers.error.status === 501;
  return (
    <section aria-labelledby="reg-heading" className={`${card} space-y-2`}>
      <h2 id="reg-heading" className="text-lg font-semibold">
        Registry pointers
      </h2>
      {notWired && <Banner kind="info">Registry pointers are not available yet: the model registry is not connected in this build.</Banner>}
      {pointers.isError && !notWired && <Banner kind="error">{describeError(pointers.error).text}</Banner>}
      {pointers.data && (
        <form
          className="space-y-2"
          onSubmit={(e) => {
            e.preventDefault();
            put.mutate((pointers.data?.pointers ?? []).map((p) => ({ name: p.name, ref: edits[p.name] ?? p.ref })));
          }}
        >
          {pointers.data.pointers.length === 0 && <p className="text-ink-muted">No pointers set.</p>}
          {pointers.data.pointers.map((p) => (
            <label key={p.name} className="flex flex-wrap items-center gap-2">
              <span className="w-40 font-mono text-sm">{p.name}</span>
              <input
                value={edits[p.name] ?? p.ref}
                onChange={(e) => setEdits((d) => ({ ...d, [p.name]: e.target.value }))}
                className="min-w-0 flex-1 rounded-console-sm border border-edge bg-panel px-2 py-1 font-mono text-sm"
              />
            </label>
          ))}
          {pointers.data.pointers.length > 0 && (
            <button type="submit" disabled={put.isPending} className={btn}>
              Save pointers
            </button>
          )}
          {put.isError && <Banner kind="error">{describeError(put.error).text}</Banner>}
          {put.isSuccess && <Banner kind="info">Pointers saved.</Banner>}
        </form>
      )}
    </section>
  );
}

function Audit() {
  const verify = useAuditVerify();
  const r = verify.data;
  return (
    <section aria-labelledby="audit-heading" className={`${card} space-y-2`}>
      <h2 id="audit-heading" className="text-lg font-semibold">
        Audit log
      </h2>
      <button type="button" className={btn} onClick={() => verify.mutate()} disabled={verify.isPending}>
        {verify.isPending ? 'Verifying…' : 'Verify audit chain'}
      </button>
      {verify.isError && <Banner kind="error">{describeError(verify.error).text}</Banner>}
      {r && (
        <p role="status">
          {r.ok
            ? `Chain ok: ${r.checked} entries checked.`
            : `Chain broken at entry ${r.first_bad_seq ?? 'unknown'} (${r.checked} checked).`}
        </p>
      )}
    </section>
  );
}

function Honesty() {
  const config = useConfig();
  return (
    <section aria-labelledby="honesty-heading" className={`${card} space-y-2`}>
      <h2 id="honesty-heading" className="text-lg font-semibold">
        Real versus simulated
      </h2>
      {config.data ? (
        <>
          <p>
            Provider mode: <strong>{config.data.provider_mode}</strong>. Model chain: {config.data.enabled_chain.join(', ') || 'none'}.
          </p>
          <p>{config.data.honesty_text}</p>
        </>
      ) : config.isError ? (
        <Banner kind="error">Could not load the environment statement.</Banner>
      ) : (
        <p role="status">Loading&hellip;</p>
      )}
    </section>
  );
}

export function SystemPage() {
  return (
    <section aria-labelledby="system-heading" className="space-y-4">
      <h1 id="system-heading" className="text-xl font-semibold">
        System
      </h1>
      <Honesty />
      <Health />
      <div className="grid gap-4 md:grid-cols-2">
        <KillSwitch />
        <Audit />
      </div>
      <Registry />
    </section>
  );
}
