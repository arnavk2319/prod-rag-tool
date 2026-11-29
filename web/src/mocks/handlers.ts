import { http, HttpResponse, type HttpHandler } from 'msw';
import snapshot from '../../../tests/contract/openapi.snapshot.json';

// Every fixture in tests/contract/fixtures, keyed by file path, named <operationId>.<status>.json.
const fixtureModules = import.meta.glob('../../../tests/contract/fixtures/*.json', {
  eager: true,
  import: 'default',
}) as Record<string, unknown>;

const fixtures = new Map<string, unknown>();
for (const [file, body] of Object.entries(fixtureModules)) {
  const name = file.split('/').pop()!.replace(/\.json$/, '');
  fixtures.set(name, body);
}

const METHODS = ['get', 'post', 'put', 'patch', 'delete'] as const;
const SUCCESS = ['200', '201', '202'];

/** OpenAPI path to MSW path: `{id}` becomes `:id`, literal colons (`:release`) are escaped. */
export function toMswPath(openapiPath: string): string {
  return '*' + openapiPath.replace(/:/g, '\\:').replace(/\{([^}]+)\}/g, ':$1');
}

/** Fixture for an operation and status, if one exists. */
export function fixtureFor(operationId: string, status: string): unknown {
  return fixtures.get(`${operationId}.${status}`);
}

interface Operation {
  operationId: string;
  responses: Record<string, unknown>;
}

export function buildHandlers(): HttpHandler[] {
  const handlers: HttpHandler[] = [];
  const paths = snapshot.paths as Record<string, Record<string, Operation>>;
  for (const [path, item] of Object.entries(paths)) {
    for (const method of METHODS) {
      const op = item[method];
      if (!op) continue;
      const status = SUCCESS.find((s) => s in op.responses && fixtures.has(`${op.operationId}.${s}`));
      const successStatus = status ?? SUCCESS.find((s) => s in op.responses) ?? '200';
      // Operations without a fixture still get a handler, answering an empty object.
      const body = status ? fixtures.get(`${op.operationId}.${status}`) : {};
      handlers.push(
        http[method](toMswPath(path), () => HttpResponse.json(body as object, { status: Number(successStatus) })),
      );
    }
  }
  return handlers;
}

export const handlers = buildHandlers();
