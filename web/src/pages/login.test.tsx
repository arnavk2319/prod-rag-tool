import { screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { getToken, markUnauthorized, setToken } from '../api/auth';
import { server } from '../mocks/server';
import { fixtureFor } from '../mocks/handlers';
import { renderApp, stubViewport } from '../test/utils';

beforeEach(() => {
  stubViewport(1280);
  setToken(null);
  markUnauthorized();
});

async function fill(user: ReturnType<typeof userEvent.setup>) {
  await user.type(screen.getByLabelText('Username'), 'ana');
  await user.type(screen.getByLabelText('Password'), 'pw-value');
  await user.click(screen.getByRole('button', { name: 'Sign in' }));
}

describe('Login', () => {
  it('has labelled fields', () => {
    renderApp();
    expect(screen.getByLabelText('Username')).toBeInTheDocument();
    expect(screen.getByLabelText('Password')).toHaveAttribute('type', 'password');
  });

  it('success keeps the token in memory and shows the header identity', async () => {
    const user = userEvent.setup();
    renderApp();
    await fill(user);
    expect(await screen.findByText(/analyst · ten_01/)).toBeInTheDocument();
    const issued = (fixtureFor('login', '200') as { access_token: string }).access_token;
    expect(getToken()).toBe(issued);
    expect(screen.getByTestId('user-id')).toHaveTextContent('usr_01');
    expect(JSON.stringify({ ...localStorage, ...sessionStorage })).not.toContain(issued);
  });

  it('refetches /v1/config with the token after login', async () => {
    const auths: (string | null)[] = [];
    server.use(
      http.get('*/v1/config', ({ request }) => {
        auths.push(request.headers.get('authorization'));
        return HttpResponse.json(fixtureFor('get_config', '200') as object);
      }),
    );
    const user = userEvent.setup();
    renderApp();
    await fill(user);
    await screen.findByText(/analyst · ten_01/);
    await vi.waitFor(() => expect(auths.some((a) => a?.startsWith('Bearer '))).toBe(true));
  });

  it('wrong password shows a plain message', async () => {
    server.use(http.post('*/v1/auth/login', () => HttpResponse.json({ error: { code: 'unauthenticated' } }, { status: 401 })));
    const user = userEvent.setup();
    renderApp();
    await fill(user);
    expect(await screen.findByText('Wrong username or password.')).toBeInTheDocument();
  });

  it('429 shows the Retry-After seconds', async () => {
    server.use(
      http.post('*/v1/auth/login', () =>
        HttpResponse.json({ error: { code: 'rate_limited', message: 'Too many requests' } }, { status: 429, headers: { 'Retry-After': '17' } }),
      ),
    );
    const user = userEvent.setup();
    renderApp();
    await fill(user);
    expect(await screen.findByRole('alert')).toHaveTextContent('17 s');
  });
});
