# Layer 9: teardown

| Step | Command | Exit | Time | Result |
| --- | --- | --- | --- | --- |
| Stop | `make down` | 0 | 27 s | containers and network removed; named volumes `e2er1_pgdata` and `e2er1_mlflow-artifacts` remain (by design: `make down` keeps data) |
| Remove data | `make clean` | 0 | 3 s | both volumes removed |
| Throwaway test databases | `docker rm -f` on the two pgvector containers started for the test and perf runs (own names only) | 0 | | removed |
| Check | `docker ps -a --filter name=e2er1`, `docker volume ls --filter name=e2er1` | | | no containers, no volumes |

Not removed: the built image `rag-platform:dev` (1.53 GB). Its tag is shared by every checkout of this
project (bug 11), so it was left alone. No other project's containers were touched; no prune, no pkill.
