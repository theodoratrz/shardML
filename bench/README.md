# Citus test cluster

> **Apple Silicon: timings are emulated.** `citusdata/citus` is published for
> amd64 only, so on an arm64 Mac every node runs under Rosetta (or QEMU)
> emulation. Measurements taken here are valid for **yes/no blocking
> behaviour** only (does a write stall during an operation or not), **not for
> absolute latency or throughput**. Cost-model validation needs the native
> arm64 image, and final evaluation needs an x86 cloud VM; neither exists yet.

A local Citus cluster for the Phase 0 spike and, later, the integration tests: one
coordinator and three workers, `citusdata/citus:14.2.0-pg17` (Citus 14.2.0 on
PostgreSQL 17).

```sh
bench/up.sh      # start, wait until healthy, register workers, print versions
bench/down.sh    # stop and delete all data
```

Both scripts work from any directory. `up.sh` can be run again on a running
cluster: workers that are already registered are skipped.

The coordinator is reachable from the host on `127.0.0.1:5433`, and the workers
on `127.0.0.1:5434`, `5435` and `5436` (so a client can enter the cluster through
each worker, Phase 4's connection mode (b); Citus metadata is synced to every
worker):

```sh
psql -h 127.0.0.1 -p 5433 -U postgres
```

Set `CITUS_PORT` (and `CITUS_WORKER1_PORT` .. `CITUS_WORKER3_PORT`) to use other
ports (`CITUS_PORT=6000 bench/up.sh`). There is no password (`trust`
authentication), so every port is bound to localhost only. Inside the Compose
network the nodes stay `coordinator`, `worker1` .. `worker3`, port 5432.

There are no volumes: every `up.sh` starts from an empty cluster, and `down.sh`
deletes everything.

Every node runs with `wal_level=logical`. Citus needs it for online shard moves
and splits; with the Postgres default (`replica`), `shard_transfer_mode => 'auto'`
falls back to blocking writes without any error.

Every node also preloads `pg_stat_statements` (`track = all`, `track_utility =
off`): the Phase 4 per-node load diagnostic counts executions per shard query
from it (`docs/phase4-validation-plan.md`, amendment 2).

And it tracks hot keys: `citus.stat_tenants_track = all`, with the longest
period (`citus.stat_tenants_period = 86400`) so that one period outlasts a run;
the driver zeroes the counters before a measured window and records the top 100
after it. Citus then prefixes every shard query with the tenant it tracks
(`/*{"cId":..,"tId":..}*/`).

## Requirements

- Docker with Compose v2 (`docker compose`, not `docker-compose`).
- **Memory:** give Docker Desktop at least **4 GB** (Settings → Resources →
  Memory). Each node uses about 120 MiB idle (measured on Citus 14.2.0 after
  loading 100k rows), so the cluster itself needs about 0.5 GB. The headroom is
  for the four Postgres instances' `shared_buffers` (128 MB each by default),
  per-connection memory under a write loop, and shard copies during moves and
  splits. Use 6–8 GB for spike runs with tables much larger than a few million
  rows.
- **Apple Silicon:** enable *Use Rosetta for x86_64/amd64 emulation on Apple
  Silicon* (Settings → General). Without it Docker falls back to QEMU, which is
  much slower.

## Integration test

```sh
mvn install                              # builds the CLI jar
bench/integration/test-examples.sh       # every examples/*.shardml
bench/integration/test-examples.sh path/to/model.shardml
```

Starts the cluster if needed, then for each model generates the Citus SQL and
applies `<db>-schema.sql` and `<db>-distribution.sql` in a fresh schema named
after the database. It then runs `<model>.probe.sql` if one sits next to the
model. Every statement runs on its own and is reported, and any error fails
the run. Probe files hold the joins the application relies on: Citus refuses a
join between distributed tables that is not on their distribution columns, so
a probe catches colocation that is declared but does not hold.

Placement scripts are not applied there: `<db>-placement.sql` is one psql
script whose preflight must stop it as a whole, so it is tested on its own:

```sh
bench/integration/test-placement.sh      # PLACEMENT_TIMEOUT=<s> per psql run, default 900
```

It deploys the banking example and applies placement scripts generated from
the example and from the fixtures in `integration/placement/`: nodes the
preflight must refuse (the coordinator, an unregistered host) with no shard
moved; the example's script, after which the live map of every table must
equal `shardml placement`; the same script again, which must leave every
`(shardid, groupid, placementid)` unchanged; a fixture that pins the group to
two nodes, to which the live map must converge; and a copy of the example's
script in which one move fails, after which the earlier moves must stay done
and the real script must finish the rest. Each psql run is bounded by a
timeout, since a stalled move would otherwise hang without output.
If it times out locally, the orphaned psql session may still be running inside
the container; the safe reset is `bench/down.sh` then `bench/up.sh`.

## Phase 4 cluster (the VM)

The validation and calibration runs use the same Compose file on one x86 VM,
with each node pinned to its own physical core and netem between the nodes
(`docs/phase4-validation-plan.md`, section 5 and amendments 5 and 6). The VM is
a `t2d-standard-8` on Google Cloud's free trial: 8 physical cores (SMT off) and
32 GB. The trial is never charged unless you activate a full account yourself.
Needs the gcloud CLI (`brew install --cask google-cloud-sdk`, then `gcloud init`
with the trial's project). From the laptop:

```sh
bench/phase4/provision.sh create       # network, ssh from this machine's IP only, the VM
bench/phase4/provision.sh sync         # the committed HEAD as a git bundle; mvn install on the VM
bench/phase4/provision.sh up 0.5       # cluster.py up --rtt 0.5 on the VM
bench/phase4/provision.sh ssh          # a shell in ~/shardML
bench/phase4/provision.sh fetch        # the VM's bench-runs/ into bench-runs/vm/
bench/phase4/provision.sh stop         # between sessions; start re-opens ssh
bench/phase4/provision.sh destroy      # delete everything, after a confirmation
```

On the VM:

```sh
bench/phase4/cluster.py up --rtt 0.5   # a fresh pinned cluster, netem, verification
bench/phase4/cluster.py rtt 2          # another RTT, data kept; verified again
bench/phase4/cluster.py verify         # run.sh does this at the start of every session
CLUSTER=phase4 ENTRY=workers CLIENTS=6 bench/calibration/run.sh
bench/phase4/cluster.py down
```

`cluster.py plan` prints the allocation without changing anything. With 8
physical cores the host keeps one, each node gets one and the driver the other
three. A node's memory is limited (5 GB on 32 GB) with no swap, and
`shared_buffers` is a quarter of it.

Every node runs with `max_connections = 300`, set on the command line in
`docker-compose.yml` and checked by `verify`: room for 129 clients plus Citus's
own connections between nodes. Local execution is left at Citus's default (on),
also checked by `verify`. With it on, Citus 14.2 leaks backend memory when a
client uses server-side prepared statements, until the kernel kills the backend,
so the driver sends unnamed statements (`run.sh`'s `PREPARE_THRESHOLD=0`, pgjdbc's
`prepareThreshold`). If `up` or `rtt` fails only on the ping checks, as can
happen right after a VM start, the script tunes netem once more before giving up.

The harness verifies the cluster again before every run, with the same ±10%
band. At 0.1 ms that band is only 0.01 ms wide, and the first 0.1 ms session
(`rtt0.1-20261219T225307Z`, kept and labelled SUPERSEDED, void) lost most of its
runs because a node pair pinged 0.078–0.093 ms before a run. Since then the
pre-run check (`cluster.py verify --retune`) also retunes netem once when only
the pings fail, then verifies again. If the cluster still fails, run.sh exits
with 3 and the session stops at once (`DONE` says ABORTED). Each run's
`manifest.json` has `rttChecks`: the pings before the run, the retune if there
was one (medians before and after it), and the pings after the run, which are
recorded only. `progress.log` and `DONE` give the number of retunes. At the
native level (`--rtt 0`, no netem), `rttChecks.nativeSanity` flags a run whose
median RTT over the pairs, before or after it, is outside 0.010–0.060 ms, and
`DONE` counts the flagged runs. This is a flag only: no run is refused or voided
on it.

Each run's `manifest.json` also has `backendPeak`: the most client backends
(connections holding a `max_connections` slot) seen on each node during the
measured run, counted every 0.5 s from the host's `/proc` by
`backend_peak.py`. It needs no connection slot, so it still counts a node whose
slots are all taken (scan-32 at 129 clients, 2 ms). It is recorded only.

At the end of a session (or an abort), `session.py` saves every cluster
container's log since the session started into `docker-logs/` in the session
directory. The Postgres logs, with any "too many clients" refusals, live only
in the containers' Docker logs, which go when the containers are recreated; the
0.5 ms session's were lost that way. Recorded only.

A systemd reload changes a running cluster's swap setting. Docker uses the
systemd cgroup driver on the VM. On 2026-12-20 the 0.1 ms rerun
(`rtt0.1-20261220T162928Z`, kept and labelled SUPERSEDED, void) stopped when a
snap refresh check ran `systemctl daemon-reload` at 19:37:43 UTC. That reset
every container's `memory.swap.max` from 0 to max, without a restart, and the
"no swap" check before the next run refused it. `provision.sh quiet` holds snap
refreshes with no end date (`snap refresh --unhold` lifts the hold) and keeps
the apt-daily, apt-daily-upgrade and unattended-upgrades timers off; `create`
does the same. The "no swap" check before each run and the session's stop on a
refused run are unchanged. Two things are recorded, and nothing is judged on
them: each run's `manifest.json` has `swapAfterRun`, each node's setting after
the run. At its end a session writes the journal's "Reloading requested" lines
from its window to `systemd-reloads.log`, and `DONE` counts those and the runs
whose swap was not 0 afterwards. To set swap back to 0, recreate the
containers with `cluster.py down`, then `up`. `up` alone leaves running
containers as they are, and its check then fails on "no swap". Checked on
2026-12-22: on every boot on record, only cloud-init (at creation) and that one
snap refresh asked systemd to reload. The remaining timers have not, and nor
have the GCE guest agent (it reloads only at boot, and only units) or the OS
Config agent (its API is not enabled in the project).

Before a session at a new RTT, a short validation (about 25 minutes) checks that
the pre-run check holds:

```sh
nohup python3 bench/phase4/rtt_validation.py --rtt 0.1 > bench-runs/rtt-validation.out 2>&1 &
```

It alternates 18 standalone pre-run checks with 6 short runs at 9 clients, each
making its own check. It passes when every pre-run check passes, each after at
most one retune. The first check still failing after its retune stops it (FAIL).
`bench-runs/rtt-validation-<time>/DONE` has the result and `summary.json` the
pings, retunes and after-run RTTs.

Before the first session under these settings, the leak gate checks that unnamed
statements don't leak on the VM (about 35 minutes):

```sh
nohup python3 bench/phase4/leak_gate.py > bench-runs/leak-gate.out 2>&1 &
```

It runs twopc-1x2 (9 clients) and twopc-1x3 (18 clients) for 10 minutes each
with unnamed statements, sampling every driver backend's memory every 10 s, then
the same two for 3 minutes with prepared statements as controls, which must show
the leak. `bench-runs/leak-gate-<time>/DONE` says PASS, FAIL or INCONCLUSIVE;
`gate.json` has the numbers.

The gate ran once, on 2026-12-18 (`leak-gate-20261218T154758Z`, commit d17e3a1),
and passed. Its `gate.json` stays as written:

| Case | Clients | Largest backend | Growth from 120 s, recorded | Growth, corrected | OOM kills | Conn. errors / failed |
|---|---|---|---|---|---|---|
| gate twopc-1x2, unnamed, 600 s | 9 | 7,092 KB | −7,048 KB | +44 KB | 0 | 0 / 0 |
| gate twopc-1x3, unnamed, 600 s | 18 | 7,084 KB | +24 KB | +24 KB | 0 | 0 / 0 |
| control twopc-1x2, prepared, 180 s | 9 | 1,635,480 KB | | | 1 | 761 / 763 |
| control twopc-1x3, prepared, 180 s | 18 | 809,152 KB | | | 1 | 1,240 / 1,248 |

The recorded −7,048 KB for twopc-1x2 comes from the script, not the cluster: the
driver had closed its connections at 684.4 s, before the manifest's finishedAt
(685.4 s), so the window ended on a sample with no backends and growth was
computed as 0 − 7,048 KB. Applying the same definition (largest backend, from
120 s after the start to the end) to the samples that hold backends gives
7,048 KB at 202.1 s to 7,092 KB at 673.7 s, +44 KB. An earlier figure of +60 KB
followed one backend from 148.5 s and is replaced by +44 KB. Either figure passes
the 8 MB limit, and the largest backend stayed under 64 MB throughout. Since
then the script reports a gate run as inconclusive, which counts as a failure,
when its window holds no backend samples or its last backend sample lies outside
the window.

A calibration session runs one RTT level unattended (about 9 hours):

```sh
nohup python3 bench/calibration/session.py --rtt 0.5 > bench-runs/session.out 2>&1 &
```

For each of the 14 workloads it probes 9, 18, 33, 66 and 129 clients (30 s +
60 s each), takes the smallest client count within 3% of the best throughput,
then runs 3 repetitions of 120 s + 300 s at that count, and one diagnostic run
(30 s + 60 s) at that count with local execution off, where each node's own
counts are visible and checked (not for ref-read: with local execution off,
Citus reads reference tables on the coordinator). Results go to
`bench-runs/calibration/rtt<RTT>-<time>/`: `progress.log`, `plan.json` (the
probe throughputs and chosen counts), `probes/`, `measured/`, `diagnostic/`,
and `DONE` at the end. `--only REGEX` runs a subset of the workloads.

`--rates bench/calibration/rates.json` replaces the ladder with the refit's
fixed-rate runs. These are open loop, 120 s + 300 s, 3 repetitions: first
near-idle windows (point-read, 3 clients, 3 tx/s), then each workload of the
level at the two rates and the client count listed in `rates.json`. Results go
under `idle/` and `fixed-rate/`, and `plan.json` records each step's runs.

After each step every run is checked: the fit procedure's checks, plus the
achieved rate against the arrivals offered in the window (at least 95%). A step
with a run under 95% is rejected: it is recorded in `plan.json` and `DONE`, is
not rerun, and the session goes on. Any other failed check stops the session,
and `DONE` says `STOPPED`.

To continue a stopped session in its own directory, add `--resume
bench-runs/calibration/rtt<RTT>-<time> --from-step N`. N must be the step after
the last one recorded, and every recorded step must have passed all checks other
than the rate check. The earlier `DONE` is kept as `DONE.before-resume-<time>`.
The resumed part's container logs go to `docker-logs-resume-<time>/`.
`python3 bench/calibration/test_session_rates.py` tests this without a cluster.
`python3 bench/calibration/slot_check.py SESSION_DIR` checks the connection-slot
cap on every run of a session, `idle/` and `fixed-rate/` included.

Every `up`, `rtt` and `verify` writes an environment record,
`bench-runs/env/<time>-rtt<RTT>.json` (cpusets, memory limits, netem and the
tuning that reached the RTT, ping medians per pair, a coordinator → worker
`SELECT 1`, metadata sync, kernel, Docker, `lscpu`, the machine type from the
cloud's metadata server). Any failed check exits 1. `run.sh` keeps that record
with the session as `environment.json` and runs the driver under `taskset` on
the driver's cores.

`cluster.py up --local --mem-per-node 1` works on a laptop, to try the script:
emulation and swap become warnings. Docker Desktop's ping varies by about ±8%
between identical runs, so at a non-zero RTT the 10% ping check may fail there.
Nothing measured on a laptop is a result.

`python3 bench/phase4/test_cluster.py` tests the allocation, the netem script and
the parsing without Docker.

The calibration fit (P4.0c) runs on the Mac, on the fetched sessions:

```sh
python3 bench/calibration/fit.py bench-runs/vm/calibration bench-runs/fit-<time>
```

It reads exactly the cells listed in `docs/p4.0c-fit-procedure.md`, and stops
without fitting (exit 1) if any check there fails. It writes `fit.json` and
`fit.txt`. It needs plain Python 3 and no packages, and runs in a few seconds.
`python3 bench/calibration/test_fit.py` tests it on synthetic data.

The refit (plan amendment 16) also runs on the Mac. It takes the three
fixed-rate sessions, one per RTT level, and the first fit's sessions from the
same directory:

```sh
python3 bench/calibration/refit.py bench-runs/vm/calibration bench-runs/refit-<time> \
  --level 0.5=rtt0.5-<time> --level 2=rtt2-<time> --level native=rtt0-<time>
```

If any check of a run, a session or the first fit's cells fails, it stops
without fitting (exit 1). Rejected steps are listed and left out of the fit. A
workload with both rates rejected is reported as a gap, and a cost that no
remaining row uses is reported as missing. It writes `refit.json` and `refit.txt`, which hold the
per-level costs, background per node, the 39 adequacy values, the closed-loop
comparison and the first fit's values. It takes a few seconds.
`python3 bench/calibration/test_refit.py` tests it on synthetic data.

The predicted ranking table (plan section 4.2, amendment 18) is computed from
the frozen refit and the model, on the Mac, after `mvn install` has built the
CLI and driver jars:

```sh
JAVA_HOME=$(/usr/libexec/java_home -v 21) \
  python3 bench/calibration/ranking.py docs/p4.0c/refit-<time>/refit.json docs/p4.0c/ranking-<time>
```

For every planned point it runs the model (`shardml cost` and `driver touches`
on `examples/cost`) and writes `ranking.json` and `ranking.txt`. These hold P0's
and P1's winners, P1's X per layout, s* per offset and RTT, and the failed
adequacy workloads each point resembles. It takes about a minute and a half.

### Validation: the minimum subset, closed loop

The minimum subset (plan section 6) compares banking C and A at rank offset 0,
s = 1.0, 1.2, 1.25, 1.3 and 1.4, at 0.5 ms. One session on the VM does all
five points:

```sh
python3 bench/validation/session.py --rtt 0.5
```

At each point it does the following:

1. Checks the sampler (`driver verify-distributions`).
2. Deploys both layouts in one database, as schemas `val_c` and `val_a`, and
   loads them with the loader. The loader's row check stops the session on any
   mismatch.
3. Probes each layout at 9, 18, 33, 66 and 129 clients, 30 s + 60 s per probe,
   and picks the plateau from them. Banking has no client cap: both layouts
   run the whole ladder, which stops only at the first step where a worker
   passes 240 client backends.
4. Runs C, A, A, C, C, A at the plateaus, 120 s + 300 s each.
5. Runs one diagnostic run per layout with local execution off, to check the
   per-node counts.

The first failed check stops the session. `bench/validation/run.sh` is its
harness. Records go to `bench-runs/validation/min-rtt0.5-<time>/`.

The analysis runs on the Mac:

```sh
python3 bench/validation/analyze.py bench-runs/validation/min-rtt0.5-<time> bench-runs/validation/analysis-<time>
```

It reads the predicted ranking table committed with P4.0c, and writes
`analysis.json`, `analysis.txt` and `figure.svg`. These hold the per-point
intervals, the decided points, P0's and P1's scores, and s*_m. Beside each
point it lists each layout's plateau, its predicted bottleneck's CPU, the top
hot keys, and two flags: a plateau at the top step (throughput still rising)
and a predicted bottleneck that is not saturated.

The count check's tolerance takes k, the most one transaction can add, from
the touch profile's `templates` list (`driver touches --json`), which gives
each template's own counts.

A counts-only dry run on the local emulated cluster takes a few minutes. Its
timings are not a result:

```sh
python3 bench/validation/session.py --rtt 0.5 --local --points 1.25 --scale 100 --steps 3,6 \
  --warmup 5 --duration 20 --probe-warmup 3 --probe-duration 10
```

### Dry run in a codespace

Before the VM, the cluster script can be tried on native x86 for free in a
GitHub codespace, with GitHub's default image (Docker, Java, Maven and
Python are already there). Nothing measured there is a result: it
checks the script, not the model. Codespaces count each hardware thread as a
core, and personal accounts are offered few, so the script runs with
`--split-threads` (each thread counts as a core) and, on 4 cores, with no core
kept for the host or the driver:

| Codespace | Options for `plan` and `up` | Allocation |
|---|---|---|
| 8-core | `--split-threads` | host 1, each node 1, driver 3 (the VM's) |
| 4-core | `--split-threads --host-cores 0 --driver-cores 0` | each node 1; host and driver unpinned |

Create it at https://codespaces.new/theodoratrz/shardML/tree/phase-4-validation
(the largest machine type offered); once its terminal opens, build (`java
-version` must say 21; if not, `sdk install java` a 21 from `sdk list java` and
make it the default), then run, with `OPTS` set from the table:

```sh
java -version && mvn -B -q install -DskipTests
OPTS="--split-threads --host-cores 0 --driver-cores 0"   # 4-core; "--split-threads" on 8-core
python3 bench/phase4/test_cluster.py
python3 bench/phase4/cluster.py plan $OPTS
python3 bench/phase4/cluster.py up --rtt 0.5 $OPTS        # every check ok, no --local needed
python3 bench/phase4/cluster.py rtt 0.1                   # the hardest target for netem
python3 bench/phase4/cluster.py rtt 2
for i in 1 2 3; do python3 bench/phase4/cluster.py verify | grep -E 'ping|FAIL|verified'; done
CLUSTER=phase4 ENTRY=workers KEYS=30000 WARMUP=5 DURATION=20 CLIENTS=6 ONLY='point/' bench/calibration/run.sh
python3 bench/phase4/cluster.py down
```

Bring back `bench-runs/env/*.json` and the `run.sh` output (download them from
the codespace's explorer), then stop the codespace (it stops by itself when
idle) and delete it. What to look for: `up` passes without `--local` (one
warning, for `--split-threads`); the pings stay within 10% at each RTT, run
after run; if netem fails, the error says which `tc` command, which tells
whether the codespace's kernel has netem at all.
