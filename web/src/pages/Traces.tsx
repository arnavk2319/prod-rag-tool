import { describeError } from '../api/errors';
import { useTraces } from '../api/queries';
import { Banner } from '../components/Banner';
import { useDrawer } from '../components/DrawerContext';

/** Recent requests: no question or answer text is requested or shown. */
export function TracesPage() {
  const traces = useTraces();
  const { openTrace } = useDrawer();
  const items = traces.data?.items ?? [];
  return (
    <section aria-labelledby="traces-heading" className="space-y-4">
      <h1 id="traces-heading" className="text-xl font-semibold">
        Traces
      </h1>
      {traces.isLoading && <p role="status">Loading traces&hellip;</p>}
      {traces.isError && <Banner kind="error">{describeError(traces.error).text}</Banner>}
      {traces.data && items.length === 0 && <p className="text-ink-muted">No requests yet.</p>}
      {items.length > 0 && (
        <div className="overflow-x-auto rounded-console border border-hairline bg-panel" tabIndex={0} role="region" aria-label="Recent requests table">
          <table className="w-full min-w-[640px] text-left">
            <caption className="px-3 py-2 text-left text-sm text-ink-muted">
              Recent requests. Question and answer text are never shown here.
            </caption>
            <thead className="bg-panel-muted">
              <tr>
                <th scope="col" className="px-3 py-2">Time</th>
                <th scope="col" className="px-3 py-2">Outcome</th>
                <th scope="col" className="px-3 py-2">Served model</th>
                <th scope="col" className="px-3 py-2">Latency</th>
                <th scope="col" className="px-3 py-2">Trace</th>
              </tr>
            </thead>
            <tbody>
              {items.map((t) => (
                <tr key={t.trace_id} className="border-t border-hairline">
                  <td className="px-3 py-2">
                    <time dateTime={t.at}>{new Date(t.at).toLocaleString()}</time>
                  </td>
                  <td className="px-3 py-2">{t.outcome}</td>
                  <td className="px-3 py-2 font-mono text-sm">{t.served_model ?? 'none'}</td>
                  <td className="px-3 py-2">{t.latency_ms} ms</td>
                  <td className="px-3 py-2">
                    <button
                      type="button"
                      aria-label={`Open trace ${t.trace_id}`}
                      onClick={(e) => openTrace({ traceId: t.trace_id }, e.currentTarget)}
                      className="rounded-console-sm border border-edge bg-panel px-2 py-1 font-mono text-sm"
                    >
                      {t.trace_id}
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
