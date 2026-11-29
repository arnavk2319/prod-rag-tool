import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { beforeEach, describe, expect, it } from 'vitest';
import { setToken } from '../api/auth';
import { fixtureFor } from '../mocks/handlers';
import { server } from '../mocks/server';
import { renderApp, stubViewport } from '../test/utils';

type Json = Record<string, unknown>;
const doc = () => (fixtureFor('list_documents', '200') as { items: Json[] }).items[0]!;
const job = () => fixtureFor('get_job', '200') as Json;

const as = (role: string) =>
  server.use(http.get('*/v1/me', () => HttpResponse.json({ labels: ['finance'], roles: [role], tenant_id: 'ten_01', user_id: 'usr_01' })));

beforeEach(() => {
  stubViewport(1280);
  setToken(null);
});

describe('document list', () => {
  it('shows status badges, quarantine reason and checkboxes; delete is admin only', async () => {
    server.use(
      http.get('*/v1/documents', () =>
        HttpResponse.json({
          items: [doc(), { ...doc(), id: 'doc_02', title: 'Payroll', status: 'quarantined', quarantine_reason: 'pii_detected' }],
          next_cursor: null,
        }),
      ),
    );
    as('admin');
    renderApp('/documents');
    expect(await screen.findByText('Travel policy')).toBeInTheDocument();
    expect(screen.getByText('live')).toBeInTheDocument();
    expect(screen.getAllByText('quarantined').length).toBeGreaterThan(0);
    expect(screen.getByText(/Quarantined: pii_detected/)).toBeInTheDocument();
    expect(screen.getByRole('checkbox', { name: 'Select Payroll' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Delete Payroll' })).toBeInTheDocument();
  });

  it('admin delete calls DELETE; selecting enables bulk delete', async () => {
    const deleted: string[] = [];
    server.use(http.delete('*/v1/documents/:id', ({ params }) => (deleted.push(String(params.id)), HttpResponse.json({}))));
    as('admin');
    const user = userEvent.setup();
    renderApp('/documents');
    await user.click(await screen.findByRole('checkbox', { name: 'Select Travel policy' }));
    await user.click(screen.getByRole('button', { name: 'Delete 1 selected' }));
    await waitFor(() => expect(deleted).toEqual(['doc_01']));
  });

  it('analyst has no delete button', async () => {
    as('analyst');
    renderApp('/documents');
    await screen.findByText('Travel policy');
    expect(screen.queryByRole('button', { name: /^Delete/ })).toBeNull();
  });

  it('viewer has no upload form', async () => {
    as('viewer');
    renderApp('/documents');
    await screen.findByText('Travel policy');
    expect(screen.queryByLabelText('Files')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Upload' })).toBeNull();
  });
});

describe('upload', () => {
  async function upload(user: ReturnType<typeof userEvent.setup>) {
    const file = new File(['hello'], 'notes.txt', { type: 'text/plain' });
    await user.upload(await screen.findByLabelText('Files'), file);
    await user.click(screen.getByRole('button', { name: 'Upload' }));
  }

  it('polls the job from running to succeeded', async () => {
    let calls = 0;
    let body: Json | null = null;
    server.use(
      http.post('*/v1/documents', async ({ request }) => {
        body = (await request.json()) as Json;
        return HttpResponse.json({ document_id: 'doc_01', job_id: 'job_01', status: 'received' }, { status: 202 });
      }),
      http.get('*/v1/jobs/:id', () => HttpResponse.json({ ...job(), state: ++calls === 1 ? 'running' : 'succeeded' })),
    );
    const user = userEvent.setup();
    renderApp('/documents');
    await upload(user);
    const row = await screen.findByRole('list', { name: 'Uploads' });
    expect(await within(row).findByText('running')).toBeInTheDocument();
    expect(await within(row).findByText('succeeded', {}, { timeout: 4000 })).toBeInTheDocument();
    expect(body).toMatchObject({ filename: 'notes.txt', acl_labels: ['finance'] });
  }, 10000);

  it('a failed job shows its reason', async () => {
    server.use(http.get('*/v1/jobs/:id', () => HttpResponse.json({ ...job(), state: 'failed', error: 'unsupported_format' })));
    const user = userEvent.setup();
    renderApp('/documents');
    await upload(user);
    expect(await screen.findByText('Reason: unsupported_format')).toBeInTheDocument();
  });
});

describe('quarantine queue', () => {
  it('admin sees it and Release/Delete call the POST endpoints', async () => {
    const hits: string[] = [];
    server.use(
      http.post('*/v1/admin/quarantine/:action', ({ params }) => (hits.push(String(params.action)), HttpResponse.json({}))),
    );
    as('admin');
    const user = userEvent.setup();
    renderApp('/documents');
    expect(await screen.findByRole('heading', { name: 'Quarantine queue' })).toBeInTheDocument();
    await user.click(await screen.findByRole('button', { name: 'Release doc_02' }));
    await waitFor(() => expect(hits).toEqual(['q_01:release']));
    await user.click(await screen.findByRole('button', { name: 'Delete quarantined doc_02' }));
    await waitFor(() => expect(hits).toEqual(['q_01:release', 'q_01:delete']));
  });

  it.each(['analyst', 'viewer'])('%s does not see it and never requests it', async (role) => {
    let asked = false;
    server.use(http.get('*/v1/admin/quarantine', () => ((asked = true), HttpResponse.json({ items: [] }))));
    as(role);
    renderApp('/documents');
    await screen.findByText('Travel policy');
    expect(screen.queryByRole('heading', { name: 'Quarantine queue' })).toBeNull();
    expect(asked).toBe(false);
  });
});
