# ADR-0007 Web console dependencies
Status: proposed

## Context
T-042 builds `web/`, the Console UI (Vite, React, TypeScript, Tailwind; light theme only, option B "Console"). UI types are generated from `tests/contract/openapi.snapshot.json` (ADR-0004), MSW mocks reuse `tests/contract/fixtures`, and the api image ships `web/dist`. A reference project informed the approach only; no versions were copied. Every package below is new to the repo, so the pins need one reviewable record.

## Decision
All versions are exact (no `^` or `~`), verified on 2026-11-28 with `npm view <pkg> version`.

**Runtime**
| Package | Version | Why |
| --- | --- | --- |
| react | 19.3.1 | UI library, current stable |
| react-dom | 19.3.1 | DOM renderer, must match react |
| react-router | 8.5.3 | Client routing for the console shell |
| @tanstack/react-query | 5.108.4 | Server-state cache, retries, loading and error states |
| openapi-fetch | 0.17.0 | Tiny typed fetch client driven by the generated schema |

**Build and dev**
| Package | Version | Why |
| --- | --- | --- |
| vite | 8.4.0 | Dev server and bundler producing `web/dist` |
| @vitejs/plugin-react | 6.3.0 | React transform for Vite |
| typescript | 5.9.3 | Type checking; amended from 7.0.2, see Amendment |
| tailwindcss | 4.3.5 | Utility CSS for the Console theme |
| @tailwindcss/vite | 4.3.5 | Tailwind via Vite, no PostCSS config; same version as tailwindcss |
| openapi-typescript | 7.13.0 | Generates UI types from the ADR-0004 snapshot |
| msw | 3.0.8 | API mocks reusing contract fixtures |
| vitest | 5.1.2 | Test runner, shares the Vite config |
| jsdom | 31.0.1 | DOM environment for tests |
| @testing-library/react | 16.3.3 | Component tests |
| @testing-library/dom | 10.4.2 | Peer of the React testing library |
| @testing-library/jest-dom | 8.0.0 | DOM assertions |
| @testing-library/user-event | 14.6.13 | Realistic user interaction in tests |
| eslint | 10.16.0 | Linting |
| @eslint/js | 10.0.1 | ESLint recommended rules |
| typescript-eslint | 8.74.0 | TypeScript lint rules and parser |
| eslint-plugin-react-hooks | 7.1.1 | Hook rules |
| globals | 17.14.0 | Environment globals for the ESLint config |
| @types/react | 19.3.3 | React typings |
| @types/react-dom | 19.3.0 | React DOM typings |
| @types/node | 26.6.11 | Node typings for config files and tests |

**Testing scope.** Playwright is NOT added in T-042: it downloads browser binaries, which is heavy for CI and local installs. Prototype and shell viewport checks use vitest with jsdom, `matchMedia` stubs and static CSS checks, as the ticket allows. A Playwright smoke test needs an addendum to this ADR in T-029.

**Fonts.** DM Sans and JetBrains Mono load through a Google Fonts `<link>` in the prototype only. This is a third-party request at page load and is documented here; the app can self-host the fonts later.

**Peer-conflict clause.** If an install-time peer conflict forces a different pin (for example typescript-eslint against TypeScript 7), the implementer amends this table in the same PR and says so in the PR description.

**Amendment (T-042 install).** `typescript` is pinned to 5.9.3 instead of 7.0.2. At install, `npm install` failed with ERESOLVE on TypeScript 7.0.2: `openapi-typescript@7.13.0` declares peer `typescript@^5.x`, and `typescript-eslint@8.74.0` declares peer `typescript@>=4.8.4 <6.1.0`. 5.9.3 (latest 5.x) is the only line that satisfies both without `--legacy-peer-deps`. Move to TypeScript 6 or 7 in a dependency PR once both packages widen their peer ranges.

**Policy.**
1. `npm audit --omit=dev` must report no high or critical findings.
2. `package-lock.json` is committed; CI uses `npm ci`.
3. Dependency updates land in their own PR, never mixed with feature work.

## Alternatives
- **Caret ranges with a lockfile.** Rejected: the lockfile alone does not make intended versions visible in review, and `npm install` can drift.
- **Playwright now.** Rejected: browser download cost and CI weight for a foundation ticket; deferred to T-029.
- **Hand-written API types or a heavier client (axios, orval codegen).** Rejected: openapi-typescript with openapi-fetch keeps types tied to the ADR-0004 snapshot with two small packages.
- **Redux or a global store for server data.** Rejected: React Query covers caching and retries with less code.
- **Jest.** Rejected: Vitest reuses the Vite config and needs no extra transform setup.

## Consequences
- Types regenerate from the contract snapshot, so API drift fails type checking.
- Mocks share the contract fixtures, so UI and API tests stay aligned.
- No browser binary download in T-042; real-browser coverage waits for T-029.
- Exact pins mean manual update PRs, an accepted cost for reproducibility.
- The prototype makes a Google Fonts request; self-hosting is a follow-up.
- Several majors (TypeScript 7, ESLint 10, Vite 8, MSW 3, Vitest 5) are new, so peer conflicts are possible and the amend clause covers them.
