import { useState, type FormEvent } from 'react';
import { ApiError, describeError } from '../api/errors';
import { useLogin } from '../api/queries';

export function Login() {
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const login = useLogin();

  function onSubmit(e: FormEvent) {
    e.preventDefault();
    if (!username || !password) return;
    login.mutate({ username, password });
  }

  let message: string | null = null;
  if (login.error) {
    message =
      login.error instanceof ApiError && login.error.status === 401
        ? 'Wrong username or password.'
        : describeError(login.error).text;
  }

  return (
    <main className="mx-auto mt-24 max-w-md rounded-console border border-hairline bg-panel p-6 font-sans text-ink">
      <h1 className="mb-1 text-xl font-semibold">Sign in</h1>
      <p className="mb-4 text-ink-muted">Sign in to the RAG Console. Your session is kept in memory only.</p>
      <form onSubmit={onSubmit} className="space-y-3">
        <div>
          <label htmlFor="login-username" className="mb-1 block text-sm font-medium">
            Username
          </label>
          <input
            id="login-username"
            autoComplete="username"
            value={username}
            onChange={(e) => setUsername(e.target.value)}
            className="w-full rounded-console-sm border border-edge bg-panel px-3 py-2"
          />
        </div>
        <div>
          <label htmlFor="login-password" className="mb-1 block text-sm font-medium">
            Password
          </label>
          <input
            id="login-password"
            type="password"
            autoComplete="current-password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            className="w-full rounded-console-sm border border-edge bg-panel px-3 py-2"
          />
        </div>
        {message && (
          <p role="alert" className="rounded-console-sm bg-danger-soft px-3 py-2 text-sm text-danger">
            {message}
          </p>
        )}
        <button
          type="submit"
          disabled={login.isPending}
          className="rounded-console-sm bg-accent px-4 py-2 text-accent-ink disabled:cursor-not-allowed disabled:bg-panel-muted disabled:text-ink-muted"
        >
          {login.isPending ? 'Signing in…' : 'Sign in'}
        </button>
      </form>
    </main>
  );
}
