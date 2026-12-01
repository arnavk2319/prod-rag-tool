import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { readFileSync, readdirSync, statSync } from 'node:fs';
import { join } from 'node:path';
import { beforeEach, describe, expect, it } from 'vitest';
import { setToken } from '../api/auth';
import { TracePane } from '../components/TracePane';
import { QueryClientProvider } from '@tanstack/react-query';
import { makeQueryClient } from '../App';
import { fixtureFor } from '../mocks/handlers';
import { server } from '../mocks/server';
import { renderApp, stubViewport } from '../test/utils';
import { render } from '@testing-library/react';

type Json = Record<string, unknown>;
const TraceHost = ({ trace }: { trace: React.ComponentProps<typeof TracePane>['trace'] }) => (
  <QueryClientProvider client={makeQueryClient()}>
    <TracePane trace={trace} />
  </QueryClientProvider>
);
const as = (role: string) =>
  server.use(http.get('*/v1/me', () => HttpResponse.json({ labels: [], roles: [role], tenant_id: 'ten_01', user_id: 'usr_01' })));
const version = (over: Json) => ({ ...(fixtureFor('list_index_versions', '200') as { items: Json[] }).items[0]!, ...over });
const versionsAre = (items: Json[]) =>
  server.use(http.get('*/v1/admin/index/versions', () => HttpResponse.json({ items, next_cursor: null })));
const err = (status: number, code: string, message: string) => HttpResponse.json({ error: { code, message, request_id: 'req-1' } }, { status });

beforeEach(() => {
  stubViewport(1280);
  setToken(null);
});

describe('visibility', () => {
  it('admin sees Index versions and System tabs; viewer sees Traces only', async () => {
    as('viewer');
    const v = renderApp('/traces');
    await screen.findByText(/viewer · ten_01/);
    const names = within(screen.getByRole('tablist')).getAllByRole('tab').map((t) => t.textContent);
    expect(names).toEqual(['Chat', 'Documents', 'Traces']);
    expect(screen.queryByText('Index versions')).toBeNull();
    v.unmount();
  });

  it.each(['/index-versions', '/system'])('viewer on %s gets not-found and no admin request', async (path) => {
    let asked = false;
    server.use(
      http.get('*/v1/admin/*', () => ((asked = true), HttpResponse.json({}))),
    );
    as('viewer');
    renderApp(path);
    expect(await screen.findByRole('heading', { name: 'Not found' })).toBeInTheDocument();
    expect(asked).toBe(false);
  });

  it('an unknown route is not-found', async () => {
    renderApp('/nope');
    expect(await screen.findByRole('heading', { name: 'Not found' })).toBeInTheDocument();
  });

  it('Traces is reachable by a viewer', async () => {
    as('viewer');
    renderApp('/traces');
    expect(await screen.findByRole('heading', { name: 'Traces' })).toBeInTheDocument();
  });
});

describe('index versions', () => {
  it('lists version, status, parent and gate metrics with a captioned table', async () => {
    as('admin');
    renderApp('/index-versions');
    const table = await screen.findByRole('table');
    expect(within(table).getByText(/Index versions with their data gate result/)).toBeInTheDocument();
    expect(within(table).getByText('idx_3')).toBeInTheDocument();
    expect(within(table).getByText('idx_2')).toBeInTheDocument();
    expect(within(table).getByText('Gate passed')).toBeInTheDocument();
    expect(within(table).getByText('recall_at_5: 0.91')).toBeInTheDocument();
    expect(within(table).getAllByRole('columnheader').length).toBe(5);
  });

  it('gate failed: commit is aria-disabled with a reason and sends no request', async () => {
    let posted = false;
    server.use(http.post('*/v1/admin/index/versions/:v/commit', () => ((posted = true), HttpResponse.json({}))));
    versionsAre([version({ gate_passed: false })]);
    as('admin');
    const user = userEvent.setup();
    renderApp('/index-versions');
    const commit = await screen.findByRole('button', { name: 'Commit idx_3' });
    expect(commit).toHaveAttribute('aria-disabled', 'true');
    expect(commit).toHaveAccessibleDescription(/data gate failed/);
    await user.click(commit);
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(posted).toBe(false);
  });

  it('staged with gate not yet run (null): commit is enabled and the gate state is explained', async () => {
    versionsAre([version({ status: 'staged', gate_passed: null, gate_metrics: {} })]);
    as('admin');
    renderApp('/index-versions');
    const commit = await screen.findByRole('button', { name: 'Commit idx_3' });
    expect(commit).not.toHaveAttribute('aria-disabled', 'true');
    expect(screen.getByText('Gate runs on commit')).toBeInTheDocument();
  });

  it('gate passed: request is sent only after confirming; dialog names the version', async () => {
    let posted = '';
    server.use(http.post('*/v1/admin/index/versions/:v/commit', ({ params }) => ((posted = String(params.v)), HttpResponse.json(version({ status: 'committed' })))));
    as('admin');
    const user = userEvent.setup();
    renderApp('/index-versions');
    await user.click(await screen.findByRole('button', { name: 'Commit idx_3' }));
    const dialog = await screen.findByRole('dialog', { name: 'Commit index version' });
    expect(within(dialog).getByText(/Commit idx_3\?/)).toBeInTheDocument();
    expect(posted).toBe('');
    await user.click(within(dialog).getByRole('button', { name: 'Commit' }));
    await waitFor(() => expect(posted).toBe('idx_3'));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(await screen.findByText('Commit of idx_3 succeeded.')).toBeInTheDocument();
  });

  it('Escape cancels without a request and focus returns to the opener', async () => {
    let posted = false;
    server.use(http.post('*/v1/admin/index/versions/:v/commit', () => ((posted = true), HttpResponse.json({}))));
    as('admin');
    const user = userEvent.setup();
    renderApp('/index-versions');
    const opener = await screen.findByRole('button', { name: 'Commit idx_3' });
    await user.click(opener);
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByRole('button', { name: 'Cancel' })).toHaveFocus();
    await user.keyboard('{Escape}');
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(opener).toHaveFocus();
    expect(posted).toBe(false);
  });

  it('traps Tab inside the dialog (keyboard only)', async () => {
    as('admin');
    const user = userEvent.setup();
    renderApp('/index-versions');
    await user.click(await screen.findByRole('button', { name: 'Commit idx_3' }));
    const dialog = await screen.findByRole('dialog');
    const cancel = within(dialog).getByRole('button', { name: 'Cancel' });
    const ok = within(dialog).getByRole('button', { name: 'Commit' });
    expect(cancel).toHaveFocus();
    await user.tab();
    expect(ok).toHaveFocus();
    await user.tab();
    expect(cancel).toHaveFocus();
    await user.tab({ shift: true });
    expect(ok).toHaveFocus();
    await user.keyboard('{Enter}');
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  });

  it('an API rejection keeps the dialog open and shows the error', async () => {
    server.use(http.post('*/v1/admin/index/versions/:v/commit', () => err(409, 'conflict', 'data gate failed')));
    as('admin');
    const user = userEvent.setup();
    renderApp('/index-versions');
    await user.click(await screen.findByRole('button', { name: 'Commit idx_3' }));
    await user.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Commit' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('data gate failed');
    expect(screen.getByRole('dialog')).toBeInTheDocument();
  });

  it('rollback confirms and posts the parent version', async () => {
    let posted = '';
    server.use(http.post('*/v1/admin/index/versions/:v/rollback', ({ params }) => ((posted = String(params.v)), HttpResponse.json(version({})))));
    versionsAre([version({ status: 'committed' })]);
    as('admin');
    const user = userEvent.setup();
    renderApp('/index-versions');
    await user.click(await screen.findByRole('button', { name: 'Roll back idx_3 to idx_2' }));
    const dialog = await screen.findByRole('dialog', { name: 'Roll back index' });
    expect(dialog).toHaveTextContent('Roll back to idx_2?');
    await user.click(within(dialog).getByRole('button', { name: 'Roll back' }));
    await waitFor(() => expect(posted).toBe('idx_2'));
  });

  it('stage confirms; a 501 stub shows an error instead of success', async () => {
    server.use(http.post('*/v1/admin/index/versions/:v/stage', () => err(501, 'internal_error', 'not implemented')));
    versionsAre([version({ status: 'building', gate_passed: null, gate_metrics: {} })]);
    as('admin');
    const user = userEvent.setup();
    renderApp('/index-versions');
    await user.click(await screen.findByRole('button', { name: 'Stage idx_3' }));
    await user.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Stage' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('not implemented');
    expect(screen.queryByText(/succeeded/)).toBeNull();
  });
});

describe('traces', () => {
  it('lists time, outcome, served model, latency and trace id; no question/answer text; row opens the Trace card', async () => {
    as('viewer');
    const user = userEvent.setup();
    renderApp('/traces');
    const table = await screen.findByRole('table');
    expect(within(table).getByText('answered')).toBeInTheDocument();
    expect(within(table).getByText('local-small')).toBeInTheDocument();
    expect(within(table).getByText('2140 ms')).toBeInTheDocument();
    await user.click(within(table).getByRole('button', { name: 'Open trace 9f2c1d7a3b4e4f10' }));
    const card = await screen.findByRole('article', { name: 'Trace' });
    expect(within(card).getByText('Total latency')).toBeInTheDocument();
    expect(within(card).getByText('doc_01 / chunk_07')).toBeInTheDocument();
  });

  it('renders no question or answer text even if the API sent some', async () => {
    const t = { ...(fixtureFor('get_trace', '200') as Json), question: 'SECRET-QUESTION', answer: 'SECRET-ANSWER' };
    server.use(http.get('*/v1/traces/:id', () => HttpResponse.json(t)));
    as('viewer');
    const user = userEvent.setup();
    const { container } = renderApp('/traces');
    await user.click(await screen.findByRole('button', { name: /Open trace/ }));
    await screen.findByRole('article', { name: 'Trace' });
    expect(container.ownerDocument.body.textContent).not.toMatch(/SECRET-(QUESTION|ANSWER)/);
  });

  it('shows an error state when the list fails', async () => {
    server.use(http.get('*/v1/traces', () => err(500, 'internal_error', 'boom')));
    as('viewer');
    renderApp('/traces');
    expect(await screen.findByRole('alert')).toHaveTextContent('boom');
  });

  it('the Traces tab and the Chat drawer render the same Trace card for the same fixture', async () => {
    const strip = (html: string) => html.replace(/<section aria-label="Versions">.*?<\/section>/s, '');
    const a = render(<TraceHost trace={{ traceId: '9f2c1d7a3b4e4f10' }} />);
    await screen.findByRole('article', { name: 'Trace' });
    const byId = strip(a.container.innerHTML);
    a.unmount();
    const b = render(<TraceHost trace={{ chatId: 'chat_01', messageId: 'msg_01' }} />);
    await screen.findByRole('article', { name: 'Trace' });
    expect(strip(b.container.innerHTML)).toBe(byId);
  });
});

describe('system', () => {
  const health = (services: Json[]) => server.use(http.get('*/v1/admin/system/health', () => HttpResponse.json({ services })));

  it('one row per service; link buttons use the API link; not-started is disabled', async () => {
    health([
      { name: 'postgres', status: 'ok', link: null, detail: null },
      { name: 'grafana', status: 'ok', link: 'http://example.test:3300', detail: null },
      { name: 'mlflow', status: 'not_started', link: 'http://example.test:5500', detail: 'host does not resolve' },
    ]);
    as('admin');
    renderApp('/system');
    const table = await screen.findByRole('table', { name: /Service health|Live status/ });
    expect(within(table).getAllByRole('row')).toHaveLength(4);
    expect(screen.getByRole('link', { name: 'Open Grafana' })).toHaveAttribute('href', 'http://example.test:3300/');
    const ml = screen.getByRole('button', { name: /Open MLflow \(not started\)/ });
    expect(ml).toHaveAttribute('aria-disabled', 'true');
    expect(screen.queryByRole('link', { name: 'Open MLflow' })).toBeNull();
    expect(within(table).getByText('not started')).toBeInTheDocument();
  });

  it('renders all three tool links with overridden ports', async () => {
    health([
      { name: 'mlflow', status: 'ok', link: 'http://example.test:5055', detail: null },
      { name: 'prometheus', status: 'ok', link: 'http://example.test:9191', detail: null },
      { name: 'grafana', status: 'ok', link: 'http://example.test:3300', detail: null },
    ]);
    as('admin');
    renderApp('/system');
    expect(await screen.findByRole('link', { name: 'Open MLflow' })).toHaveAttribute('href', 'http://example.test:5055/');
    expect(screen.getByRole('link', { name: 'Open Prometheus' })).toHaveAttribute('href', 'http://example.test:9191/');
    expect(screen.getByRole('link', { name: 'Open Grafana' })).toHaveAttribute('href', 'http://example.test:3300/');
  });

  it('a changed base URL changes the href; javascript: links are not rendered', async () => {
    health([
      { name: 'grafana', status: 'ok', link: 'https://console.example.test:3000', detail: null },
      { name: 'prometheus', status: 'ok', link: 'javascript:alert(1)', detail: null },
    ]);
    as('admin');
    renderApp('/system');
    expect(await screen.findByRole('link', { name: 'Open Grafana' })).toHaveAttribute('href', 'https://console.example.test:3000/');
    expect(screen.queryByRole('link', { name: 'Open Prometheus' })).toBeNull();
    expect(screen.getByRole('button', { name: /Open Prometheus/ })).toHaveAttribute('aria-disabled', 'true');
  });

  it('kill switch asks for confirmation then PUTs the flag', async () => {
    let body: Json | null = null;
    server.use(
      http.get('*/v1/admin/flags/:key', () => HttpResponse.json({ key: 'generation_enabled', value: true })),
      http.put('*/v1/admin/flags/:key', async ({ request, params }) => {
        body = { key: params.key, ...((await request.json()) as Json) };
        return HttpResponse.json({ key: 'generation_enabled', value: false });
      }),
    );
    as('admin');
    const user = userEvent.setup();
    renderApp('/system');
    await user.click(await screen.findByRole('button', { name: 'Disable generation' }));
    expect(body).toBeNull();
    await user.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Disable' }));
    await waitFor(() => expect(body).toEqual({ key: 'generation_enabled', value: false }));
    expect(await screen.findByText('disabled')).toBeInTheDocument();
    expect(await screen.findByRole('button', { name: 'Enable generation' })).toBeInTheDocument();
  });

  it('registry pointers 501 shows a graceful not-available note', async () => {
    server.use(http.get('*/v1/admin/registry/pointers', () => err(501, 'internal_error', 'not implemented')));
    as('admin');
    renderApp('/system');
    expect(await screen.findByText(/Registry pointers are not available yet/)).toBeInTheDocument();
  });

  it('registry pointers are listed and saved', async () => {
    let saved: Json | null = null;
    server.use(http.put('*/v1/admin/registry/pointers', async ({ request }) => ((saved = (await request.json()) as Json), HttpResponse.json(saved))));
    as('admin');
    const user = userEvent.setup();
    renderApp('/system');
    const input = await screen.findByDisplayValue('idx_3');
    await user.clear(input);
    await user.type(input, 'idx_2');
    await user.click(screen.getByRole('button', { name: 'Save pointers' }));
    await waitFor(() => expect(saved).toEqual({ pointers: [{ name: 'active_index', ref: 'idx_2' }] }));
  });

  it('audit verify shows ok and the first bad seq', async () => {
    as('admin');
    const user = userEvent.setup();
    renderApp('/system');
    await user.click(await screen.findByRole('button', { name: 'Verify audit chain' }));
    expect(await screen.findByText('Chain ok: 41 entries checked.')).toBeInTheDocument();
    server.use(http.post('*/v1/admin/audit\\:verify', () => HttpResponse.json({ ok: false, checked: 9, first_bad_seq: 7 })));
    await user.click(screen.getByRole('button', { name: 'Verify audit chain' }));
    expect(await screen.findByText(/broken at entry 7/)).toBeInTheDocument();
  });

  it('shows the real-versus-simulated statement from config', async () => {
    as('admin');
    renderApp('/system');
    const sec = await screen.findByRole('region', { name: 'Real versus simulated' });
    await waitFor(() => expect(sec).toHaveTextContent('simulated'));
    expect(sec).toHaveTextContent('Local models and simulated providers.');
  });
});

describe('source hygiene', () => {
  function walk(dir: string): string[] {
    return readdirSync(dir).flatMap((n) => {
      const p = join(dir, n);
      return statSync(p).isDirectory() ? walk(p) : [p];
    });
  }
  const src = walk(join(process.cwd(), 'src')).filter((f) => /\.tsx?$/.test(f) && !/\.test\.tsx?$/.test(f) && !f.endsWith('schema.d.ts'));

  it('has no hex colours in tsx and no hardcoded localhost in shipped source', () => {
    for (const f of src) {
      const text = readFileSync(f, 'utf8');
      if (f.endsWith('.tsx')) expect(text, f).not.toMatch(/#[0-9a-fA-F]{3,6}\b/);
      if (!f.includes('/mocks/')) expect(text, f).not.toMatch(/localhost/);
      expect(text, f).not.toMatch(/dangerouslySetInnerHTML/);
    }
  });
});
