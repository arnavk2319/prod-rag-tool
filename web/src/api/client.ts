import createClient, { type Middleware } from 'openapi-fetch';
import { getToken, markUnauthorized } from './auth';
import type { paths } from './schema';

const authMiddleware: Middleware = {
  onRequest({ request }) {
    const token = getToken();
    if (token) request.headers.set('Authorization', `Bearer ${token}`);
    return request;
  },
  onResponse({ response }) {
    if (response.status === 401) markUnauthorized();
    return response;
  },
};

const baseUrl = (import.meta.env.VITE_API_BASE_URL as string | undefined) || window.location.origin;

export const api = createClient<paths>({
  baseUrl,
  // resolve fetch lazily so test and dev mock servers that patch globalThis.fetch are honoured
  fetch: (request) => globalThis.fetch(request),
});
api.use(authMiddleware);
