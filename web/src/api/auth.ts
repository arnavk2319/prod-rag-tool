import { useSyncExternalStore } from 'react';

// The bearer token lives in module memory only: never localStorage or sessionStorage.
let token: string | null = null;
let loginRequired = false;
const listeners = new Set<() => void>();

function emit() {
  listeners.forEach((l) => l());
}

export function getToken(): string | null {
  return token;
}

export function setToken(next: string | null): void {
  token = next;
  loginRequired = false;
  emit();
}

/** Called by the API client on a 401: drop the token and show the login state. */
export function markUnauthorized(): void {
  token = null;
  loginRequired = true;
  emit();
}

export function clearLoginRequired(): void {
  loginRequired = false;
  emit();
}

function subscribe(l: () => void) {
  listeners.add(l);
  return () => listeners.delete(l);
}

export function useLoginRequired(): boolean {
  return useSyncExternalStore(subscribe, () => loginRequired);
}
