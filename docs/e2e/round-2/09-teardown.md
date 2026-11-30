# Layer 9: teardown

| Step | Command | Exit | Time | Result |
| --- | --- | --- | --- | --- |
| Stop | `make down` | 0 | 21 s | containers and network removed; volumes `e2er2_pgdata` and `e2er2_mlflow-artifacts` kept (by design) |
| Remove data | `make clean` | 0 | 5 s | both volumes removed |
| Throwaway databases | `docker rm -f` on the two pgvector containers I started (one for red-team and the test suite, one for the perf harness) | 0 | | removed |
| Temporary UI server | stopped by its own PID | | | removed |
| Check | `docker ps -a --filter name=e2er2`, `docker volume ls --filter name=e2er2`, `docker network ls --filter name=e2er2` | | | no containers, volumes or networks |

Not removed: the image `rag-platform:dev` (1.53 GB), because its tag is shared by every checkout. The build retagged
it. No container of any other project was touched; no prune, no pkill.

## Round 1 vs round 2

| Item | Round 1 | Round 2 |
| --- | --- | --- |
| `make down`, `make clean` | 27 s, 3 s | 21 s, 5 s |
| Leftovers | none | none |
