# Runbook

## Boot refuses in prod: `database_url` or `redis_url` must include a password

The prod boot guard (API, ingest worker, privileged worker, seed CLI) rejects a URL with no password.
Redis holds rate-limit keys, the answer cache and signed admin replies, so it must be authenticated.
The password can be in the userinfo or a `password` query parameter; `passfile` is not supported.

Fix: enable `requirepass` or an ACL user on Redis (use TLS and a `rediss://` URL where the network
is not private), then set `REDIS_URL=rediss://:<password>@host:6380/0`. Same for `DATABASE_URL`.
Never paste the URL into tickets or logs; the error message deliberately omits it.
See also `docs/running.md`.
