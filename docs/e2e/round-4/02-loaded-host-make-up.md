# 2. `make up` on a loaded host (T-054 item 2, issue #106)

Result: PASS in both runs (`make up` exited 0). The round 3 failure (R3-1) did not reproduce.

Load: `yes > /dev/null &` jobs, PIDs recorded in an array and killed by PID afterwards (no `pkill`). Host: Apple M2 Pro,
10 cpus. Other agents were also using the machine, so absolute numbers include their load. Both runs started from no
containers and no volumes of project `r4stack` (`docker compose down -v`), so Postgres, MLflow and Redis were cold.
`make up` is `docker compose up -d --build --wait --wait-timeout 900` (the `UP_WAIT_TIMEOUT` default).

| Run | Load | Image | Time | Result |
| --- | --- | --- | --- | --- |
| A | 10 `yes` jobs (about 1x cores); load average 6.5 at start, 16 at the end | cached layers | `make up` 44 s | exit 0, six services healthy |
| B | 20 `yes` jobs (about 2x cores); load average 18.6 after 20 s, 30 during the build, 35 at the end | `docker compose build --no-cache api` first: 218 s, then `make up` | `make up` 97 s (315 s since the load started) | exit 0, six services healthy |

```
run B
load pids: 78518 ... 78537   (20 jobs)
19:49  load averages: 18.63 11.07 7.99
no-cache build rc=0 218s      load averages: 30.18 21.84 13.42
make up (after build) rc=0 elapsed=97s total_since_load=315s     load averages: 34.95 25.73 15.86
api Up 41 seconds (healthy)   dbadmin (healthy)   mlflow (healthy)   postgres (healthy)   redis (healthy)   worker (healthy)
```

Run A first tried to stop the load with `kill $PIDS` under zsh, which does not word-split; the `yes` jobs kept
running until killed by explicit PID (the script bug is the tester's, not the project's). They were all confirmed gone
(`ps -p` printed only the header).

Why this differs from round 3 (1007 s and 1923 s, non-zero): round 3 ran on a laptop whose load average was
already 9 to 18 and where `make up` included a cold image build and MLflow's first migration. Here the longest phase
was the image build (218 s under load 30), and MLflow became healthy well inside its 120 s `start_period`. Compose
`--wait-timeout 900` and the hint printed on failure (see the `Makefile`) are still the only guards. The residual
risk is a host slower than this one; it is not reproduced here, so no bug is filed beyond noting that #106 is
verified closed on this hardware.
