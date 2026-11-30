import { ApiError } from '../api/errors';
import { useChunk } from '../api/queries';
import type { SourceRef } from './DrawerContext';

/**
 * Citation spans are offsets into the stored document text; the chunk carries its own start offset,
 * so the highlight is the cited span shifted by the chunk start and clamped to the chunk text.
 * Returns null when the span does not overlap the text.
 */
export function highlightRange(
  textLength: number,
  chunkStart: number,
  span: { start: number; end: number },
): { start: number; end: number } | null {
  const start = Math.max(0, span.start - chunkStart);
  const end = Math.min(textLength, span.end - chunkStart);
  return start < end ? { start, end } : null;
}

export function SourcePane({ source }: { source: SourceRef }) {
  const { data, error, isLoading } = useChunk(source.documentId, source.chunkId);

  if (isLoading) return <p role="status">Loading source&hellip;</p>;
  if (error instanceof ApiError && error.status === 404) {
    return (
      <p role="alert" className="rounded-console-sm bg-danger-soft px-3 py-2 text-danger">
        Source not visible. It may have been removed or you may not have access to it.
      </p>
    );
  }
  if (error || !data) {
    return (
      <p role="alert" className="rounded-console-sm bg-danger-soft px-3 py-2 text-danger">
        Could not load the source.
      </p>
    );
  }

  const range = highlightRange(data.text.length, data.span.start, source.span);
  return (
    <article aria-label={`Source: ${data.document_title}`}>
      <h3 className="font-semibold">{data.document_title}</h3>
      <p className="mb-3 font-mono text-sm text-ink-muted">
        {data.heading_path.join(' > ')}
        {data.page !== null && ` · page ${data.page}`}
      </p>
      <p className="whitespace-pre-wrap break-words">
        {range ? (
          <>
            {data.text.slice(0, range.start)}
            <mark className="rounded-sm bg-highlight px-0.5 text-highlight-ink">{data.text.slice(range.start, range.end)}</mark>
            {data.text.slice(range.end)}
          </>
        ) : (
          data.text
        )}
      </p>
      <p className="mt-3 font-mono text-xs text-ink-muted">
        document {source.documentId} &middot; chunk {source.chunkId} &middot; span {source.span.start}&ndash;{source.span.end}
      </p>
    </article>
  );
}
