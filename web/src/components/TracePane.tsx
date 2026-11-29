import { useMessageTrace, useTraceById, type TraceDetail, type Versions } from '../api/queries';
import { describeError } from '../api/errors';
import type { TraceRef } from './DrawerContext';

function Row({ label, value }: { label: string; value: string }) {
  return (
    <div className="flex justify-between gap-3 border-b border-hairline py-1.5">
      <span>{label}</span>
      <span className="break-all text-right font-mono text-sm">{value}</span>
    </div>
  );
}

/** Loads the trace for a chat message or a trace id and renders the shared TraceView. */
export function TracePane({ trace }: { trace: TraceRef }) {
  const byMessage = useMessageTrace(trace.traceId ? null : (trace.chatId ?? null), trace.messageId ?? null);
  const byId = useTraceById(trace.traceId ?? null);
  const { data, error, isLoading } = trace.traceId ? byId : byMessage;
  if (isLoading) return <p role="status">Loading trace&hellip;</p>;
  if (error || !data) {
    return (
      <p role="alert" className="rounded-console-sm bg-danger-soft px-3 py-2 text-danger">
        {error ? describeError(error).text : 'Could not load the trace.'}
      </p>
    );
  }
  return <TraceView data={data} versions={trace.versions} />;
}

/** Trace card: ids, scores, model attempts, outcome and versions. It never shows question or answer text. */
export function TraceView({ data, versions: v }: { data: TraceDetail; versions?: Versions }) {
  return (
    <article aria-label="Trace" className="space-y-4">
      <section aria-label="Outcome">
        <Row label="Outcome" value={data.outcome} />
        <Row label="Served model" value={data.served_model ?? 'none'} />
        <Row label="Cache" value={data.cache} />
        <Row label="Total latency" value={`${data.latency_ms} ms`} />
        <Row label="Trace id" value={data.trace_id} />
      </section>

      <section aria-label="Stage latency">
        <h3 className="mb-1 font-semibold">Stages</h3>
        {data.stage_latency.length === 0 && <p className="text-ink-muted">No stage timings recorded.</p>}
        {data.stage_latency.map((s) => (
          <Row key={s.stage} label={s.stage} value={`${s.latency_ms} ms`} />
        ))}
      </section>

      <section aria-label="Retrieved chunks">
        <h3 className="mb-1 font-semibold">Retrieved</h3>
        {data.retrieved.length === 0 && <p className="text-ink-muted">No retrieved chunks visible to you.</p>}
        {data.retrieved.map((r) => (
          <Row key={`${r.document_id}/${r.chunk_id}`} label={`${r.document_id} / ${r.chunk_id}`} value={r.score.toFixed(3)} />
        ))}
      </section>

      <section aria-label="Model attempts">
        <h3 className="mb-1 font-semibold">Model attempts</h3>
        {data.attempts.length === 0 && <p className="text-ink-muted">No model was called.</p>}
        <ol className="space-y-1">
          {data.attempts.map((a, i) => (
            <li key={i} className="flex flex-wrap justify-between gap-2 border-b border-hairline py-1.5">
              <span className="font-mono text-sm">
                {i + 1}. {a.model}
              </span>
              <span className="text-sm">
                {a.outcome} &middot; {a.latency_ms} ms &middot; {a.tokens_in} in / {a.tokens_out} out
              </span>
            </li>
          ))}
        </ol>
      </section>

      <section aria-label="Fallback reasons">
        <h3 className="mb-1 font-semibold">Fallback reasons</h3>
        {data.fallback_reasons.length === 0 ? (
          <p className="text-ink-muted">None, the first model answered.</p>
        ) : (
          <ul className="list-disc pl-5">
            {data.fallback_reasons.map((r, i) => (
              <li key={i}>{r}</li>
            ))}
          </ul>
        )}
      </section>

      {v && (
        <section aria-label="Versions">
          <h3 className="mb-1 font-semibold">Versions</h3>
          <Row label="Index" value={v.index_version} />
          <Row label="Prompt" value={v.prompt_version} />
          <Row label="Embedding model" value={v.embedding_model} />
          {v.policy_hash && <Row label="Policy hash" value={v.policy_hash.slice(0, 12)} />}
        </section>
      )}
    </article>
  );
}
