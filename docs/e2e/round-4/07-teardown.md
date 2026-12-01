# 7. Teardown and housekeeping

```
docker compose -p r4stack --profile llm --profile obs down -v --remove-orphans   (4.4 s)
docker ps -a | grep -c r4stack           -> 0
docker volume ls | grep r4stack          -> (none)
docker network ls | grep r4stack         -> (none)
ps aux | grep -E "yes$|uiproxy"          -> (none)
git status --short                       -> ?? docs/e2e/round-4/   (only the evidence files)
```

Only containers, volumes and the network of compose project `r4stack` were created or removed. A different agent's
database containers were running during the whole round and were not touched. The image `rag-platform:dev` was
rebuilt from this worktree (compose tags it with a shared name), so its tag now points at the round 4 build; running
containers of other projects keep the image they started with. `web/node_modules`, `web/dist` and `.secrets/` are
gitignored and stayed in the worktree. The `yes` load jobs and the UI static server were stopped by PID (no `pkill`).
`git diff --stat origin/dev -- src` is empty.
