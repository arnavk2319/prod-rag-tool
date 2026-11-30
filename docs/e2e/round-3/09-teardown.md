# Layer 9: teardown

| Step | Command | Exit | Time | Result |
| --- | --- | --- | --- | --- |
| Throwaway databases | `docker rm -f e2er3-tmp-rt e2er3-tmp-perf` (my own two pgvector containers) | 0 | | removed |
| Stop | `make down` | 0 | 61 s | containers and network removed; volumes `e2er3_pgdata` and `e2er3_mlflow-artifacts` kept (by design) |
| Remove data | `make clean` | 0 | 16 s | both volumes removed |
| Temporary UI server | stopped by its own PID | | | removed |
| Check | `docker ps -a --filter name=e2er3`, `docker volume ls --filter name=e2er3`, `docker network ls --filter name=e2er3`, `docker ps -a --filter name=e2er3-tmp` | | | no containers, volumes or networks; host port 8000 free |

Not removed: the image `rag-platform:dev` (1.53 GB), because its tag is shared by every checkout. No container of any
other project was touched; no prune, no pkill. The temporary clone was left in place for
inspection and holds a gitignored `.venv`.

## Round 2 vs round 3

| Item | Round 2 | Round 3 |
| --- | --- | --- |
| `make down`, `make clean` | 21 s, 5 s | 61 s, 16 s (host load) |
| Leftovers | none | none |
