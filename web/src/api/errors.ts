/** Error thrown by the query hooks for any non-2xx API answer. Only status, code and the message are kept. */
export class ApiError extends Error {
  status: number;
  code: string | null;
  retryAfter: number | null;

  constructor(status: number, code: string | null, message: string, retryAfter: number | null) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
    this.retryAfter = retryAfter;
  }
}

interface Envelope {
  error?: { code?: unknown; message?: unknown };
}

interface Result<T> {
  data?: T;
  error?: unknown;
  response: Response;
}

/** Return the typed body of a 2xx answer, or throw an ApiError built from the error envelope. */
export async function unwrap<T>(pending: Promise<Result<T>>): Promise<T> {
  const { data, error, response } = await pending;
  if (response.ok) return data as T;
  const body = (error ?? {}) as Envelope;
  const code = typeof body.error?.code === 'string' ? body.error.code : null;
  const message = typeof body.error?.message === 'string' ? body.error.message : `Request failed (${response.status})`;
  const raw = response.headers.get('Retry-After');
  const parsed = raw === null ? NaN : Number(raw);
  throw new ApiError(response.status, code, message, Number.isFinite(parsed) ? parsed : null);
}

/** Plain-text message for an error banner; 401 is handled globally (back to login). */
export function describeError(err: unknown): { kind: 'rate_limited' | 'degraded' | 'error'; text: string } {
  if (err instanceof ApiError) {
    if (err.status === 429) {
      const wait = err.retryAfter === null ? 'a moment' : `${err.retryAfter} s`;
      return { kind: 'rate_limited', text: `Rate limit reached. Try again in ${wait}.` };
    }
    if (err.status === 503) {
      return {
        kind: 'degraded',
        text: 'Degraded mode: a dependency is unavailable, so answers and uploads may fail or be slower.',
      };
    }
    return { kind: 'error', text: err.message };
  }
  return { kind: 'error', text: err instanceof Error ? err.message : 'Something went wrong' };
}
