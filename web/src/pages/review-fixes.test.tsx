import { fireEvent, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { markUnauthorized, setToken } from '../api/auth';
import { fixtureFor } from '../mocks/handlers';
import { server } from '../mocks/server';
import { renderApp, stubViewport } from '../test/utils';

type Json = Record<string, unknown>;
const doc = () => (fixtureFor('list_documents', '200') as { items: Json[] }).items[0]!;
const as = (role: string) =>
  server.use(http.get('*/v1/me', () => HttpResponse.json({ labels: ['finance'], roles: [role], tenant_id: 'ten_01', user_id: 'usr_01' })));

beforeEach(() => {
  stubViewport(1280);
  setToken(null);
});

describe('review round 1 fixes', () => {
  it('shows a failure when the file cannot be read', async () => {
    as('analyst');
    const spy = vi.spyOn(FileReader.prototype, 'readAsDataURL').mockImplementation(function (this: FileReader) {
      queueMicrotask(() => this.onerror?.(new ProgressEvent('error') as ProgressEvent<FileReader>));
    });
    renderApp('/documents');
    const input = await screen.findByLabelText('Files');
    fireEvent.change(input, { target: { files: [new File(['x'], 'a.txt', { type: 'text/plain' })] } });
    fireEvent.click(screen.getByRole('button', { name: 'Upload' }));
    expect(await screen.findByText('Upload failed')).toBeInTheDocument();
    expect(screen.getByText(/Could not read the file/)).toBeInTheDocument();
    spy.mockRestore();
  });

  it('bulk delete reports how many deletions failed', async () => {
    server.use(
      http.get('*/v1/documents', () =>
        HttpResponse.json({ items: [doc(), { ...doc(), id: 'doc_02', title: 'Payroll' }], next_cursor: null }),
      ),
      http.delete('*/v1/documents/:id', ({ params }) =>
        params.id === 'doc_02'
          ? HttpResponse.json({ error: { code: 'forbidden', message: 'no', request_id: 'r' } }, { status: 403 })
          : HttpResponse.json({ id: 'doc_01', status: 'deleted' }),
      ),
    );
    as('admin');
    const user = userEvent.setup();
    renderApp('/documents');
    await user.click(await screen.findByRole('checkbox', { name: 'Select Travel policy' }));
    await user.click(screen.getByRole('checkbox', { name: 'Select Payroll' }));
    await user.click(screen.getByRole('button', { name: 'Delete 2 selected' }));
    expect(await screen.findByText('1 document(s) could not be deleted.')).toBeInTheDocument();
  });

  it('non-admins see no selection checkboxes', async () => {
    as('analyst');
    renderApp('/documents');
    await screen.findByText('Travel policy');
    expect(screen.queryByRole('checkbox')).toBeNull();
  });

  it('narrow sheet keeps Tab inside', async () => {
    stubViewport(390);
    const user = userEvent.setup();
    renderApp();
    await user.type(await screen.findByLabelText('Ask a question'), 'q');
    await user.click(screen.getByRole('button', { name: 'Send' }));
    await user.click(await screen.findByRole('button', { name: /Travel policy/ }));
    const sheet = screen.getByRole('dialog');
    const close = within(sheet).getByRole('button', { name: 'Close' });
    close.focus();
    await user.tab();
    expect(sheet.contains(document.activeElement)).toBe(true);
    await user.tab({ shift: true });
    await user.tab({ shift: true });
    expect(sheet.contains(document.activeElement)).toBe(true);
  });

  it('a retry after a failed message reuses the created chat', async () => {
    let creates = 0;
    let first = true;
    server.use(
      http.post('*/v1/chats', () => (creates++, HttpResponse.json({ ...(fixtureFor('create_chat', '201') as Json) }, { status: 201 }))),
      http.post('*/v1/chats/:id/messages', () => {
        if (first) {
          first = false;
          return HttpResponse.json({ error: { code: 'internal_error', message: 'boom', request_id: 'r' } }, { status: 500 });
        }
        return HttpResponse.json(fixtureFor('create_message', '200') as Json);
      }),
    );
    markUnauthorized();
    setToken(null);
    const user = userEvent.setup();
    renderApp();
    await user.type(await screen.findByLabelText('Ask a question'), 'q');
    await user.click(screen.getByRole('button', { name: 'Send' }));
    expect(await screen.findByText('boom')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Send' }));
    await waitFor(() => expect(screen.getAllByRole('article', { name: 'Answer' })).toHaveLength(1));
    expect(creates).toBe(1);
  });
});
