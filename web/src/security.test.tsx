import { readdirSync, readFileSync, statSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { beforeEach, describe, expect, it } from 'vitest';
import { setToken } from './api/auth';
import { fixtureFor } from './mocks/handlers';
import { server } from './mocks/server';
import { renderApp, stubViewport } from './test/utils';

type Json = Record<string, unknown>;
const SCRIPT = '<script>alert(1)</script>';
const IMG = '<img src=x onerror="window.__xss=1">';
const PAYLOAD = `${SCRIPT}${IMG}`;

beforeEach(() => {
  stubViewport(1280);
  setToken(null);
  delete (window as unknown as Json).__xss;
});

function expectInert() {
  expect(document.querySelector('script')).toBeNull();
  expect(document.querySelector('img')).toBeNull();
  expect((window as unknown as Json).__xss).toBeUndefined();
}

describe('hostile content renders as text', () => {
  it('answer, chunk text and title', async () => {
    server.use(
      http.post('*/v1/chats/:id/messages', () =>
        HttpResponse.json({ ...(fixtureFor('create_message', '200') as Json), content: PAYLOAD }),
      ),
      http.get('*/v1/documents/:id/chunks/:cid', () =>
        HttpResponse.json({
          ...(fixtureFor('get_chunk', '200') as Json),
          document_title: PAYLOAD,
          text: PAYLOAD,
          span: { start: 0, end: 5 },
        }),
      ),
    );
    const user = userEvent.setup();
    renderApp();
    await user.type(await screen.findByLabelText('Ask a question'), 'q{Enter}');
    expect(await screen.findByRole('article', { name: 'Answer' })).toHaveTextContent(SCRIPT);
    await user.click(await screen.findByRole('button', { name: new RegExp('alert\\(1\\)') }));
    const drawer = screen.getByTestId('drawer');
    await waitFor(() => expect(drawer).toHaveTextContent(IMG));
    expect(within(drawer).getByRole('heading', { level: 3 })).toHaveTextContent(SCRIPT);
    expectInert();
  });

  it('quarantine reason in the document list and queue', async () => {
    server.use(
      http.get('*/v1/me', () => HttpResponse.json({ labels: [], roles: ['admin'], tenant_id: 't', user_id: 'u' })),
      http.get('*/v1/documents', () =>
        HttpResponse.json({
          items: [{ ...(fixtureFor('list_documents', '200') as { items: Json[] }).items[0], status: 'quarantined', quarantine_reason: PAYLOAD }],
          next_cursor: null,
        }),
      ),
      http.get('*/v1/admin/quarantine', () =>
        HttpResponse.json({
          items: [{ id: 'q', document_id: 'doc_02', reason: PAYLOAD, detail: PAYLOAD, created_at: '2026-01-01T00:00:00Z' }],
          next_cursor: null,
        }),
      ),
    );
    renderApp('/documents');
    expect(await screen.findByText(`Quarantined: ${PAYLOAD}`)).toBeInTheDocument();
    await screen.findByRole('button', { name: 'Release doc_02' });
    expectInert();
  });
});

// source scans
const here = path.dirname(fileURLToPath(import.meta.url));
function sources(dir: string, ext: RegExp): string[] {
  return readdirSync(dir).flatMap((n) => {
    const p = path.join(dir, n);
    if (statSync(p).isDirectory()) return sources(p, ext);
    return ext.test(n) && !/\.test\.[tj]sx?$/.test(n) && !p.endsWith('schema.d.ts') ? [p] : [];
  });
}

describe('source hygiene', () => {
  it('has no raw HTML injection', () => {
    const files = sources(here, /\.(ts|tsx)$/);
    expect(files.length).toBeGreaterThan(10);
    const bad = files.filter((f) => /dangerouslySetInnerHTML|innerHTML/.test(readFileSync(f, 'utf8')));
    expect(bad).toEqual([]);
  });

  it('has no hex colours in components', () => {
    const bad = sources(here, /\.tsx$/).filter((f) => /#[0-9a-fA-F]{3,6}\b/.test(readFileSync(f, 'utf8')));
    expect(bad).toEqual([]);
  });
});
