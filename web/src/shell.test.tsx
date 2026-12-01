import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { beforeEach, describe, expect, it } from 'vitest';
import { server } from './mocks/server';
import { fixtureFor } from './mocks/handlers';
import { markUnauthorized, setToken, getToken } from './api/auth';
import { renderApp, stubViewport } from './test/utils';

const meWith = (roles: string[]) =>
  http.get('*/v1/me', () => HttpResponse.json({ labels: [], roles, tenant_id: 'ten_01', user_id: 'usr_01' }));

beforeEach(() => stubViewport(1280));

describe('Console shell tabs', () => {
  it('shows all five tabs for an admin', async () => {
    server.use(meWith(['admin']));
    renderApp();
    const list = screen.getByRole('tablist', { name: 'Console sections' });
    await waitFor(() => expect(within(list).getAllByRole('tab')).toHaveLength(5));
    expect(within(list).getAllByRole('tab').map((t) => t.textContent)).toEqual([
      'Chat',
      'Documents',
      'Index versions',
      'Traces',
      'System',
    ]);
  });

  it('hides Index versions and System for a viewer', async () => {
    server.use(meWith(['viewer']));
    renderApp();
    await screen.findByText(/viewer · ten_01/);
    const tabs = within(screen.getByRole('tablist')).getAllByRole('tab').map((t) => t.textContent);
    expect(tabs).toEqual(['Chat', 'Documents', 'Traces']);
  });

  it('shows not-found, not the page, for a viewer on an admin route', async () => {
    server.use(meWith(['viewer']));
    renderApp('/system');
    expect(await screen.findByRole('heading', { name: 'Not found' })).toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: 'System' })).toBeNull();
  });

  it('supports arrow, Home and End keys and keeps one tab in the Tab order', async () => {
    server.use(meWith(['admin']));
    const user = userEvent.setup();
    renderApp();
    await waitFor(() => expect(screen.getAllByRole('tab')).toHaveLength(5));
    const [chat, docs, , , system] = screen.getAllByRole('tab');
    expect(chat).toHaveAttribute('aria-selected', 'true');
    expect(chat).toHaveAttribute('tabindex', '0');
    expect(docs).toHaveAttribute('tabindex', '-1');
    chat!.focus();
    await user.keyboard('{ArrowRight}');
    expect(docs).toHaveFocus();
    await user.keyboard('{End}');
    expect(system).toHaveFocus();
    await user.keyboard('{ArrowRight}');
    expect(chat).toHaveFocus();
    await user.keyboard('{ArrowLeft}');
    expect(system).toHaveFocus();
    await user.keyboard('{Home}');
    expect(chat).toHaveFocus();
    await user.keyboard('{ArrowRight}{Enter}');
    expect(await screen.findByRole('heading', { name: 'Documents' })).toBeInTheDocument();
  });
});

describe('viewport modes', () => {
  it('wide: tabs are a tablist and there is no menu button', async () => {
    renderApp();
    expect(screen.getByRole('tablist')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Menu' })).toBeNull();
  });

  it('narrow: tabs collapse to a menu button', async () => {
    stubViewport(390);
    server.use(meWith(['admin']));
    const user = userEvent.setup();
    renderApp();
    expect(screen.queryByRole('tablist')).toBeNull();
    await user.click(screen.getByRole('button', { name: 'Menu' }));
    await waitFor(() => expect(within(screen.getByRole('navigation')).getAllByRole('link')).toHaveLength(5));
    await user.keyboard('{Escape}');
    expect(screen.queryByRole('link', { name: 'System' })).toBeNull();
  });
});

describe('drawer slot', () => {
  async function openFirstSource(user: ReturnType<typeof userEvent.setup>) {
    renderApp();
    await user.type(await screen.findByLabelText('Ask a question'), 'flights?');
    await user.click(screen.getByRole('button', { name: 'Send' }));
    await user.click(await screen.findByRole('button', { name: /Travel policy/ }));
    return screen.getByTestId('drawer');
  }

  it('wide: a side panel, closes with Escape', async () => {
    const user = userEvent.setup();
    const drawer = await openFirstSource(user);
    expect(drawer).toHaveAttribute('data-mode', 'panel');
    expect(drawer).toHaveAttribute('role', 'complementary');
    await user.keyboard('{Escape}');
    expect(screen.queryByTestId('drawer')).toBeNull();
  });

  it('narrow: a full-screen sheet with a Close button, closes with Escape', async () => {
    stubViewport(390);
    const user = userEvent.setup();
    const drawer = await openFirstSource(user);
    expect(drawer).toHaveAttribute('data-mode', 'sheet');
    expect(drawer).toHaveAttribute('role', 'dialog');
    expect(drawer.className).toMatch(/fixed/);
    expect(drawer.className).toMatch(/inset-0/);
    expect(within(drawer).getByRole('button', { name: 'Close' })).toBeInTheDocument();
    await user.keyboard('{Escape}');
    expect(screen.queryByTestId('drawer')).toBeNull();
  });
});

describe('data from the mock server', () => {
  it('renders the footer from GET /v1/config fixture', async () => {
    renderApp();
    const cfg = fixtureFor('get_config', '200') as { env: string; version: string; honesty_text: string };
    expect(await screen.findByText(`${cfg.env} · v${cfg.version} · ${cfg.honesty_text}`)).toBeInTheDocument();
  });

  it('renders the role badge from the GET /v1/me fixture', async () => {
    renderApp();
    expect(await screen.findByText(/analyst · ten_01/)).toBeInTheDocument();
  });
});

describe('auth', () => {
  it('a 401 shows the login state and the token is never persisted', async () => {
    setToken('test-token');
    server.use(http.get('*/v1/me', () => HttpResponse.json({ error: { code: 'unauthenticated' } }, { status: 401 })));
    renderApp();
    expect(await screen.findByRole('heading', { name: 'Sign in' })).toBeInTheDocument();
    expect(getToken()).toBeNull();
    expect(JSON.stringify({ ...localStorage })).not.toMatch(/token/i);
    expect(JSON.stringify({ ...sessionStorage })).not.toMatch(/token/i);
  });

  it('markUnauthorized is idempotent', () => {
    markUnauthorized();
    markUnauthorized();
    expect(getToken()).toBeNull();
  });
});
