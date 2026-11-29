import { act, fireEvent, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { getToken, setToken } from '../api/auth';
import { server } from '../mocks/server';
import { fixtureFor } from '../mocks/handlers';
import { renderApp, stubViewport } from '../test/utils';

type Json = Record<string, unknown>;
const msg = () => fixtureFor('create_message', '200') as Json;
const chunk = () => fixtureFor('get_chunk', '200') as Json;
const trace = () => fixtureFor('get_message_trace', '200') as Json;
const useMsg = (over: Json) =>
  server.use(http.post('*/v1/chats/:id/messages', () => HttpResponse.json({ ...msg(), ...over })));

beforeEach(() => {
  stubViewport(1280);
  setToken(null);
});

async function ask(user: ReturnType<typeof userEvent.setup>, text = 'flights?') {
  await user.type(await screen.findByLabelText('Ask a question'), text);
  await user.click(screen.getByRole('button', { name: 'Send' }));
}

describe('chat answer', () => {
  it('shows the answer with a named citation pill and the model badge', async () => {
    const user = userEvent.setup();
    renderApp();
    await ask(user);
    const pill = await screen.findByRole('button', { name: /Travel policy/ });
    expect(pill).toHaveAccessibleName(/Travel policy.*Travel > Flights.*p\.3/);
    expect(screen.getByRole('button', { name: 'answered by local-small' })).toBeInTheDocument();
    expect(screen.getByText(/Economy class is required/)).toBeInTheDocument();
  });
});

describe('source tab', () => {
  it('wraps the cited span, shifted by the chunk start, in <mark>', async () => {
    server.use(
      http.get('*/v1/documents/:id/chunks/:cid', () =>
        HttpResponse.json({ ...chunk(), span: { start: 100, end: 111 }, text: 'AAA BBB CCC' }),
      ),
    );
    useMsg({ citations: [{ chunk_id: 'chunk_07', document_id: 'doc_01', parent_id: 'p', span: { start: 104, end: 107 } }] });
    const user = userEvent.setup();
    renderApp();
    await ask(user);
    await user.click(await screen.findByRole('button', { name: /Travel policy/ }));
    const drawer = screen.getByTestId('drawer');
    const mark = await within(drawer).findByText('BBB');
    expect(mark.tagName).toBe('MARK');
    expect(drawer.querySelectorAll('mark')).toHaveLength(1);
  });

  it('shows Source not visible for a 404 chunk', async () => {
    server.use(http.get('*/v1/documents/:id/chunks/:cid', () => HttpResponse.json({ error: { code: 'not_found' } }, { status: 404 })));
    const user = userEvent.setup();
    renderApp();
    await ask(user);
    await user.click(await screen.findByRole('button', { name: /Source 1/ }));
    expect(await screen.findByText(/Source not visible/)).toBeInTheDocument();
  });

  it('keyboard only: type, Enter, Tab to pill, Enter, Esc returns focus to the pill', async () => {
    const user = userEvent.setup();
    renderApp();
    const input = await screen.findByLabelText('Ask a question');
    await user.type(input, 'flights?{Enter}');
    const pill = await screen.findByRole('button', { name: /Travel policy/ });
    pill.focus();
    await user.keyboard('{Enter}');
    expect(await screen.findByTestId('drawer')).toBeInTheDocument();
    expect(await screen.findByRole('tab', { name: 'Source' })).toHaveFocus();
    await user.keyboard('{Escape}');
    expect(screen.queryByTestId('drawer')).toBeNull();
    expect(pill).toHaveFocus();
  });
});

describe('trace tab', () => {
  it('opens from the model badge and omits question and answer text', async () => {
    server.use(
      http.get('*/v1/chats/:id/messages/:mid/trace', () =>
        HttpResponse.json({
          ...trace(),
          fallback_reasons: ['timeout'],
          attempts: [
            { model: 'local-big', outcome: 'timeout', latency_ms: 5000, tokens_in: 10, tokens_out: 0 },
            { model: 'local-small', outcome: 'ok', latency_ms: 2010, tokens_in: 812, tokens_out: 64 },
          ],
        }),
      ),
    );
    const user = userEvent.setup();
    renderApp();
    await ask(user, 'secret question text');
    await user.click(await screen.findByRole('button', { name: 'answered by local-small' }));
    const drawer = screen.getByTestId('drawer');
    expect(await within(drawer).findByText('chunk_07', { exact: false })).toHaveTextContent('doc_01 / chunk_07');
    expect(drawer).toHaveTextContent('0.820');
    expect(drawer).toHaveTextContent('local-big');
    expect(drawer).toHaveTextContent(/timeout · 5000 ms · 10 in \/ 0 out/);
    expect(drawer).toHaveTextContent('local-small');
    expect(drawer).toHaveTextContent(/812 in \/ 64 out/);
    expect(drawer).toHaveTextContent('idx_3');
    expect(drawer).toHaveTextContent('answer-v1');
    expect(drawer).toHaveTextContent('embed-small-v1');
    expect(drawer).toHaveTextContent('answered');
    expect(drawer).not.toHaveTextContent('secret question text');
    expect(drawer).not.toHaveTextContent('Economy class is required');
    expect(within(drawer).getByRole('tab', { name: 'Trace' })).toHaveAttribute('aria-selected', 'true');
  });
});

describe('state banners', () => {
  it('abstained', async () => {
    useMsg({ answer_status: 'abstained', citations: [], content: 'I cannot answer.' });
    const user = userEvent.setup();
    renderApp();
    await ask(user);
    expect(await screen.findByText(/No supporting evidence/)).toHaveAttribute('role', 'status');
  });

  it('evidence_only', async () => {
    useMsg({ answer_status: 'evidence_only', content: '' });
    const user = userEvent.setup();
    renderApp();
    await ask(user);
    expect(await screen.findByText(/Evidence only/)).toHaveAttribute('role', 'status');
  });

  it('fake-extractive shows the fallback banner', async () => {
    useMsg({ served_model: 'fake-extractive' });
    const user = userEvent.setup();
    renderApp();
    await ask(user);
    expect(await screen.findByText(/Fallback answer, no LLM/)).toBeInTheDocument();
  });

  it('429 shows an alert with the Retry-After seconds', async () => {
    server.use(
      http.post('*/v1/chats/:id/messages', () =>
        HttpResponse.json({ error: { code: 'rate_limited' } }, { status: 429, headers: { 'Retry-After': '30' } }),
      ),
    );
    const user = userEvent.setup();
    renderApp();
    await ask(user);
    expect(await screen.findByRole('alert')).toHaveTextContent('30 s');
  });

  it('503 shows the degraded mode alert', async () => {
    server.use(http.post('*/v1/chats/:id/messages', () => HttpResponse.json({ error: { code: 'unavailable' } }, { status: 503 })));
    const user = userEvent.setup();
    renderApp();
    await ask(user);
    expect(await screen.findByRole('alert')).toHaveTextContent(/Degraded mode/);
  });

  it('401 goes back to the login form', async () => {
    server.use(http.post('*/v1/chats/:id/messages', () => HttpResponse.json({ error: { code: 'unauthenticated' } }, { status: 401 })));
    const user = userEvent.setup();
    renderApp();
    await ask(user);
    expect(await screen.findByRole('heading', { name: 'Sign in' })).toBeInTheDocument();
    expect(getToken()).toBeNull();
  });
});

describe('loading skeleton', () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it('shows an elapsed timer while the answer is pending', async () => {
    let release: () => void = () => {};
    const gate = new Promise<void>((r) => (release = r));
    server.use(
      http.post('*/v1/chats/:id/messages', async () => {
        await gate;
        return HttpResponse.json(msg());
      }),
    );
    renderApp();
    const input = await screen.findByLabelText('Ask a question');
    // only the interval is faked; promises, microtasks and timeouts stay real
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
    fireEvent.change(input, { target: { value: 'slow one' } });
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    expect(await screen.findByText(/Waiting for an answer/)).toHaveTextContent('0 s elapsed');
    act(() => {
      vi.advanceTimersByTime(3000);
    });
    expect(screen.getByText(/Waiting for an answer/)).toHaveTextContent('3 s elapsed');
    expect(screen.getByRole('button', { name: 'Send' })).toBeDisabled();
    release();
    vi.useRealTimers();
    await waitFor(() => expect(screen.queryByText(/Waiting for an answer/)).toBeNull());
    expect(await screen.findByText(/Economy class/)).toBeInTheDocument();
  });
});

describe('responsive drawer and a11y', () => {
  it('narrow: a dialog sheet with Close and a labelled Source/Trace tablist', async () => {
    stubViewport(390);
    const user = userEvent.setup();
    renderApp();
    await ask(user);
    await user.click(await screen.findByRole('button', { name: /Travel policy/ }));
    const dialog = screen.getByRole('dialog');
    expect(within(dialog).getByRole('button', { name: 'Close' })).toBeInTheDocument();
    const tabs = within(dialog).getByRole('tablist', { name: 'Drawer sections' });
    expect(within(tabs).getAllByRole('tab').map((t) => t.textContent)).toEqual(['Source', 'Trace']);
  });

  it('wide: a complementary panel', async () => {
    const user = userEvent.setup();
    renderApp();
    await ask(user);
    await user.click(await screen.findByRole('button', { name: /Travel policy/ }));
    expect(screen.getByRole('complementary', { name: 'Details' })).toBeInTheDocument();
    expect(screen.queryByRole('dialog')).toBeNull();
  });
});
