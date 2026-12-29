# ShardML Phase 4: validating the cost model against Citus (pre-registered plan)

This document pre-registers how Phase 4 tests the static cost model of ShardML v3.0.0 (`shardml cost`,
package `io.shardml.cost`) against measured behaviour on a Citus cluster: the experiments, the predictors, the
hypotheses and their success and failure criteria. It is committed before any calibration or validation run and
is not edited afterwards, except as section 4.3 allows. Background: the README's "Cost model" section and
`examples/cost/README.md` (the examples and the model's predictions for them). The driver and loader reuse the
cost model's own classes (`CitusHash`, `RankMapping`, `KeyBuckets`, `LargestRemainder`, `RowCounts`, `Marginals`,
`Workloads`, `Layout`, `Placement`, and the SQL of `shardml route`).

**The claim under test.** The model ranks layouts the way end-to-end throughput and tail latency do, and it
locates crossovers (the parameter value where the better layout changes). Per-metric agreement (2PC rate vs
`pg_dist_transaction`, load vs `pg_stat_user_tables`, ...) is reported as a diagnostic only: validating the model
on its own counters would be circular (it would show that Citus routes as predicted, which the routing check already does,
not that the predictions order layouts correctly).

---

## 0. What Phase 3 already shows, and what it means for the claims

From `examples/cost/README.md` (the model's own predictions for the examples):
- **Banking: the crossover depends on where the hot keys land.** The `s` at which layout C's bottleneck passes
  layout A's ranges **0.946 to 1.380 over rank offsets {0, 1, 2, 3, 5, 8, 13, 21}** (median 1.120), and at offset 13
  there is none up to `s` = 1.4. The rank offset decides which customers are hottest and so which nodes they
  hash to. So every claim about a crossover is **per hot-key placement** (per rank offset), never "the" crossover
  of the workload; Phase 4 measures it per offset and compares per offset.
- **TPC-C: the raw metrics disagree with each other.** 2PC favours W (by warehouse) at every remote ratio (W at or
  below S up to remote = 1.0: 0.493893 vs 0.493969), while the bottleneck load favours S (stock by item) at every
  ratio (7.438 vs 8.185), as do data and load skew. **The uncalibrated metrics therefore do not define a ranking**:
  which layout "wins" depends on how 2PC cost trades against per-node load on this cluster at this RTT. That is
  what the calibration step (section 1a) is for, and why two predictors are pre-registered (section 4).

---

## 1. Experiment matrix

### 1.1 Points

| Example | Layouts | Swept | Values | Fixed |
|---|---|---|---|---|
| Banking (primary) | C (by customer), A (by account) | `s` | 0.9, 1.0, 1.1, 1.2, 1.25, 1.3, 1.35, 1.4, 1.5 | default weights 2 / 48 / 50 |
| Banking offsets | C, A | rank offset | 0, 1, 8, 13, 21 | `s` at the points above around each offset's s* |
| TPC-C (curve) | W (by warehouse), S (stock by item) | `remote` | 0, 0.01, 0.1, 0.3, 0.6, 1.0 | `pay_remote` 0.15 |
| Network | all of the above | netem RTT | 0.1, 0.5, 2 ms | |

- Why these `s`: the model's s* at offset 0 is 1.277 (`examples/cost/README.md`, interpolated), and over offsets {0, 1, 2, 3, 5, 8,
  13, 21} it spreads 0.946 .. 1.380 (none at 13 up to 1.4). The grid brackets that spread with 0.05 steps where it
  matters and stops at 1.5, where the model's data skew is large and 1M accounts still leave
  only 16.5% of customers childless (stated, not hidden).
- Offsets: 0 (s* 1.277), 1 (0.980), 8 (0.946, the lowest), 13 (no crossover predicted), 21 (1.380, the highest):
  they test whether the measured crossover MOVES with the offset as predicted, including a predicted absence.
- TPC-C: the model predicts no 2PC crossover (W at or below S up to remote 1.0) and S better on skew and
  bottleneck everywhere; S needs `citus.enable_repartition_joins` for stock_level (on for S, recorded). A test of a
  predicted non-crossover and of a fixed ordering.
- netem: the 2PC cost is dominated by round trips, so the ranking of a 2PC-heavy layout can change with RTT. All
  three for the minimum subset's s values; 0.5 ms only for the rest unless time allows.

### 1.2 Load generation: closed loop to find saturation, open loop for latency

- **Saturated throughput** (H1): closed loop, N clients each issuing transactions back to back, N stepped
  (8, 16, 32, 64, 128) in 60 s probes; the plateau N is the smallest N whose throughput is within 3% of the
  maximum; the measurement run uses that N. Closed loop is the standard way to find capacity and does not
  depend on guessing an arrival rate.
- **Tail latency at a fixed offered load** (H2): open loop (Poisson arrivals at a fixed rate, the driver
  timing from the scheduled start, so coordinated omission is avoided), at 70% of the LOWER of the two layouts'
  saturated throughput at that point, so both layouts face the same offered load and neither is saturated.
  p50 / p95 / p99 from HdrHistogram.
- Closed-loop latency is recorded too but not used for ranking (it is a function of throughput at saturation).

### 1.3 Repetitions and windows

- Per point and layout: 3 repetitions in the minimum subset, 5 in the full matrix; layouts interleaved (C, A,
  A, C, C, ...) on the SAME loaded data so drift and noisy-neighbour effects hit both.
- Each run: 120 s warm-up (discarded; caches warm, autovacuum quiet), 300 s measurement. Saturation probes 60 s.
- Between repetitions: `VACUUM ANALYZE` not run (no inserts, see 2.4); counters are snapshotted, never reset.

### 1.4 Data volume and load time

- Banking: customers 10,000; accounts 1,000,000; transactions 2,000,000; cards 10,000: about 3.0M rows,
  roughly 0.5 GB with indexes (narrow rows). TPC-C (12 warehouses): order_line 3.6M, stock 1.2M, customer 360k,
  history / orders 360k each, new_order 108k: about 6M rows, roughly 1.2 GB. Both fit in memory on the
  candidate VMs (shared_buffers sized per node so the working set is cached; recorded).
- Load: the loader (2.5) writes with `COPY` in parallel per table; expected 3-6 min per (example, point) on the
  candidates. Each layout lives in its own database on the same cluster, both loaded once per point, so a
  point is loaded once and measured for both layouts.
- Reload needed when the data changes: banking `s` and the rank offset change who owns which accounts (child
  counts per parent rank), so every (s, offset) is a load; TPC-C `remote` changes only the transactions, so TPC-C
  loads once.

### 1.5 Size of the full matrix

Banking offset 0: 9 s x 2 layouts x 5 reps x (2 + 5) min = 10.5 h + 9 loads (~1 h) + saturation probes (~1.5 h).
Offsets: 4 more offsets x 5 s (around each s*) ~ 25 h. TPC-C: 6 x 2 x 5 x 7 min = 7 h. Times 3 RTTs only for the
minimum subset. **About 45 h of run time for the full matrix at one RTT**; the minimum subset (section 6) is
about 4 h.

---

## 1a. Phase 4.0: calibration, before any validation run

**Rule: the calibrated predictor's parameters are fitted only on these microbenchmarks, never on the validation
workloads (banking, TPC-C) or their measurements. They may be refitted once, from the microbenchmarks only,
before any validation run (section 4.3); after a validation run, P1's parameters never change.**

Microbenchmarks, on the same VM, cluster, pinning and GUCs as the validation runs, at each netem RTT (0.1, 0.5,
2 ms), each on its own small schema (a single hash table of 32 shards over the 3 workers, int8 key, one payload
column, 1M rows, cached), closed loop to saturation and open loop at a fixed rate, 3 repetitions of 120 + 300 s:
1. **single-shard point read** (`SELECT .. WHERE key = $k`, routed) and **point write** (`UPDATE .. SET payload =
   payload + 1 WHERE key = $k`): CPU-seconds per operation on the shard's worker and on the entry node, latency;
2. **multi-shard scan cost vs shard count**: an unrouted indexed predicate on tables of 4, 8, 16, 32 and 64 shards
   (per-shard cost and fixed per-statement cost by linear fit over the shard count);
3. **distributed write transaction**: BEGIN; one routed write on each of 2 (then 3) distinct workers; COMMIT, vs
   the same on one worker: the 2PC cost (extra CPU per participant, extra latency) at each RTT;
4. **reference table read and write** (100k rows): a standalone point read and a point write, and a reference read
   joined into a routed statement;
5. **entry-node CPU per statement** (planning and routing): CPU on the node the driver connects to, per routed,
   unrouted and reference statement, from items 1 to 4 (cgroup CPU over the window / statements executed).

**From these, per-operation costs**: c_read, c_write (per routed touch, on the shard's node), c_shard (per shard of
an unrouted statement) and c_stmt_scan (fixed), c_ref_read, c_ref_write (per node), c_plan (per statement, on the
entry node), and c_2pc(RTT, participants) (CPU per participant, and commit latency).

**The calibrated throughput predictor P1** (formula and fitting procedure committed before calibration, step
P4.0a): the model reports, per node, the touches per transaction by kind (routed read, routed write, unrouted per
shard, reference read, reference write), the statements per transaction, the 2PC share and the fan-out. The
service demand per transaction on node n is
  D_n = sum_kinds touches_n,kind * c_kind + statements_entry(n) * c_plan + P2PC * participants_n * c_2pc(RTT),
and the predicted saturated throughput is X = min_n cores_n / D_n (the bottleneck node in CPU-seconds, cores_n the
node's pinned physical cores). P1 ranks layouts by X (higher wins). Fitting: each c from its own microbenchmark,
as the slope of CPU-seconds against operations (non-negative least squares where several are fitted together),
with the bootstrap interval over repetitions; c_2pc per RTT from item 3. A second, latency predictor (mean commit
latency from the per-statement latencies and c_2pc latency) is reported as a diagnostic for H2, not scored.

**Model change this needs (small, in `io.shardml.cost`)**: the load vectors split by touch kind (today read and
write totals only), and per-node statement counts at the entry node; both are already computed internally
(Routing gives the kind of every statement). Done in step P4.0b with tests; no change to existing outputs.

---

## 2. The driver and the loader

### 2.1 Why not pgbench

pgbench 17.10 accepts `random_zipfian(lb, ub, s)` only for **s in [1.001, 1000]** (re-probed on the bench
coordinator: 0.5 and 1.0 and 1000.5 are errors, 1.001 and 1000 run), which excludes `s` = 0.9 and 1.0 of the
sweep. Per the PostgreSQL documentation its sampler is the rejection-inversion method of Hörmann and Derflinger
(not checked against the source). It has no rank offset (rank 1 is `lb`), no `within` domains (an account's
customer would need an extra query, which changes the load), and no `distinct from` / `else with`. So: a
custom Java driver that replays the workload exactly as the model defines it.

### 2.2 Replay: every feature, none dropped

The driver links the `shardml` core jar and builds its samplers from the same records the model evaluates
(`Workloads.of(model, overrides)`, `RankMapping.of(workload, offset)`):

| Feature | Model | Replay |
|---|---|---|
| domain values 1..size | `Workload.Domain` | the same |
| `uniform`, `zipf(s)` | pmf over ranks (StrictMath.pow) | inverse CDF over a cumulative array of the same pmf (`Marginals.draw`), then `RankMapping.value(domain, rank)` |
| rank offset k | `RankMapping` | the same object |
| `within` children | `LargestRemainder` counts, contiguous ids in parent-rank order | the same `RankMapping` (`firstChild`, `parent`) |
| projection `$a.customer` | `RankMapping.project` | the same (`projector(path)`) |
| `distinct from $y` | pmf renormalised over D minus y's value | redraw until the value differs (same distribution) |
| `$y, else with p:` | y with 1 - p, else the excluding draw | Bernoulli(p) from the seeded stream, then the excluding draw |
| `repeat k` | k independent iterations | a loop of k |
| statements | `Routing`, the SQL of `RouteCommand.sql` | prepared statements with the same shape: SELECT for reads, `UPDATE .. SET payload = payload + 1` for writes (a real write, no row count change), DELETE replaced by an UPDATE (see 2.4) |
| template mix | weight / total | a seeded categorical draw per transaction |
| params, `--set` | `Workloads.of` | the same overrides |

Each client has its own seeded `SplittableRandom` (seed = run seed + client id), so a run is reproducible.

### 2.3 Distribution check before any run

For every variable of every template: 10^6 draws, compared with the exact pmf (`Marginals`): a chi-square test
over the top-100 ranks plus one tail bin, and over buckets (the `KeyBuckets` mass m_use per routed binding),
p < 0.001 fails the driver build. Also checked: P[x != y] of each `else with` equals p (binomial test), and no
`distinct from` draw ever equals its base. This is a unit test of the driver (no cluster).

### 2.4 Writes and inserts

The model is a snapshot: inserts would grow tables during a run. So writes are updates of a payload column
(`balance`, `w_ytd`, `s_quantity`, ...), never inserts; TPC-C's inserts (orders, order_line, history,
new_order) are replayed as updates of the rows of the same key (stated simplification; the model treats inserts
and updates alike). Deletes (none in the examples) would be updates too. Recorded in every run manifest.

### 2.5 The loader shares the ids

Rows are generated from `RowCounts.forEachKeyValue` (rows per key value, the model's own numbers) and the
unique-id convention (1..rows); child keys from `RankMapping`. After loading, rows per node are read with
`run_command_on_placements(t, 'select count(*) from %s')` summed per node and must EQUAL the model's data-skew
rows per node exactly (the cost model's numbers); a mismatch stops the session. This checks the loader, not the model.

### 2.6 Connections, coordinator, CPU limit

- **Where the driver connects.** Citus 14 syncs its metadata to every worker (on the bench cluster
  every worker (Citus 14.2: `pg_dist_node.hasmetadata` and `metadatasynced` true for all workers,
  `citus.enable_metadata_sync = on`), so both options need no cluster change:
  - (a) **Through the coordinator only, the coordinator modelled as a node.** The model gains a coordinator node:
    c_plan for every statement, and standalone reference reads there (what Citus does, per the routing check). Simple, but one
    coordinator plans every statement and is likely to saturate first, so measured throughput would compare
    coordinator capacity, the same for both layouts, and hide the placement effects the model is about.
  - (b) **Through the workers (round-robin per client), no coordinator in the data path.** Each worker plans the
    statements it receives (c_plan spread 1/n), coordinates their 2PC, and executes standalone reference reads on
    its local placement, which is exactly the model's 1/n reference-read assumption. Costs: a routed statement
    whose shard is on another worker takes an extra hop (latency, and forwarding CPU on the entry worker, measured
    as c_plan in calibration); more connections per worker.
  - **Mode (b) is primary**, for every validation run. It removes a bottleneck the layouts do not cause, matches the
    model's reference-read assumption, and P1 accounts for the entry-node cost through c_plan. (a) is run once on
    the minimum subset as a sensitivity check (about 2 VM hours), with the coordinator modelled as a node.
- One JDBC connection per client (pgjdbc, prepared statements, autocommit off, one transaction per template
  execution: BEGIN; statements; COMMIT); in (b), client i connects to worker i mod 3.
- **CPU saturation check, every node**: per-container CPU sampled every second; a run in which any Citus node
  other than the bottleneck the predictor names, or the coordinator in any mode (it should be near idle in (b)),
  is above 85% at saturation is flagged, and the coordinator's CPU is reported for every run (risk 7.2).
- Driver CPU: measured from `/proc/<pid>/stat` over the measurement window against the driver's cpuset; a run
  where the driver exceeds 50% of its cores at saturation is rejected and repeated with more driver cores.

---

## 3. Measurements and their sources

| What | Source | How |
|---|---|---|
| Throughput | driver | committed transactions / measurement window, per template and total |
| Latency p50 / p95 / p99 | driver | HdrHistogram per template and total (open loop: from the scheduled start) |
| Per-node load (M4 diagnostic) | workers' `pg_stat_user_tables` per shard relation | after-minus-before deltas of `seq_scan + idx_scan + n_tup_upd` (no inserts), summed per node; never reset |
| 2PC rate (M1 diagnostic) | `pg_dist_transaction` | distinct gid prefixes (`citus_<initiator>_<pid>_<txn>`, last field dropped) / committed transactions, `citus.recover_2pc_interval = -1` during the run |
| Multi-shard share (M2 diagnostic) | `citus_stat_counters` | deltas of single vs multi-shard counts |
| Hot keys | `citus_stat_tenants` (`citus.stat_tenants_track = 'all'`) | top-100 keys' read counts vs the pmf |
| Rows per node (M3) | placements | `run_command_on_placements` counts per node (2.5) |
| Coordinator / driver / node CPU | host | per container cgroup CPU usage, 1 s samples |

**Run manifest** (JSON, committed with the results): VM size and region, `lscpu` (model, sockets, threads per
core), kernel, Docker version, container cpusets, memory limits, Citus and PostgreSQL versions (`citus_version()`,
`version()`), every non-default GUC (`pg_settings` where source <> 'default', and `citus.*`), netem config (`tc
qdisc show`, measured RTT), the shardml commit hash, the sha256 of every model / workload / schema file, params
and rank offset, seeds, client count, offered rate, window lengths, the placement map, and the driver's CPU.

---

## 4. Statistics and pre-registration

### 4.1 What a ranking test can show with two layouts

With two layouts per example, a ranking at one point is a sign (which is better). Rank correlation over two
items is meaningless; what can be scored is sign agreement across the sweep and the crossover's location.

- **Per point**: the measured difference (A - C throughput, and p99) with a 95% confidence interval from the
  repetitions (bootstrap over runs, 10,000 resamples; runs are the unit, not seconds). A point is **decided** when
  the interval excludes 0.
- **Across the sweep**: of the decided points, how many each predictor gets right, **always reported as a count
  next to the percentage** ("7 of 9 decided points, 78%"), with the undecided points listed.
- **Small-sample caveat** (stated in every report): a one-sided sign test against chance (p = 0.5) needs, for
  p <= 0.05, at least 5 of 5, 6 of 6, 7 of 7, 7 of 8, 8 of 9, 9 of 10 or 10 of 12 agreements; with 4 or fewer
  decided points no result is significant. Percentages over a handful of points are reported, not over-read.
- **The banking minimum subset has 5 points** (s = 1.0, 1.2, 1.25, 1.3, 1.4 at offset 0), so with all 5 decided
  the sign test passes only at **5 of 5** (p = 0.031). A **4 of 5** result (p = 0.19) is reported as a **near-miss**,
  with each point's bootstrap interval, and counts as neither success nor failure. Fewer than 5 decided points is
  inconclusive. **The full matrix decides the claim**; the minimum subset is a first look.
- **Crossover**: the measured s*_m is where the throughput difference changes sign, by linear interpolation of the
  per-point means (the model's rule), with a bootstrap interval; compared with each predictor's s* at that offset.

**Third layouts** (`C64`: banking C with 64 buckets; `W-item`: TPC-C W with `item` hash-distributed by `i_id`)
would make each point a 3-way ranking. **Deferred until after the minimum subset**: decided then, on its
results. The minimum subset keeps 120 s warm-up and 300 s measurement runs.

### 4.2 Two pre-registered predictors, hypotheses and criteria

- **P0, uncalibrated (the baseline)**: the layout with the lower bottleneck load (the model's M4 max_n L(n)) wins
  on throughput; the lower 2PC share wins on p99.
- **P1, calibrated (the one scored)**: the layout with the higher predicted saturated throughput X (section 1a)
  wins on throughput.
- **Order of commitments**, each a commit before the next step, never edited afterwards:
  1. P4.0a: the P1 formula and its fitting procedure (section 1a), before any calibration run;
  2. P4.0c: after calibration, the fitted parameters and the **predicted ranking table** for every planned point
     (example, offset, `s` / remote, RTT, layout pair: P0's and P1's winner, P1's X per layout, P1's predicted s*),
     before any validation run;
  3. then validation.
- **H1 (throughput ranking)**: at each decided point, P1's winner has the higher saturated throughput.
  Success: P1 right on >= 80% of decided points AND the count passes the sign test above. Failure: P1 right on
  < 60% of decided points. P0's score is reported next to it, by the same rule, as the baseline.
- **H2 (tail latency)**: at a fixed offered load, the layout with the lower predicted 2PC share has the lower p99
  (P0's rule; P1's latency estimate is a diagnostic). Reported with the same counts and caveat, not used to judge
  P1.
- **H3 (crossover, per hot-key placement)**: for banking, per offset, P1's predicted s* against the measured s*_m.
  At offset 0: success if s*_m exists in [0.9, 1.5] and |s*_m - s*_P1| <= 0.10; failure if no crossover in [0.9, 1.5]
  where P1 predicts one, or |s*_m - s*_P1| > 0.25. Across offsets {0, 1, 8, 21} (full matrix): Spearman of predicted
  vs measured s* >= 0.6; at offset 13, no measured crossover below 1.4 if P1 also predicts none there.
- **H4 (TPC-C)**: P1 names a winner per remote ratio (P0 cannot: its metrics disagree, section 0); scored like H1.
- Between success and failure: inconclusive. **Either outcome is a finding**: P1 failing while P0 succeeds, or both
  failing, is reported with the diagnostics (per-node load, 2PC rate, entry-node CPU) that show where the model or
  the calibration diverged.

### 4.3 If P1 fails

- **Refitting**: P1's parameters may be refitted **once**, **from the microbenchmarks only** (e.g. when a
  microbenchmark turns out to be flawed), and **only before validation**. A refit is committed with its reason and
  a new predicted ranking table (P4.0c repeated) before the first validation run. After the first validation run,
  P1 is frozen.
- **The validation points are not changed after P4.0c**: no point is added, dropped or moved (examples, layouts,
  offsets, `s` / remote values, RTTs, repetitions, windows) once the predicted ranking table is committed. A point
  that cannot be run (an infrastructure failure) is reported as missing, with the reason, not replaced.
- **A model change after seeing validation data** (a new touch kind, a coordinator node, a refitted cost, a
  different formula) is a **new version, P1b**, reported **alongside P1, never replacing it**, and scored only on
  points it was not fitted to (for example: changed after banking at offset 0, scored on offsets 1, 8, 21 and on
  TPC-C).
- **A failed hypothesis is written up as a finding**, with the data: the per-point measurements and intervals,
  P0's and P1's predictions, the calibration parameters, and the diagnostics (per-node load, 2PC rate, entry-node
  CPU) that show where the prediction diverged.

---

## 5. Environment

### 5.1 Shape: one VM, pinned containers

- One x86 VM. Each Citus node (coordinator + 3 workers) in a container pinned with `--cpuset-cpus` to its own
  PHYSICAL cores: Azure vCPUs are hyperthreads, so a node gets whole sibling pairs (`lscpu -e` gives the core of
  each CPU; pin both threads of a core to the same container), and the driver gets other cores, never a sibling
  of a node's core. Memory limits per container, swap off.
- Requirements: 4 Citus containers x 2 physical cores (4 vCPU) = 16 vCPU, plus the driver 4-8 vCPU, plus 2 vCPU
  for the host and collectors: **24-28 vCPU, 64-96 GB RAM, premium SSD 256 GB**.
- Two candidate sizes (the choice is recorded in every run manifest):
  - **32 vCPU / 16 physical cores, 128 GB** (e.g. Azure Standard_D32s_v5): 2 physical cores per Citus node.
  - **16 vCPU / 8 physical cores, 64 GB** (e.g. Azure Standard_D16s_v5): 1 physical core per Citus node, 4 vCPU
    for the driver; tighter, so the driver-CPU limit is likelier to reject runs.

### 5.2 Inter-node latency (netem)

- Applied inside each Citus container (`--cap-add NET_ADMIN`) on its egress, only towards the other Citus
  containers (a `prio` qdisc with a `netem delay RTT/2` band and `u32` filters on their IPs), so the
  driver <-> coordinator path stays at loopback speed (the model is about inter-node round trips).
- Swept RTT: 0.1, 0.5, 2 ms. Verified per session: `ping -c 100` between every container pair (median within 10%
  of the target RTT) and a `SELECT 1` round trip coordinator -> worker via `run_command_on_workers` timing.
  Recorded in the manifest.

### 5.3 Provisioning

A plain shell script (`bench/phase4/provision.sh`) with the Azure CLI and a cloud-init file: resource group,
VM, NSG (ssh from the operator's IP only), cloud-init installs Docker, pins the image `citusdata/citus:14.2.0-pg17`
by digest, clones the repo at a commit and builds the driver. Chosen over Terraform: one dependency (`az`), easy to
read, enough for one VM; everything in it is idempotent and logged.
- Between sessions: `az vm deallocate`; at the end: `az group delete` (removes everything).

---

## 6. Steps (a commit each, each with a "done when")

| # | Step | Done when | Effort |
|---|---|---|---|
| P4.0a | P1 formula and fitting procedure (1a, 4.2) committed | committed before any calibration run | 0.5 d |
| P4.0b | Model extension: load by touch kind, entry-node statement counts (no existing output changes); calibration harness (the five microbenchmarks) | unit tests; goldens unchanged; harness runs on the bench cluster (counts only) | 2.5 d |
| P4.1 | Driver core: samplers on the Phase 3 records, template mix, prepared statements from `RouteCommand.sql` (writes as updates); connection mode (b) and (a) | the distribution check (2.3) passes for both examples; unit tests for every let form | 2 d |
| P4.2 | Loader: rows from `RowCounts`, ids from `RankMapping`, parallel COPY | rows per node on the bench cluster equal the model's data skew rows exactly | 1.5 d |
| P4.3 | Measurement: counter snapshots and deltas, 2PC gid counting, HdrHistogram, manifest, CPU per node | a dry run produces a complete manifest and diagnostics | 1.5 d |
| P4.4 | Local dry run (emulated: counts only) | count diagnostics agree with the model within sampling error | 1 d |
| P4.5 | Provisioning, pinning, netem, verification | one command reaches a verified cluster (pins, RTT, metadata sync); one tears it down | 1.5 d |
| P4.0c | Calibration on the VM; fitted parameters and the predicted ranking table committed | committed before any validation run | 0.5 d + ~6 VM h |
| P4.7 | Minimum subset (P0 and P1 scored), plus the mode (a) sensitivity check | one figure with intervals; counts and caveat | 1 d wall, ~8 VM h |
| P4.8 | Full matrix (third layouts if decided after P4.7) | all points measured; manifests complete | 2-3 d wall |
| P4.9 | Analysis and report | H1-H4 scored as pre-registered; README section | 1.5 d |

**Effort**: about 12.5 working days of development and analysis, plus run time. **VM time**: calibration about 6
hours (5 microbenchmarks x 3 RTTs x 3 repetitions x ~7 min, plus saturation probes), the minimum subset about 6,
the mode (a) check about 2: about 14 VM hours to the first scored figure; the full matrix adds about 50.

**Minimum viable subset**: calibration (P4.0c), then banking C vs A at rank offset 0, `s` in {1.0, 1.2, 1.25, 1.3,
1.4}, 3 repetitions, RTT 0.5 ms, connection mode (b), 120 s + 300 s runs, saturated throughput and p99 at 70%
load. One figure: measured throughput ratio A/C vs `s` with intervals, P1's predicted ratio and s*, and P0's s* =
1.277 marked; with the counts and the sign-test caveat (5 points: only 5 of 5 passes; 4 of 5 is a near-miss, 4.1).
Repetitions: 3 for the minimum subset, 5 for the full matrix. Connection mode (b) is primary; mode (a) runs once,
on the minimum subset, as the sensitivity check. P1 as specified in 1a.

---

## 7. Risks and open questions

### 7.1 Open design choice

- **Third layouts** (`C64`, `W-item`, section 4.1): decided after the minimum subset, before the full matrix, and
  added to the predicted ranking table before any of their runs.

Fixed by this document: 3 repetitions for the minimum subset and 5 for the full matrix; 120 s warm-up and 300 s
measurement; connection mode (b) as primary and mode (a) as one sensitivity check; P1 as specified in section 1a;
the thresholds of section 4.2.

### 7.2 What could invalidate the comparison

- **An entry node saturates first**: in mode (a) the coordinator plans every statement; in mode (b) the planning is
  spread, but an entry worker can still saturate. Detected by the per-node CPU check (2.6); P1 includes c_plan.
- **Reference reads**: through the coordinator (mode a) Citus runs them there (the routing check, `bench/integration/test-cost-routing.sh`), against the model's 1/n
  assumption; mode (b) runs them on the receiving worker, which matches it. TPC-C's item reads (new_order, 45% x 10
  per order) make this matter for TPC-C.
- **Calibration does not transfer**: microbenchmark costs may not add up for mixed transactions (cache sharing,
  lock waits). Reported as a P1 failure mode; P0 is the check that the model's structure alone is not the issue.
- **Memory vs disk**: if the working set spills, I/O dominates and touches are not comparable; mitigated by sizing
  (1.4) and checking the buffer hit ratio per run.
- **Noisy neighbours / CPU frequency** on a cloud VM: mitigated by interleaving layouts and repetitions; a session
  whose repeated baseline drifts by > 5% is discarded.
- **Driver fidelity**: mitigated by 2.3 and the loader check 2.5.
- **Writes as updates** (2.4) change TPC-C's real write mix; stated.
- **Emulation** is out: no throughput or latency is taken from the local emulated cluster.

### 7.3 What Phase 4 may need from the Phase 3 model

- **Load by touch kind and entry-node statement counts** (P4.0b, needed by P1, which weights touches by kind
  with calibrated costs; P0 counts all touches alike).
- A **coordinator node** only if the mode (a) sensitivity check shows the coordinator matters; any such change
  after validation data is a new version (P1b, section 4.3).
- A **driver entry point** in the core: a public sampler built from `Marginals` (today `Marginals.draw` is
  package-private) so the driver does not copy the pmf code.
- Exposing per-template SQL with placeholders from `RouteCommand` (today it inlines values).

---

## Amendments

Appended, never edited in place; the text above stays as committed. Each entry is dated and states its evidence.

### Amendment 1 (2026-11-16): touch kinds, 2PC participation, the load diagnostic, emulated CPU

**Timing.** This amendment predates every measurement it affects: no calibration run (P4.0c) and no validation
run has been made. The only runs so far are the counts-only harness pass on the local emulated cluster
(`bench/calibration/run.sh`, commit `4679a66`), which fits nothing and is not a result.

**Evidence** (step P4.0b): the model extension (`CostModel.touchProfile`, commit `e270592`) and the calibration
harness (commit `4679a66`). In its local pass (30,000 keys, 4 clients, 20 s runs through the coordinator) every
microbenchmark's counts per executed transaction agree with the model, given points 1 and 5 below.

1. **The per-node load diagnostic of section 3 is wrong as defined.** `seq_scan + idx_scan + n_tup_upd`:
   - counts every routed write twice: an `UPDATE .. WHERE key = $k` increments both `idx_scan` (the lookup) and
     `n_tup_upd` (the harness's point-write benchmark);
   - counts the planner's own index probes: PostgreSQL's selectivity estimation reads the index
     (`get_actual_variable_range`) for a range bound outside the column's histogram and for a merge-join estimate,
     and those reads increment `idx_scan`; Citus plans every shard query anew on its worker, so every execution
     pays them. Measured: `EXPLAIN SELECT * FROM t WHERE k < 0` alone adds 1 to `idx_scan`; a join
     `t JOIN ref ON t.r = ref.id WHERE t.k = 5` adds 3 to ref's `idx_scan` (1 execution + 2 planner probes). In
     the harness the unrouted probe (`k < 0`) and the reference join showed exactly 2 scans per model touch.
   The diagnostic is redefined in a later amendment, before any measurement uses it.
2. **Six touch kinds**, not five: routed read, routed write, unrouted read, unrouted write, reference read,
   reference write (`TouchKind`). Section 1a's "unrouted per shard" cost c_shard applies to both unrouted kinds:
   **P1 sums the two unrouted kinds** and costs them with c_shard. Entry-node statement counts are the statements per
   transaction by kind divided by the number of nodes (mode (b), round-robin); in mode (a) the coordinator receives
   all of them.
3. **A reference table joined into a routed statement is modelled as routed** (each relation of the statement is a
   routed touch on the routed node, as in the Phase 3 load), so **P1 has no term of its own for it**: such a touch
   is costed with c_read. Microbenchmark 4 measures the joined case separately; its cost is reported as a
   diagnostic, not fitted into P1. **Threat to validity**: if a joined reference read costs differently from a
   routed read, P1 misprices the workloads that join reference tables (TPC-C's stock-level and new-order joins with
   `item` in layout W). Reported with the results, never corrected after validation data (section 4.3).
4. **P1's 2PC term uses per-node participation.** In D_n of section 1a, `P2PC * participants_n` is the model's
   probability, per transaction, that the transaction commits with 2PC **and node n is one of its participants**
   (a node a write of the transaction touches); the model computes it exactly (step P4.0b follow-up), and the
   calibration's 2PC benchmarks check it per node.
5. **CPU measured under amd64 emulation is not a valid result and is never reported**, neither as a cost, nor as a
   calibration parameter, nor as a diagnostic: the local bench cluster runs amd64 images emulated on an arm64 host,
   so its CPU-seconds measure the emulator. Counts-only checks (rows per node, touches, statements, 2PC
   transactions) do not depend on the CPU and are unaffected. Section 7.2's "Emulation is out" is extended from
   throughput and latency to CPU.

### Amendment 2 (2026-11-16): the per-node load diagnostic, redefined

**Timing.** Like amendment 1, this predates every measurement it affects: no calibration (P4.0c) or validation
run has been made; the only runs are the counts-only harness passes on the local emulated cluster.

**Definition** (replaces section 3's "after-minus-before deltas of `seq_scan + idx_scan + n_tup_upd`, summed per
node", which amendment 1, point 1 showed to double-count writes and to count planner index probes). On every
node, with `pg_stat_statements` preloaded (`pg_stat_statements.track = all`,
`pg_stat_statements.track_utility = off`) and reset after the last shard move before the run:
- **read touches on node n** = sum, over the `pg_stat_statements` entries of the run's database on n whose
  query begins with `SELECT`, of `calls` times the number of distinct shard relations of the layout's tables
  the query names (`<table>_<shardid>`);
- **write touches on node n** = the same over the queries beginning with `UPDATE`, `DELETE`, `INSERT` or `MERGE`;
- statements that read the statistics themselves (naming `pg_stat_user_tables`, `pg_total_relation_size`,
  `pg_dist_` or `pg_stat_statements`) are excluded;
- each as the after-minus-before delta over the measured window, compared per executed transaction with the
  model's touches summed over the read kinds and over the write kinds (`TouchProfile`).
It counts executions, so the planner's index probes do not count, an `UPDATE` counts once (as a write), and a
statement joining k shard relations counts k touches, as the model does.
**Per-node 2PC participation** (amendment 1, point 4) is measured as the distinct 2PC transactions (`gid` without
its last field) whose `pg_dist_transaction` records name the node's group, on every node, with
`citus.recover_2pc_interval = -1` during the run.

**Evidence.** The calibration harness (`bench/calibration/run.sh`), local pass through the coordinator (mode (a);
30,000 keys, 4 clients, 20 s per run, 14 runs): every read and write touch count per node, every statement count
and every 2PC count (total and per node) agrees with the model with no per-workload factor, within one transaction
per client plus four standard deviations of the model's own probabilities, and exactly wherever the count is
certain (for example 93,588 read touches on one node for the 64-shard probe, model 93,588.0; 7,247 2PC
transactions on each of three pinned workers, model 7,247.0). The unrouted probe and the reference join, which
showed 2 index scans per touch under the old definition, match without a factor.

**Limit: connection mode (b).** Entering through a worker with Citus local execution on (the default), a
statement whose shard is on the entry worker runs there without a connection, and that execution is recorded
neither in `pg_stat_statements` nor, as a 2PC participant, in `pg_dist_transaction`. Measured through the
published workers (6 clients, round-robin): point reads 9,552 / 9,477 / 8,485 read touches against the model's
14,238 / 14,225 / 12,746 (about two thirds: the local third is missing), and per-node 2PC participation 11,928 /
11,984 against 18,352 on each written worker; the totals (single-shard statements 41,209 and 36,704, 2PC
transactions 18,352) are exact. With `citus.enable_local_execution = off` on the workers the same runs match the
model on every node, but that setting changes the system being measured, so it is not used in validation runs.
**Therefore, in mode (b) this diagnostic is reported as measured and is not compared per node with the model;**
its per-node comparison is made in mode (a) runs (the sensitivity check, section 2.6), and in mode (b) only the
totals are compared. This changes no hypothesis or predictor: the per-node load is a diagnostic (section 3), and
P1 does not use it.

### Amendment 3 (2026-11-16): mode (b) per-node counts, entry shares, the count tolerance, amendment 2's timing

1. **Mode (b) per-node counts are validated in diagnostic-only runs with local execution off.** Amendment 2
   showed that, entering through a worker with Citus local execution on, the entry worker's own executions are
   invisible to `pg_stat_statements` and `pg_dist_transaction`, and that with `citus.enable_local_execution = off`
   on every node the per-node counts match the model. So: the per-node touches and per-node 2PC participation of
   mode (b) are validated in **diagnostic-only runs** with local execution off on every node (set for the run,
   restored after it); **performance runs keep the default (on)**, and in them only the totals are compared.
   **Threat to validity**: a touch executed locally (no connection, no network round trip, no remote parse) may
   cost less CPU than the same touch executed remotely, so a per-touch cost fitted on one mix of local and remote
   executions may misprice another. **P4.0c must test this**: the calibration measures the routed read and write
   costs with local execution on and off (or, equivalently, split by whether the entry worker holds the shard) and
   reports the difference; if it is material, it is reported with P1's results as a threat, never fitted after
   validation data (section 4.3).
2. **Entry shares.** The model's entry-node statement counts (amendment 1, point 2) assume that every entry node
   receives an equal share of the statements: 1/n of them in mode (b), with clients assigned round-robin. The
   driver records, per target, its clients and the transactions and statements it sent in the measured window,
   and flags the run as **non-uniform** when the client count is not a multiple of the number of targets, or when
   any target's share of the statements differs from 1/n by more than 0.02. A non-uniform run is reported as such
   and its entry-node comparison is not scored.
3. **The count tolerance** for every counts-only check (calibration harness, P4.4): with N the transactions the
   driver executed in the window (committed, committed after a retry, and failed), m the model's count per
   transaction for the quantity checked, C the number of clients, k the most one transaction can add to that
   count (its touches of that kind, its statements, or 1 for 2PC), and v the per-transaction variance from the
   model's own probabilities (r m - m^2 for a node's routed and reference touches, r their relations per such
   statement; p (1 - p) for a 2PC probability p; 0 for unrouted touches and statement counts):
   **|measured - N m| <= C k + 4 sqrt(N v)**. C k allows one transaction per client at the window's edges (a
   transaction whose counters straddle a snapshot); 4 sqrt(N v) is four standard deviations of the sum of N
   independent transactions, and is 0 where the count is certain, so those counts must match up to C k.
4. **Clarification of amendment 2's timing statement.** "This predates every measurement it affects" means: it
   predates **all P4.3-and-later validation measurements** (no validation or calibration run, P4.0c onward, has
   been made). The definition itself was derived and validated on calibration data: the counts-only harness
   passes on the local emulated cluster (`bench/calibration/run.sh`), which fit nothing and are not results.

### Amendment 4 (2026-11-16): the saturation flag, the warm-up rule, entry shares under a closed loop

**Timing.** Like the earlier amendments, this predates every P4.3-and-later validation measurement; it rests only
on counts-only harness runs on the local emulated cluster.

1. **The warm-up is a separate phase.** In every driver run the warm-up phase runs its clients on the same
   connections and random streams, then all of them stop; the before snapshot of the counters is taken with no
   client running, the hot-key counters (`citus_stat_tenants`) are zeroed, and only then does the measured phase
   start its clients. The after snapshot is taken once every client of the measured phase has finished. A
   snapshot taken while clients run would be recorded with `underLoad: true` and its duration; the driver takes
   none (`snapshotUnderLoad: false` in every manifest). Throughput and latency are unaffected: as before, only
   transactions started inside the measured window count, and the warm-up keeps its purpose (warm caches,
   prepared statements, connections).
   **The saturation flag** (section 2.6): every node's cgroup CPU is sampled every second over the measured
   window (over SQL, as the other counters); a node's utilization is CPU-seconds used per second divided by its
   cores (its cgroup CPU quota, else its cpuset); a node is **saturated when its mean utilization over the window
   exceeds 0.85**, and the run is flagged when any node is. Every node's mean, per-second maximum and the number of
   seconds above 0.85 are recorded, the coordinator's included. The driver does not know which node the
   predictor names as the bottleneck, so it lists every saturated node, and the analysis applies section 2.6's
   rule (a flagged node other than the predicted bottleneck, or the coordinator in any mode). On an emulated
   cluster the samples are recorded but are not a result (amendment 1, point 5; `valid: false`).
2. **Entry shares are not uniform under a closed loop, even with equal client counts.** Through the workers
   (mode (b)), 6 closed-loop clients (2 per worker) on the 2PC microbenchmark (`twopc-2`: one write on each of
   two workers pinned to `tpc1` and `tpc2`) with local execution on: the entry shares deviated from 1/3 by up to
   0.031 (flagged non-uniform, amendment 3, point 2), because the clients entering the third worker, which holds
   neither table and so executes nothing locally, ran slower than those entering a worker that executes one of
   their writes locally; a closed-loop client's share follows the speed of its entry node. **So uniform entry
   shares cannot be assumed under a closed loop**: they are measured and flagged per run (amendment 3), and the
   model's entry-node counts (1/n) are compared only on runs flagged uniform. **The open-loop driver will assign
   the entry node per arrival** (each arrival to the next entry node in turn, or drawn uniformly), so that the
   offered entry shares are 1/n by construction, independent of node speed. That change is part of the open-loop
   redesign, not yet made; until then open-loop runs are flagged like closed-loop ones.

### Amendment 5 (2026-12-11): how netem reaches the target RTT, and where it is applied

**Timing.** Made with the provisioning step (P4.5), before any calibration or validation run on the VM; it rests
only on trying the cluster script on the local emulated cluster.

1. **The delay is tuned to the measured RTT, not fixed at RTT/2.** On the local cluster the Docker bridge's own
   round trip was about 0.06 ms, and netem added about 0.19 ms of its own overhead on top of the configured delay
   (a 0.5 ms target set as 2 x 250 us measured 0.69 ms). At the 0.1 ms point a fixed RTT/2 would miss the target by
   more than the target itself. So the delay each way starts at (RTT - baseline) / 2, the baseline being the
   median ping between the Citus containers with no netem. The script then measures the median ping over all
   pairs and corrects the delay by half the error, at most four times, until the median is within 5% of the RTT.
   Section 5.2's verification is unchanged: `ping -c 100` between every pair, median within 10% of the target.
   The baseline, every tuning step and the final delay are recorded in the environment record of every session.
   The model's RTT is the round trip between nodes, and this makes the measured round trip the target, the
   bridge included.
2. **netem is applied from a helper container in each Citus container's network namespace**
   (`docker run --network container:<node> --cap-add NET_ADMIN`), not inside the Citus container. The qdisc
   (prio, a netem band, u32 filters on the other Citus containers' addresses) is the one section 5.2 describes,
   on the same interface, so its effect is the same. The Citus image is used unchanged (no `iproute2`, no
   `NET_ADMIN`), and the driver's path, through the published ports and the bridge's gateway, stays undelayed.
3. **Sizes fixed by the script** (5.1 leaves them open): the host keeps the first physical core; each node gets 2
   cores (1 when the VM has fewer than 11 physical cores); the driver gets every core left (7 on a D32s_v5).
   Memory per node is (RAM - 16 GB) / 4, at most 24 GB, with no swap; `shared_buffers` is a quarter of it
   (6 GB on a D32s_v5), above the 1.2 GB working set of section 1.4. The VM runs no apt timers or unattended
   upgrades.

### Amendment 6 (2026-12-11): the environment is a free 8-core VM

**Timing.** Made before any calibration or validation run, for cost alone: no measurement informs it. It
replaces section 5.1's two candidate sizes, section 5.3's provider, and amendment 5's point 3 (sizes).

1. **The VM**: one Google Cloud `t2d-standard-8` (Tau T2D, 3rd-generation AMD EPYC Milan; **8 vCPUs that are 8
   physical cores**, since SMT is always off on T2D; 32 GB), Ubuntu 24.04, in `us-central1`, under the free trial.
   The trial's billing account is never charged unless a full account is activated, and it caps concurrent use
   at 8 vCPUs, which this one VM fills. Azure was set aside because the subscription available (Azure for
   Students) allows 6 vCPUs per region and no quota increases. A 16-vCPU (8-core) GitHub codespace serves only for a dry run of the
   cluster script (P4.5); nothing measured there is a result.
2. **Sizes**: the host keeps 1 core, **each Citus node (coordinator and 3 workers) gets 1 physical core**, and the
   driver gets the remaining 3. Memory per node is 5 GB with no swap, `shared_buffers` a quarter of it (1.25 GB),
   above each worker's share of the largest working set (TPC-C, about 1.2 GB over 3 workers, section 1.4).
3. **What changes for the claims**: nothing in the hypotheses, predictors or thresholds (section 4). Both
   predictors rank layouts by relative load on the nodes, P1 in calibrated CPU-seconds, which do not depend on
   how many cores a node has; absolute throughput was never a claim. The report states that the nodes had one
   core each. A single-core node runs PostgreSQL's background work (checkpointer, autovacuum, Citus maintenance)
   on the same core as the queries; this is the same for every layout, and the per-node CPU check (2.6) records it.
4. **The driver's CPU limit** (2.6: a run where the driver uses more than 50% of its cores at saturation is
   rejected and repeated with more driver cores) cannot add cores here. The driver has 3 cores against 3 worker
   cores at saturation. If calibration shows the driver above the limit, the response is a further amendment,
   written before any validation run, from the calibration runs only.
5. **Budget and deadline**: about 80 VM hours (section 6) at about $0.34 an hour, roughly $27 of the trial's
   $300 credit, plus the disk while it is kept. The trial started on 2026-12-11 and lasts 90 days: **every
   calibration and validation run must finish by 2027-03-11**, or the remaining runs move to an equivalent
   8-physical-core x86 Linux machine (recorded in the run manifests, as every environment is).
6. **Provisioning** (5.3): `bench/phase4/provision.sh` uses the gcloud CLI (a network of its own, ssh from the
   operator's IP only, cloud-init as the instance's user-data); between sessions the VM is stopped, at the end
   deleted. The environment record takes the machine type, zone and CPU platform from the GCE metadata server.

### Amendment 7 (2026-12-11): the lowest RTT level is native, not 0.1 ms

**Timing.** Before any calibration or validation run; it rests on the cluster script's dry run in a GitHub
codespace (native x86, kernel 6.8 on Azure), which measured the network and nothing of the model.

1. **netem has a floor.** With netem off, the median ping between the Citus containers was 0.026 ms. With
   any delay from 1 to 100 us each way it was 0.257 ms, flat; above that it grew as expected (150 us: 0.355 ms,
   250 us: 0.556 ms; 222 us: 0.499 ms; 987 us: 2.02 ms, within 1% at both 0.5 and 2 ms, run after run). Any
   netem delay costs about 0.115 ms per direction on top of its setting, so a round trip between 0.03 and about
   0.26 ms cannot be produced, and section 5.2's 0.1 ms level is unreachable.
2. **The RTT levels are native, 0.5 and 2 ms** (sections 1.1, 1a and 5.2): native means no netem, the containers'
   own round trip over the Docker bridge, measured (median ping per pair) and recorded in every session's
   environment record; it is the lowest RTT the machine has, and it stands for nodes close together. The
   calibration fits c_2pc at each of the three levels as before, the native level at its measured RTT.
   Section 5.2's 10% check applies to 0.5 and 2 ms; at the native level the median is recorded, not checked.
   The minimum subset (section 6) is at 0.5 ms and is unchanged.
3. **The floor is checked on the VM.** The first session on the VM runs `cluster.py probe` (the median ping at
   delays from 0 to 250 us) and keeps its record. The levels stay native, 0.5 and 2 ms whatever it shows; it
   only confirms that 0.5 ms is above the VM's floor. If it is not, a further amendment, written before any
   calibration run, sets the middle level.

### Amendment 8 (2026-12-11): the RTT levels are 0.1, 0.5 and 2 ms again

**Timing.** Before any calibration or validation run. It rests on the VM's first session (amendment 7, point 3)
and a check of 0.1 ms that followed; both measured the network and nothing of the model. Amendment 7, point 3,
said the probe would not move the levels; this amendment moves them anyway, for the reason in point 1, and
states it here rather than leave the change implicit.

1. **The floor was the codespace's, not netem's.** On the VM (t2d-standard-8, AMD EPYC 7B13, kernel
   7.0.0-1021-gcp) `cluster.py probe` found no floor: the median ping was 0.031 ms with netem off and rose
   smoothly with the delay (1 us: 0.044 ms, 10 us: 0.083, 30 us: 0.110, 50 us: 0.161, 100 us: 0.290,
   250 us: 0.596). Amendment 7 replaced 0.1 ms for a limit of a machine that is not the one the plan measures
   on (amendment 6).
2. **0.1 ms holds on the VM.** `cluster.py up --rtt 0.1` tuned to 26 us each way (0.1015 ms), and three
   verifications in a row passed, every pair's median between 0.0985 and 0.105 ms, within 5%, well inside
   section 5.2's 10%. At 0.5 ms (224 us each way) two verifications gave 0.498 to 0.507 ms.
3. **The RTT levels are 0.1, 0.5 and 2 ms** (sections 1.1, 1a and 5.2 as first written): every level is set
   by netem and checked to 10%. Amendment 7, point 2, is withdrawn. The native round trip (netem off) is still
   measured and recorded, by `cluster.py probe`, as a description of the machine, not as a level. The minimum
   subset (section 6) is at 0.5 ms and is unchanged.
4. **The records** are the probe (`20261211T225057Z-probe.json`) and the environment records of the 0.5 and
   0.1 ms checks (`20261211T2248*`, `20261211T2321*`), kept with the calibration's results.

### Amendment 9 (2026-12-12): how the calibration runs on the VM

**Timing.** Before any calibration run. It rests on a smoke run on the VM (`bench-runs/smoke`, commit `ead1cde`:
all 14 calibration workloads, 1M keys, RTT 0.5 ms, mode (b), 24 clients, 10 s + 30 s each), which exercised the
harness and measured the driver and the loads; nothing is fitted from it and it is not a result.

1. **The client steps are multiples of 3.** Section 1.2 steps N through 8, 16, 32, 64, 128; in mode (b) client i
   enters through worker i mod 3, so N must be a multiple of 3 for equal entry shares (amendment 3). The steps
   are **9, 18, 33, 66, 129** (the nearest multiple of 3 at or above each). The plateau rule is unchanged: the
   smallest N whose throughput is within 3% of the maximum. Each probe is one harness run of 30 s warm-up and
   60 s measured, per workload and RTT; the measured runs then use that workload's plateau N.
2. **The full set** (section 1a): all 14 workloads (point read and write; scan at 4, 8, 16, 32, 64 shards; 2PC
   1x2, 2, 1x3, 3; reference read, write, join) at every RTT (0.1, 0.5, 2 ms), closed loop, 3 repetitions of
   120 + 300 s. Section 6's estimate of about 6 VM hours counted the 5 microbenchmarks, not their 14 workloads;
   it becomes about **20 VM hours**: 14 x 3 x 3 x 7 min = 14.7 h measured, about 5 h of probes, and loads of
   seconds (the smoke run: 3 to 12 s per schema). The order is 0.5 ms first (the minimum subset's RTT), then 0.1,
   then 2 ms; each RTT is one unattended session, the VM stopped after it.
3. **Open loop comes later.** P1's parameters are fitted from the closed-loop runs only (section 1a: slopes of
   CPU-seconds against operations). The calibration's open-loop runs, which feed only the latency diagnostic,
   wait for the open-loop redesign (amendment 4, point 2) and are made before any validation run.
4. **What the smoke run showed.** The driver's CPU stayed under the 50% limit (section 2.6) in every run, at
   most 37% mean on its 3 cores (reference read, 15,182 transactions/s); the coordinator was at 4%; the workers
   saturated (above 0.85) in every workload but reference write, which reached 177 transactions/s with the
   workers at 18%: Citus serializes writes to a reference table, so it is bound by that lock, not by CPU. Its
   c_ref_write is still CPU-seconds per write; the plateau rule picks its N as for the others. Every count per
   transaction agreed with the model.
5. **The fitting script** implements section 1a as written and is committed before it is run on any
   calibration data.

### Amendment 10 (2026-12-12): local execution off and 300 connections, in every run; the first 0.5 ms session is void

**Timing.** Before any fit and before any validation run. It rests on the first calibration session at 0.5 ms
(2026-12-12, `bench-runs/calibration/rtt0.5-20261212T001222Z`, commit `fc7d086`) and on diagnostics that followed
it; nothing has been fitted, and that session's measurements are not used (point 4).

1. **Citus 14.2 leaks memory under local execution.** In the session, twopc-1x2 and twopc-1x3 (every write on
   worker1, the clients entering through the workers) lost 600 to 800 transactions per run to connection errors:
   the kernel's OOM killer killed a worker1 backend 9 times (`Memory cgroup out of memory`, the backend at about
   1.7 GB of anonymous memory against the node's 5 GB). A two-minute test on the VM (twopc-1x2, 9 clients)
   measured the largest driver backend on worker1: with `citus.enable_local_execution = on`, 6, 406, 872 and
   1,301 MB at 40, 80, 120 and 160 s; with it off, 11 MB throughout. The validation workloads (banking, TPC-C) run
   multi-statement transactions over the entry worker's own shards too, so they would meet the same leak.
   A standalone reproduction (one Citus 14.2 node holding its own shards, pgbench, two-update transactions;
   kept outside this repository) shows it needs both local execution and server-side prepared statements:
   with both, a backend reached 1.7 GB in 20 s and was killed; with either off, it stayed at 15 to 16 MB. The
   driver meets it because pgjdbc switches to server-side prepared statements after five executions.
2. **Local execution is off in every calibration and validation run**, set on every node's command line
   (`bench/docker-compose.yml`), checked by `cluster.py verify` and by the harness. Amendment 3, point 1's rule
   that it stays on in performance runs is withdrawn. Consequences: an entry worker reaches its own shards
   over a connection to itself (more CPU per local statement; the calibration measures it, in c_read, c_write
   and c_plan, under the same setting as validation); and in mode (b) the per-node touch and 2PC counts become
   observable, so they are checked, not only listed.
3. **max_connections is 300 on every node** (it was PostgreSQL's 100). The 129-client probes failed with "too many
   clients already", and in scan-64's measured runs the CPU sampler could not connect to the workers; 300 covers
   129 clients plus Citus's connections between the nodes. Citus's shared connection pool limit follows
   max_connections, so this also changes how many connections a multi-shard scan may open under load (the probes
   showed scan throughput falling steeply past its peak, e.g. scan-8 1,364 tx/s at 18 clients, 366 at 33).
4. **The 0.5 ms session is void and is repeated** in full under these settings: its 11 clean workloads ran with
   local execution on and 100 connections, which no longer match the validation runs. Its records are kept as
   the evidence for this amendment, not as calibration data. The repeat adds about 8 VM hours (amendment 9: about
   28 in all).
5. **netem is retuned once if verification fails only on the RTT.** After a VM restart the tuning settled at 185 us
   each way and the RTT then drifted to 0.44 ms; verification failed and the harness refused to run, as it
   should. `cluster.py up` and `rtt` now retune once when the ping checks are the only failures; any other
   failure, or a second one, still stops the session.

### Amendment 11 (2026-12-18): local execution on and unnamed statements in every run; the 0.5 ms session is redone

**Timing.** Before any fit and before any validation run. **No validation data has been seen**: no P4.3-and-later
validation run has been made. It rests only on calibration data: the repeat 0.5 ms session (2026-12-12,
`bench-runs/calibration/rtt0.5-20261212T160902Z`, commit `6c22b29`, local execution off, prepared statements), the
void first session (amendment 10, local execution on), and tests on the local emulated cluster and a single Docker
node (counts and memory only; no emulated timing is used). Nothing was foreseen: the failure in point 1 was
observed in the session, and every change below follows from it.

**The chain.** Amendment 3, point 1 kept local execution on in performance runs and off in diagnostic count
runs. Amendment 10, point 2 withdrew that and set it off in every run, to avoid a Citus 14.2 memory leak. This
amendment reverses amendment 10, point 2: amendment 3, point 1 applies again, with its threat to validity and its
P4.0c test (point 6), and the leak is avoided another way (point 3). Amendment 10's other points stand
(`max_connections` 300, the netem retune, the first session void).

1. **ref-read failed its count check in the repeat session, in all 5 probes and the measured run.** With local
   execution off, every standalone reference read went to the coordinator's copy: in the 5 probes (9 to 129
   clients) and the 3 measured runs (33 clients), the workers recorded 0 reads and the coordinator all of them
   (950,275, 954,820 and 948,841 in the measured runs). The model places them 1/3 on each worker. The coordinator
   ran at 1.0 of its core and the workers at 0.4; throughput was 2,650 to 3,395 transactions/s in the probes and
   3,163 to 3,183 in the measured runs. In the void first session, with local execution on, ref-read reached
   14,428 to 15,186 transactions/s in its probes and its count check passed: each worker executed exactly the
   reference reads that entered through it (equal to the driver's per-target statement count in all 8 runs).
   The 13 other workloads passed.
2. **Cause, and why a ref-read-only exception would not do.** Without local execution Citus runs a standalone
   reference read on the coordinator in mode (b) too, not on the entry worker's own copy. Section 2.6 chose mode
   (b) because the entry worker reads its own copy (the model's 1/n), and section 7.2 notes that TPC-C's item
   reads (new_order, 45% of transactions x 10 reads) depend on it. With local execution off, validation would
   send those reads to the coordinator, a bottleneck the model does not have; local execution on for ref-read
   alone would calibrate c_ref_read on local reads that validation would never make.
3. **The leak needs server-side prepared statements, and unnamed statements avoid it.** Amendment 10 found that
   the leak needs both local execution and server-side prepared statements. pgjdbc with `prepareThreshold=0`
   sends every statement as an unnamed statement (the extended protocol, parameters bound, nothing kept on the
   server). On a single Citus 14.2 node (the reproduction of amendment 10; amd64 emulated; 4 clients, two-update
   transactions on local shards, local execution on), the largest backend stayed at 19 to 20 MB over 40 s with
   unnamed statements, and grew from 114 to 195 MB in 30 s with prepared statements (pgbench `-M extended` and
   `-M prepared`). Point 9 tests this on the VM before any run uses it.
4. **The rule: local execution on (Citus's default) and unnamed statements (`prepareThreshold=0`), in every
   calibration and validation run, diagnostic runs included**, except that diagnostic runs set local execution
   off (point 7). Local execution is no longer set on the nodes' command line; `cluster.py verify` checks that
   it is on, a diagnostic run sets it off for its duration with `ALTER SYSTEM` and resets it after (as before
   amendment 10), and every run records the setting of every node in its manifest and stops if it differs from
   the run's plan. The driver's `prepareThreshold` is recorded in every manifest.
5. **A deviation from the driver specification (section 2.6: pgjdbc, prepared statements).** With unnamed
   statements, every execution is parsed and planned again, by PostgreSQL and by Citus (the router planner, and
   the deparsed shard query); with prepared statements part of that is cached after the fifth execution. So the
   per-statement CPU on the entry node is higher, and it is fitted into c_plan. Calibration and validation use
   the same protocol, so c_plan is fitted under the conditions it predicts. **Limit**: absolute capacities are
   lower than an application with prepared statements would reach, and c_plan weighs more against the touch
   costs than it would there; it is reported with P1's results.
6. **Amendment 3's threat applies again.** With local execution on, a touch on the entry worker's own shard runs
   without a connection and may cost less CPU than a remote touch, so a per-touch cost fitted on one mix of local
   and remote touches may misprice another. As amendment 3, point 1 requires, P4.0c reports the difference: the
   CPU-seconds per transaction of each workload's diagnostic run (point 7, local execution off) against its
   measured runs at the same client count. It is reported, never fitted (section 4.3).
7. **Which run checks which counts.** Entering through the workers with local execution on, an execution on the
   entry worker's own shard appears neither in `pg_stat_statements` nor in `pg_dist_transaction` (amendment 2).
   So, per workload:

   | workload | probes and measured runs (local execution on) | diagnostic run (local execution off) |
   |---|---|---|
   | point-read, point-write | totals checked; per-node listed | per-node touches checked |
   | scan-4, -8, -16, -32, -64 | totals checked; per-node listed | per-node touches checked |
   | twopc-1x2, -2, -1x3, -3 | totals checked; per-node listed | per-node touches and 2PC participation checked |
   | ref-write, ref-join | totals checked; per-node listed | per-node touches checked |
   | ref-read | totals checked; **per-node reads checked** | none (with it off, Citus reads on the coordinator: point 1) |

   "Totals" are the single- and multi-shard statements and the 2PC transactions. ref-read's per-node check in
   the on runs compares each worker's reads with the reference reads the driver sent through that worker, up
   to one per client (C k, k = 1): a local reference read is counted, as point 1 found. The model's 1/n is
   compared through the entry shares (amendment 3, point 2). **The diagnostic run**: per workload and session,
   one run at the workload's plateau N, 30 s warm-up and 60 s measured, local execution off on every node,
   unnamed statements. Its counts are checked; its throughput and CPU are not fitted.
8. **Connection churn, and the client caps for validation.** Past their peak the scan workloads lost most of
   their throughput (scan-4: 1,638 transactions/s at 18 clients, 557 at 33; scan-8: 1,169 at 9, 298 at 18), and
   the bottleneck worker's CPU per transaction rose (scan-4, worker1: 0.61 to 1.8 ms; scan-8, worker2: 0.83 to
   3.4 ms; scan-32: 2.3 to 9.6 ms), with that worker at 0.97 to 1.0 of its core before and after the peak.
   Citus runs at its defaults (`citus.max_cached_conns_per_worker` 1, `citus.max_adaptive_executor_pool_size` 16,
   `citus.executor_slow_start_interval` 10 ms, the shared pool at `max_connections`): a multi-shard query opens
   another connection per worker each 10 ms its tasks wait, and closes all but one after the transaction. On the
   local emulated cluster (connection counts only), scan-8 opened 0.6, 1.1 and 1.7 new sessions per transaction
   on each worker at 9, 18 and 33 clients; no pool limit was reached (at most about 60 backends per worker, of
   300). So once a worker saturates, queries slow down, open more connections, and cost more CPU each.
   Single-shard workloads did not collapse (point-read: 4,146 at 18 clients, 3,195 at 129). **Caps**: a validation
   workload with multi-shard statements runs at most 9 clients (3 per entry worker), or at most 18 when none of
   its multi-shard statements touches more than 4 shards (as scan-4); no workload runs past its own probed
   plateau. If the redone probes (point 10) show an earlier knee, the lower cap applies; a higher one needs an
   amendment. **Limit**: connection churn at Citus's default settings is stated as a limit of the results; no
   Citus setting is tuned now.
9. **The leak gate, on the VM, before any run under the rule.** Cluster at 0.5 ms, mode (b), local execution on
   on every node. Gate runs, unnamed statements: twopc-1x2 at 9 clients and twopc-1x3 at 18 (their plateaus in
   the repeat session), each a 30 s warm-up and **600 s measured**. Every 10 s, the private memory (RssAnon) of
   every driver backend on every node is sampled. **Each gate run passes when all four hold**: (a) no driver
   backend's RssAnon exceeds **64 MB** in any sample; (b) the largest backend's RssAnon grows by at most
   **8 MB** from the sample at 120 s to the last (the leak grew by about 11 MB/s: over 6 GB in that span);
   (c) no OOM kill on any node (`oom_kill` in each node's cgroup `memory.events` unchanged); (d) the driver
   records no connection error and no failed transaction. **Controls**, after both gate runs, so that an OOM kill
   in a control cannot affect them: the same two workloads and client counts with prepared statements
   (`prepareThreshold=5`), local execution on, 30 s warm-up and 180 s measured. Each control must show the leak
   (a driver backend above **256 MB**, or an OOM kill); a control that does not makes the gate inconclusive,
   which counts as a failure. If either gate run fails, or the gate is inconclusive, the sessions do not start.
10. **The sessions.** The 0.5 ms session is redone under the rule, then 0.1 and 2 ms (amendment 9's order), each
    with its diagnostic runs (point 7). The repeat 0.5 ms session (`rtt0.5-20261212T160902Z`), its failed
    ref-read included, is kept and labelled **superseded** (local execution off, prepared statements), as is
    the void first session (`rtt0.5-20261212T001222Z`); neither is calibration data. About 9 VM hours per session
    (amendment 9's 7, the 14 diagnostic runs, and loads), about 0.5 h for the gate.

### Amendment 12 (2026-12-22): the low RTT level is native, measured before and after every run

**Timing.** No validation data has been seen: no validation run (P4.3 onward) has started. Calibration data
exists at 0.5 ms (the redo, `rtt0.5-20261218T205523Z`) and 2 ms (`rtt2-20261222T004726Z`, running when this was
written), and nothing has been fitted. Calibration at 0.1 ms has never completed. This amendment rests on the
network records of the three failed 0.1 ms sessions and the 0.1 ms validation between them. What it describes
was observed, not foreseen: nothing before 2026-12-19 showed the level to be unstable on the VM.

1. **The chain: amendments 7, 8 and 12.**
   - **Amendment 7** replaced 0.1 ms with the native round trip, because a codespace showed a netem floor:
     any delay measured at least 0.257 ms, so 0.1 ms could not be produced.
   - **Amendment 8** restored 0.1 ms for two reasons. On the VM, `cluster.py probe` found no floor, since the
     median ping rose smoothly from 0.031 ms with the delay. And 0.1 ms held there: three verifications in a
     row put every pair between 0.0985 and 0.105 ms.
   - **This amendment** returns the low level to native for a third reason, unrelated to a floor. Amendment
     8's first reason still stands: netem can produce 0.1 ms on the VM. Its second does not hold over time.
     The VM's network varies by about as much as 0.1 ms's band, so the level cannot be kept, only reached
     now and then (point 2).
   - **Why amendment 8's reason does not apply to native.** Under this amendment the RTT is a measured
     covariate, not a controlled level. Nothing has to hold a target, so the RTT's variation is not a failure
     to be checked against a band. It is recorded run by run, and it enters the fit as measured (point 4).
   - **Claims dropped.** Claims about 0.1 ms specifically are dropped. The plan's low point becomes native
     latency: the bridge's own round trip, about 0.02 to 0.04 ms on this VM, which stands for nodes close
     together. The 0.5 and 2 ms levels and the minimum subset (section 6, at 0.5 ms) are unchanged.

2. **The evidence.**
   - **First 0.1 ms session** (`rtt0.1-20261219T225307Z`, commit `d17e3a1`, void). The pre-run check refused
     most runs. One to four pairs measured 0.0785 to 0.0925 ms against the band of 0.09 to 0.11 ms, and at
     that commit the check could not retune.
   - **0.1 ms validation** (`rtt-validation-20261220T160855Z`, commit `0df0c0e`, passed). It ran 24 pre-run
     checks over 20 minutes, with one retune. Every pair stayed between 0.102 and 0.110 ms. Within any one
     check, the pairs spread by about 0.007 ms.
   - **Second 0.1 ms session** (`rtt0.1-20261220T162928Z`, void). It aborted on a systemd reload, not on the
     RTT. It needed two retunes in three hours, and the RTT after one run was 0.114 ms, outside the band.
   - **Third 0.1 ms session** (`rtt0.1-20261222T002253Z`, commit `779264d`, void). It aborted at its second
     probe. At an unchanged delay of 27 µs each way, the pairs measured 0.102 to 0.110 ms after `cluster up`.
     After the first probe, minutes later, they were 0.104 to 0.129 ms; before the second, 0.122 to 0.137 ms.
     The bridge's own round trip, with netem off, was 0.0175 ms at `cluster up` and 0.0407 ms three minutes
     later. After the single retune (16 µs each way), the six pairs in one check spanned 0.0785 to 0.1075 ms.
     That is a spread of 0.029 ms, against a band that is 0.02 ms wide in total, so no single delay can put
     every pair inside it.
   - **The other levels.** The 0.5 ms redo passed all 98 of its pre-run checks, with pairs between 0.489 and
     0.547 ms. That band is 0.1 ms wide, so the same absolute variation fits inside it.

3. **The levels** (sections 1.1, 1a and 5.2) are native, 0.5 and 2 ms.
   - **Native** means no netem (`cluster.py up --rtt 0`). The pre-run check verifies that no netem delay is
     in place, and records each pair's median ping without checking it against a band.
   - **Every run's RTT is recorded** before and after the run, in its manifest (`rttChecks`), as at the other
     levels.
   - **0.5 and 2 ms** keep section 5.2's 10% check, the single retune and fail-fast.
   - **Amendment 8, point 3** (the levels are 0.1, 0.5 and 2 ms) is withdrawn. Its points 1, 2 and 4 stand as
     records.

4. **The RTT term in P4.0c** (section 1a: "c_2pc per RTT from item 3").
   - **The fit.** c_2pc (CPU per participant, and commit latency) is fitted against each run's measured RTT,
     across all runs of the three levels: c_2pc(RTT) = a + b * RTT, by least squares, with the same bootstrap
     interval over repetitions.
   - **Each run's RTT.** It is the mean of its pre-run and post-run median over the six pairs. The 0.5 ms
     redo predates the after-run record, so its runs use their pre-run median only.
   - **The other costs** (c_read, c_write, c_shard, c_stmt_scan, c_ref_read, c_ref_write, c_plan) are fitted as
     before. The RTT enters only through c_2pc, as section 1.1 expects the 2PC cost to carry the dependence on
     the RTT.
   - **What P4.0c reports**: the fitted a and b with their intervals, the fit's residuals by level, and the
     native level's median RTT. That median is the median of the per-run RTTs above, over the native
     session's measured runs.

5. **Predictions at the native level.**
   - **Primary, pre-registered.** The predicted ranking table (section 4.2, committed with P4.0c before any
     validation run) gives the native points at the calibration's median native RTT (point 4). H1 to H4 are
     scored on it, as section 4.2 states.
   - **Secondary, labelled as such.** For each native-level validation run, P1 is also evaluated at that
     run's own measured RTT (the mean of its pre-run and post-run medians), with the same frozen P4.0c
     parameters. Nothing is refitted.
   - **Reporting.** Both predictions are reported side by side, with the secondary's counts by the same
     rules. The secondary is not used to judge P1. Where the two disagree on a winner, that is reported as
     a finding about the RTT's effect.

6. **A sanity range for the native RTT, stated before any native-level run.**
   - **Observed.** The native median ranged from 0.0175 to 0.0407 ms: the third 0.1 ms session's two
     netem-off measurements. The VM's other netem-off measurements fall inside that range: 0.031 ms (amendment
     8) and 0.0248 ms (the 0.5 ms redo's `cluster up`).
   - **The range.** With a margin of about 0.0075 ms below and 0.02 ms above, the sanity range is **0.010 to
     0.060 ms**, for the median over the six pairs.
   - **The flag.** A run whose pre-run or post-run median over the pairs lies outside it is flagged in its
     record and in the session's report.
   - **Flag only.** It is not a new void criterion: a flagged run is kept and fitted like any other, and the
     flag is reported with it. The pre-run check's other conditions (netem off, pins, memory, no swap, metadata
     sync) still refuse a run, as before.

7. **The records.** The three 0.1 ms sessions stay on disk, labelled SUPERSEDED, as evidence and not as
   calibration data. Nothing from them is fitted, and no plateau from them is reused. The native session runs
   with the same stop rules as the others: fail-fast on a refused run, and the recorded-only additions (RTT
   after each run, swap after each run, systemd reload requests in the session window). About 9 VM hours.

### Amendment 13 (2026-12-23): a connection-slot cap on the probe ladder

**Timing.** Before any fit and before any validation run. It rests on the 2 ms calibration session
(`bench-runs/calibration/rtt2-20261222T004726Z`, commit `779264d`) and the native session
(`rtt0-20261222T115906Z`, commit `a4abbe6`). The first draft was sealed before any backendPeak value was read:
SHA-256 `81ab4ecfa2f28e7faa3cb4bee4f185a9bf6885289fd5d5c4309306b92df6ad54`, recorded in commit `3b18b86`
and committed as `docs/amendment-13-draft.md`. Point 6 was revised after the seal (point 9 says how and why).
The threshold and point 4 are as sealed.

1. **What happened.** At 2 ms, scan-32's probe throughput rose at every step (55, 64, 74, 77, 85 tx/s at 9 to
   129 clients). So the plateau rule (amendment 9, point 1) chose 129, the top step. The 129-client probe itself
   logged no refused connection. During the measured runs at 129 clients, worker3 refused thousands of
   connections ("sorry, too many clients already", max_connections 300), with a few on worker1 and worker2.
   Every measured rep and the diagnostic run failed because the harness's CPU counter could not connect to
   worker3. The transactions did not fail (0 failed, 0 connection errors), since Citus treats its extra parallel
   connections as optional. Measured throughput was 51.9 tx/s against the probe's 84.9, so the limit also
   throttled the runs. scan-64's 129-client probe at 2 ms hit the same limit: worker2 and worker3 refused
   connections during it. Its plateau was 66, and its measured runs at 66 logged no refusals.
2. **Why it depends on the level.** Citus's adaptive executor opens extra connections to a worker when its
   tasks wait. At 2 ms each scan holds its connections longer, so the same client count takes more slots than at
   0.5 ms. Slot use also grows after the probe: at 2 ms, scan-32's 60 s probe at 129 showed no refusals, and the
   120 s warm-up that followed did. At native, scan-64's 129-client probe peaked at 176 client backends, and its
   measured runs at 252, 303 and 304; worker3 refused 891 connections during reps 2 and 3.
3. **The rule.** The pool is a worker's max_connections, 300. Citus's shared pool limit follows it
   (amendment 10, point 3). A probe step is **over the cap** when any worker's peak client backends during
   that probe (`backendPeak`, recorded since `a4abbe6`) exceed **0.8 of the pool (240)**. The ladder stops at
   the first step over the cap. That step and any above it are not run and not candidates. The plateau rule
   picks among the steps below it, unchanged otherwise. Applied to every workload at every level.
4. **Measured runs are checked as well**, because slot use can grow after the probe (point 2). If any worker's
   peak in a measured run exceeds 240, the cell is re-measured at the next lower step, and that step becomes the
   plateau. Only one step down; if that run is also over the cap, the cell is reported as a gap. This is a
   rule about which N is measured. No run is voided on any other ground.
5. **Why 0.8.** It leaves 60 slots for the harness's counters, Citus's maintenance connections, and slot use that
   keeps growing past what a probe sees. It was fixed in the sealed draft, before any backendPeak value was read.
6. **Cells measured before backendPeak existed** (revised after the seal, point 9).
   - **Refusals.** A cell whose measured or diagnostic run window holds any "too many clients" refusal in a
     node's Postgres log counts as over the cap, since a refusal means all 300 slots were taken. It is
     re-measured one step down under point 4, with no check run first.
   - **The check run.** A cell measured at 66 clients or more, with no slot record (no backendPeak) and no
     refusal, gets one full-length check run: 120 s warm-up and 300 s measured, at its plateau N, with
     backendPeak recorded, and the diagnostic run of amendment 11, point 7. If the check run is over the cap
     (point 4), or logs any refusal in its measured or diagnostic window, the cell is re-measured one step down
     under point 4. Otherwise the cell's original runs stand, and the check run is kept as a record, not as
     calibration data.
   - **Below 66 clients** a cell with no slot record stands. At native, no measured, diagnostic or probe run at
     33 clients or fewer exceeded 77 client backends.
   - **The logs.** The Postgres logs of the 2 ms and native sessions exist (the containers' Docker logs, from
     2026-12-22 00:20 UTC). Those of the 0.5 ms session do not: its containers were recreated before the
     2 ms session. From the re-measure session on, each session saves every container's log into its own
     directory (an operational change, committed before that session).
   - **What it selects.**
     - At 2 ms, scan-32 at 129 has refusals in every measured rep and in its diagnostic run, so it is
       re-measured at 66. scan-64 at 66 has no refusals and no slot record, so it gets a check run.
     - At 0.5 ms, scan-64 at 129 has no slot record and no logs, so it gets a check run. Every other 0.5 ms
       cell ran at 9 to 33 clients.
     - At native, scan-64 at 129 is over the cap by point 4 (peaks 252, 303, 304), so it is re-measured at 66.
     - No other cell at any level is selected.
7. **Gaps, scan-32 and the minimum subset.** scan-32 at 2 ms is in the pre-registered minimum subset. Section
   6 begins the subset with calibration (P4.0c), and amendment 9, point 2 fixes P4.0c as all 14 workloads at
   every RTT. If scan-32 at 2 ms is still over the cap at 66 clients, it is reported as a gap: no lower step is
   tried, and P4.0c is fitted from the cells that remain. At 2 ms that means scan at 4, 8, 16 and 64 shards for
   c_shard and c_stmt_scan. The gap, and the fit with and without the 2 ms scan series, are reported. The same
   applies to any other cell that ends as a gap under point 4. The subset's banking runs, at 0.5 ms, are
   unchanged.
8. **Superseded records.** A re-measured cell's earlier runs are kept and labelled superseded, for that cell
   only. The rest of their session stands.
9. **Revision of point 6 after the seal.** The sealed point 6 said that applying the rule at 0.5 and 2 ms needs
   probe-only reruns with backendPeak (about 5.6 VM hours). It was revised after the seal, and after the 2 ms
   and native logs and the native backendPeak values had been read, for two reasons:
   - **probes miss what the rule must catch.** Slot use grows during a measured run beyond what a 60 s probe
     sees: scan-32 at 2 ms showed no refusals in its probe, and native scan-64's probe peaked at 176 against
     304 in its measured runs. A probe-only rerun cannot decide point 4.
   - **the 0.5 ms logs are gone**, so refusals cannot be checked there.

   The revision replaces the probe reruns with full-length check runs and adds the refusal criterion. The
   threshold (240) and point 4 are unchanged. The revised text was sealed before any run under it: its
   SHA-256 is recorded in a commit made before the re-measure session.
10. **Considered and not proposed: a worst-case bound instead of a measurement.** One could cap the ladder where
    a computed maximum would exceed 240. The maximum is clients/3 per entry worker, plus, per client, up to
    min(that worker's shards, citus.max_adaptive_executor_pool_size = 16) connections from each entry worker,
    itself included when local execution is off. That gives caps of: scan-4 66, scan-8 66, scan-16 33,
    scan-32 18, scan-64 9. It is far from what was observed: scan-4 at 129 clients has a bound of 301 and peaked
    at 142 at native. It would also move scan-64 from 129 to 9 clients at 0.5 ms.
11. **Cost.** The re-measure session: two re-measures (about 25 min each), two check runs (about 12 min each)
    and any re-measure a check triggers (about 25 min each). About 1.5 to 2.5 VM hours.

### Amendment 14 (2026-12-23): c_stmt_scan in P1's entry-node term; c_bg is a nuisance term

**Timing.** Before any fit and before any validation run. Decided after the P4.0c fitting procedure
(`docs/p4.0c-fit-procedure.md`, commit `bd32d67`) flagged the gap below, and before the fitting script existed.
**No fitted value had been computed or read, and no CPU value of any run the fit uses had been read.**
- **Calibration data seen by then:** the final 0.5 ms, 2 ms and native sessions and the amendment 13 re-measure
  sessions, through these records only:
  - throughput, failed transactions and errors;
  - the count checks, and the model's and the driver's counts per transaction;
  - entry shares;
  - RTT records;
  - backendPeak, refusals in the container logs, swap, systemd reloads and container restarts.
- **CPU figures quoted earlier in this plan** come only from runs the fit does not use: the smoke run (amendment
  9, point 4), the void and superseded 0.5 ms sessions (amendments 10 and 11), and the native scan-64 probe's
  backend counts (amendment 13), which are connection counts, not CPU.

1. **The gap.** Section 1a lists c_stmt_scan, the fixed cost of an unrouted statement, from item 2's fit over the
   shard count. Its formula for D_n has no term for it. A cost that is fitted and then not used would underprice
   every statement with a multi-shard step. Leaving it out of the fit would instead push that cost into c_plan
   and c_shard.
2. **The change.** D_n's entry term becomes
   `statements_entry(n) * c_plan + unrouted_statements_entry(n) * c_stmt_scan`,
   so that
   `D_n = sum_kinds touches_n,kind * c_kind + statements_entry(n) * c_plan + unrouted_statements_entry(n) * c_stmt_scan + P2PC * participants_n * c_2pc(RTT)`.
   unrouted_statements_entry(n) is the model's unrouted read and unrouted write statements per transaction that
   enter through node n. The model already reports it, with no code change (`TouchProfile` `entry_statements`, by
   kind and node). For example, banking by account has 0.0067 per worker, and banking by customer and both TPC-C
   layouts have 0. Repartition statements are reported separately by the model and are not changed here.
3. **c_bg.** The fit has a background term, c_bg (CPU-seconds per second of the measured window, per worker). It
   separates CPU that does not scale with the operations from the per-operation costs. It is fitted as a nuisance
   term, reported, and **not part of D_n**.
4. **Nothing else changes.** The fit is unchanged: section 1a, amendment 12's c_2pc(RTT) = a + b * RTT, and the
   procedure in `docs/p4.0c-fit-procedure.md`. That procedure now cites this amendment for c_stmt_scan's place in
   P1.

### Amendment 15 (2026-12-23): the 0.5 ms session's RTT is one check per cell

**Timing.** Decided before the P4.0c fit ran. It was recorded in the fitting procedure in commit `cc36414`, before
the fitting script was committed (`4b8548a`), and before any fitted value was computed or any CPU value of a fitted
run was read. The fit then ran once with it (output committed in `19a63bd`). This amendment puts it in the plan.

1. **What amendment 12, point 4 assumed.** It says the 0.5 ms redo (`rtt0.5-20261218T205523Z`) "predates the
   after-run record, so its runs use their pre-run median only". The redo has no per-run RTT record of either
   kind. Its runs have no `rttChecks`.
2. **What there is.** Before each cell's first repetition the harness verified the cluster, including a median
   ping over the six pairs. That check is kept as the cell's `environment.json` (`ping`) and in
   `measured/harness.log`: 14 checks, one per cell.
3. **The rule.** For the redo, RTT_r is the median over the six pairs of that cell's check, the same value for all
   three repetitions of the cell. Every other run, the 0.5 ms scan-64 re-measure included, keeps amendment 12's
   rule (the mean of its own pre-run and post-run medians).
4. **Effect.** The redo's per-cell values range from 0.493 to 0.515 ms. Within a cell, the variation between
   repetitions that a per-run record would have shown is not available. The c_2pc slope b is fitted across the
   three levels, about 0.02, 0.5 and 2 ms apart, so this affects it far less than the level differences do.

### Amendment 16 (2026-12-24): the one refit of section 4.3, from fixed-rate runs and measured background

**Timing.** Before any run under it and before any validation run (none has started). Written after the first
P4.0c fit (`19a63bd`) and after a post-fit exploratory look at the existing runs. Point 10 lists everything seen.
This is the single refit section 4.3 allows. It uses microbenchmarks only, and P4.0c (parameters and predicted
ranking table) is repeated from it before the first validation run.

1. **Why.** The first fit's background term, c_bg = 0.463 CPU-seconds per second per worker, cannot be physical:
   - workers ran at 0.12 to 0.13 CPU-seconds per second in ref-write at 2 ms, and at 0.20 on twopc-1x2's statement-only
     workers;
   - the coordinator, which does no query work in mode (b), used 0.041 to 0.044 in every workload but ref-write.

   With the workers near saturation in most cells, the intercept absorbed saturation, not background, and pushed
   c_ref_write to 0. **The first fit stays committed and is reported alongside the refit, always.**
2. **What changes, and what does not.**
   - **Replaced:** amendment 9, point 3 (P1 fitted from closed-loop runs only) and amendment 12, point 4 (one set of
     costs shared across the levels, with c_2pc = a + b * RTT).
   - **Unchanged:**
     - section 1a's D_n with amendment 14's c_stmt_scan term;
     - section 1a's X = min_n cores_n / D_n;
     - the procedure's regressors and their sources (`docs/p4.0c-fit-procedure.md`, section 2: the model's
       per-transaction counts, and the driver's observed entry counts for E_n, F_n and Q_n);
     - non-uniform runs kept and listed;
     - ref-join reported, not fitted.
3. **New data, at each RTT level** (native, 0.5 ms, 2 ms), with local execution on, unnamed statements, mode (b),
   120 s warm-up and 300 s measured, and 3 repetitions. No probes and no diagnostic runs.
   - **Near-idle windows:** point-read, open loop, 3 clients, 3 tx/s.
   - **Fixed-rate runs:** each of the 13 fitted workloads (all but ref-join) at two offered rates,
     r25 = round(0.25 X) and r60 = round(0.60 X) tx/s.
     - X is the mean committed tx/s of the cell's three measured runs among the P4.0c cells (procedure, section 1).
     - The client count is that cell's N.
     - The rates are fixed in `bench/calibration/rates.json`, committed before any run.
4. **Open loop before the redesign, below saturation only.**
   - **Why it is allowed:** each client follows its own Poisson schedule at r / N and enters through worker i mod 3
     (N is a multiple of 3), so the offered entry shares are 1/3 by construction. Amendment 4's redesign concerns
     loads where clients fall behind their schedule, which these runs are chosen to avoid.
   - **Rejection:** a run is rejected when its achieved rate (committed transactions per second in the measured
     window) is under 95% of its offered rate. The offered rate is the arrivals its schedule placed in the window,
     the driver's `offeredPerSecond`.
   - **Other checks:** every run must also pass the procedure's checks (count check, no failed transaction, no
     counter error, a valid CPU sampler, not emulated, local execution on, a 300 s window).
   - **Fail fast:** a session stops at its first rejected run or failed check. Nothing from a rejected run is
     fitted.
5. **Background is measured and subtracted, not fitted.**
   - b_n,L, for worker n at level L, is the mean over the three near-idle repetitions of n's CPU-seconds over the
     window, divided by the window's seconds. The coordinator's is recorded the same way.
   - It includes the harness's CPU sampler, which every run has, and the work of 3 point reads per second, which is
     not removed.
   - Every row used below, fitted or reported, has b_n,L × window seconds subtracted from its CPU-seconds.
   - b is not part of D_n (amendment 14, point 3).
6. **The fit, per level.**
   - **Rows:** for each level separately, non-negative least squares over the fixed-rate rows of that level only:
     13 workloads, 2 rates, 3 repetitions and 3 workers, so 234 rows.
   - **Costs:** c_read, c_write, c_shard, c_stmt_scan, c_ref_read, c_ref_write, c_plan, and c_2pc (CPU per 2PC
     participant). There is no background term and no RTT product.
   - **Bootstrap:** 10,000 resamples, seed 1, over repetitions within each workload and rate.
   - **What it gives:** one parameter set per level.
   - **Predictions at a level:** they use that level's set. At native, the primary prediction (amendment 12, point
     5) uses the native set. The secondary prediction at each validation run's own RTT has no RTT covariate left to
     use, so it is dropped. Each native run's RTT is still recorded and reported.
7. **The closed-loop calibration runs** (the 39 fitted cells of the first fit) are not fitted. Each one's
   background-subtracted CPU is reported against the refit's prediction for it, with residuals and ratios by
   workload and level.
8. **Adequacy, fixed now.**
   - **Measure:** for each workload at each level, over its fixed-rate rows, sum |y − ŷ| / sum y must be at most
     0.20, where y is the background-subtracted CPU-seconds and ŷ the refit's value.
   - **The test:** all 39 workload-level pairs must pass. Every pair's value is reported.
   - **If any fails:** there is no second refit. The failing pairs and their values are reported, and P1's
     parameters are frozen at this refit, with the failure reported alongside them and the first fit.
9. **The fitting script** implements this amendment and is committed before it is run on the new data. Section 4.3's
   ranking-table rule and the freeze after the first validation run are unchanged.
10. **What had been seen before this was written:**
    - **From the first fit (`19a63bd`):** every fitted value and interval; the residual summaries by level, workload
      and worker; the 2PC rows' residuals; the local-versus-remote comparison; ref-join; the coordinator's CPU per
      transaction; the native median RTT (0.0203 ms); and the non-uniform list.
    - **From the post-fit exploratory look:** CPU-ms per transaction per worker against client count, throughput
      and worker utilisation, for every probe and measured run of the fitted sessions, and the coordinator's
      CPU-seconds per second in the measured runs. That look found:
      - CPU per transaction roughly constant up to the plateau within a level;
      - rising past saturation, by 15 to 30% for single-shard workloads and 5 to 7 times for the 4- to 32-shard
        scans;
      - falling with clients for scan-64;
      - higher at 0.5 and 2 ms than at native for the point workloads (point-read 0.52, 0.62 and 0.61 ms);
      - the background bounds of point 1.
    - **Not yet seen:** no run of the new kind has been made.
11. **Cost.** At each level: the near-idle windows (3 × 7 min), 78 fixed-rate runs (7 min each) and setup, about
    10 VM hours. About 30 VM hours for the three levels, run one level per session.

### Amendment 17 (2026-12-26): a step rejected by the rate check is reported, not fitted, and the session goes on

**Timing.** After the 0.5 ms amendment 16 session (`rtt0.5-20261223T224045Z`, complete) and after the 2 ms
session (`rtt2-20261225T121500Z`) stopped at its seventh step. Before any refit, before the native session, and
before the 2 ms session is resumed. Point 7 lists everything seen. **No CPU value of any amendment 16 run had been
read.** Numbered 17: no amendment 17 existed.

1. **The rejection rule (replaces amendment 16, point 4's "fail fast" for the rate check only).**
   - A step is rejected when any of its runs has an achieved rate under 95% of its offered rate (amendment 16,
     point 4).
   - A rejected step is not rerun and not replaced. All its runs are kept, reported (offered and achieved rates,
     latency, backlog) and not fitted.
   - The session continues with the next step.
2. **Any other failed check still stops the session**: the procedure's checks (count check, failed transactions,
   counter errors, the CPU sampler, emulation, local execution, the 300 s window), a harness exit other than 0, or a
   cluster that does not verify.
3. **The fit (amendment 16, point 6) uses the remaining steps.**
   - At each level the rows are the remaining fixed-rate steps' rows: 9 fewer per rejected step (3 repetitions, 3
     workers). The bootstrap resamples repetitions within each remaining workload and rate.
   - A cost whose regressor is zero in every remaining row at a level is not estimated at that level. It is
     reported as missing, not as 0. Any prediction at that level that needs it is reported as missing.
   - If a level's near-idle step is rejected, that level has no measured background. It is not fitted, and all its
     workload pairs are gaps (point 4).
4. **Adequacy (amendment 16, point 8).**
   - For each workload and level, the measure uses the workload's remaining rows at that level (one rate, if the
     other was rejected).
   - A workload with both rates rejected at a level is a **gap**. It is reported and does not count as a pass.
     Amendment 16's test (all 39 pairs pass) therefore fails when there is a gap, and point 8's consequence applies:
     no second refit; P1 is frozen at the refit, with the failing pairs and gaps reported.
5. **All levels.** This applies at native, 0.5 ms and 2 ms. The 0.5 ms session had no rejected step.
6. **The 2 ms session resumes**, in the same session directory, from the step after scan-4 at r60 (step 8, scan-8
   at r25).
   - Steps 1 to 6 (near-idle, point-read and point-write at both rates, scan-4 at r25) are kept. Step 7 (scan-4 at
     r60 = 941 tx/s) is rejected under point 1.
   - The VM was stopped in between, so the resumed steps run on a cluster brought up and verified again. The 2 ms
     background is the near-idle windows from before the restart. That difference is recorded, not corrected.
7. **What had been seen before this was written** (beyond amendment 16, point 10):
   - **0.5 ms session:** all 27 steps' offered and achieved rates (achieved / offered 1.0 in all 81 runs; offered
     0.956 to 1.003 of the target rate), entry-share uniformity (the near-idle runs not uniform, maximum deviation
     0.020; every fixed-rate run uniform), the session's saturation flags (none set; derived from CPU, not a CPU
     value), slot peaks (at most 104 of 240, no refusals) and the container logs (reload notices only).
   - **2 ms session, steps 1 to 7:**
     - offered and achieved rates: steps 1 to 6 at achieved / offered 1.0;
     - step 7 at 680.4, 558.6 and 646.9 tx/s achieved of 942.0 offered (0.72, 0.59, 0.69);
     - latency from the intended start: scan-4 at r25 p50 11.2 to 11.4 ms, p99 31.7 to 33.9 ms; at r60 p50
       13.8, 40.1 and 28.0 s, p99 120, 169 and 140 s;
     - backlog: 78,489, 115,018 and 88,542 arrivals not started in the window at r60, none at r25;
     - RTT: 2.03 to 2.15 ms before and after the scan-4 runs, with one netem retune before step 7
       (coordinator-worker1 at 2.21 ms);
     - no failed transactions, retries or errors; slot peaks at most 40 of 240, no refusals; container logs with
       reload notices only.
   - **Closed-loop throughputs** already seen before amendment 16, which suggest a slower mode for the scans at
     2 ms: scan-4 1585 tx/s at 18 clients and 727 at 33, and scan-8 712 at 9 and 192 at 18.
8. **Cost.** The rest of the 2 ms session (20 steps, about 8 VM hours) and the native session (about 10 VM hours).
   A rejected step costs the same as an accepted one.

### Amendment 18 (2026-12-27): the planned points, s*, repartition joins and ties for the predicted ranking table

**Timing.** After the frozen refit (`docs/p4.0c/refit-20261226T181259Z`, commit `2205512`: adequacy not passed,
11 of 39 pairs fail, 0 gaps, P1 frozen at it) and before the predicted ranking table and any validation run. No
validation run has been made. Seen by then: the refit's parameters, background, adequacy values and closed-loop
comparison, and the model's Phase 3 outputs in `examples/cost/README.md`. No model output for banking or TPC-C had
been computed for this amendment.

1. **Banking points.** At every rank offset in {0, 1, 8, 13, 21}, `s` takes section 1.1's full grid: 0.9, 1.0, 1.1,
   1.2, 1.25, 1.3, 1.35, 1.4, 1.5. This replaces section 1.1's "`s` at the points above around each offset's s*",
   which named no values and gave none for offset 13, where no crossover is predicted.
2. **RTTs.**
   - The minimum subset's `s` values at offset 0 (1.0, 1.2, 1.25, 1.3, 1.4) run at native, 0.5 and 2 ms.
   - Every other banking point and every TPC-C point runs at 0.5 ms only.
   - Section 1.1's "unless time allows" is withdrawn. No point is added later (section 4.3).
3. **s\*.**
   - For each predictor, offset and RTT, s\* is where the predicted difference between the layouts changes sign:
     X_A - X_C for P1, L_C - L_A for P0 (M4 bottleneck load). It is found by linear interpolation between
     adjacent points of point 1's grid, the same grid as the measured s\*_m (section 4.1).
   - With no sign change on [0.9, 1.5], the table records "none in [0.9, 1.5]". With more than one, all are listed,
     and the lowest is the one H3 uses.
   - Phase 3's s\* (1.277 at offset 0, from a coarser grid) is reported beside the table's values, not replaced by
     them.
   - **H3's Spearman** (section 4.2) uses only those of offsets 0, 1, 8 and 21 that have both a predicted and a
     measured s\*, and reports how many there are. With fewer than 3 it is inconclusive.
   - **Offset 13.** If P1 predicts a crossover there, the predicted and measured values are reported and not
     scored.
4. **Repartition joins.**
   - P1 has no calibrated cost for a repartition join, so it prices stock_level's join under S as the model does:
     excluded, cost 0.
   - Every TPC-C S row of the table carries the flag "repartition join unpriced", and H4's report states it as a
     threat that favours S.
   - As a diagnostic, not scored, the table also gives S's X with the join priced as an unrouted read of every
     shard of both joined tables: c_shard per shard on the shard's node, plus one c_stmt_scan at the entry node.
5. **Mode (a).** The mode (a) sensitivity runs get no P1 prediction, since the coordinator's costs were not
   calibrated (every calibration run is mode (b)). They are reported as measured, with P0's prediction listed.
6. **Ties.** A predictor whose two layouts differ by less than 1e-9 relative names no winner at that point, and
   that point is left out of its count.
7. **Run time.** Point 1 adds 16 banking points to section 1.5's plan (4 offsets x 9 `s` = 36, against 4 x 5 =
   20). At section 1.5's rates (2 layouts x 5 repetitions x 7 min per point, plus a load and saturation probes),
   that is about 23 hours more at 0.5 ms.
8. **Nothing else changes**: the hypotheses, the thresholds, the frozen parameters, the minimum subset (section 6)
   and the deferred third layouts (section 7.1).

### Amendment 19 (2026-12-29): the count tolerance's variance is the bound k m - m^2

**Timing.** After the predicted ranking table (`docs/p4.0c/ranking-20261227T233516Z`, commit `1c8ff52`) and the
validation harness (commit `7f21520`), before any validation run on the VM. It rests on the local emulated dry run
of the minimum subset (s = 1.25, sizes divided by 100): counts only, no measured value of it is a result. No
validation data had been seen.

1. **What happened.** Both layouts deployed and loaded with exact row counts. The first probe (C, 3 clients) then
   failed the single-shard statement check: 20,448 measured against the model's 20,701 +- 7.6. The driver's own
   template counts give exactly 20,448 (167 overviews x 3 + 3,995 histories x 1 + 3,988 transfers x 4). The gap
   is the random template mix: 3,988 transfers were drawn against 4,075 expected. Amendment 3, point 3 sets the
   variance to 0 for statement counts and to r m - m^2 for touches, which is exact only when every transaction
   has one statement. That held for every calibration workload but not for banking, whose templates differ in
   statement count, so nearly every banking run would fail by chance.
2. **The rule.** For every count check of amendment 3, point 3, the per-transaction variance is
   **v = k m - m^2**, with m the model's count per transaction and k the most one transaction can add (the k of
   C k). This is the largest variance a count in [0, k] with mean m can have (the Bhatia-Davis bound), so it
   also bounds a template mix. The tolerance stays |measured - N m| <= C k + 4 sqrt(N v).
   - **k is a maximum over the workload's templates.** The model's touch profile (`driver touches`) now lists
     each template's own counts. Amendment 3's k (a transaction's touches of that kind, its statements, or 1 for
     2PC) was computed from the mix's means, which is the maximum only when there is one template.
   - **On a node**, k is the transaction's unrouted touches there plus all its routed and reference touches
     (which could all land on that node), not its touches on every node. So a certain per-node count, such as a
     scan's, has m = k and v = 0.
3. **It equals amendment 3, point 3 in every case that covers**: p (1 - p) for 2PC (k = 1), r m - m^2 for a
   single-statement touch (k = r), and 0 for a certain count (m = k). Applied to the dry run's check, the bound
   is 3.71 per transaction against a true 2.21, a tolerance of about 708 against the observed 253.
4. **Calibration is unchanged.** Recomputed over every count check of every VM calibration session
   (`bench-runs/vm/calibration/*`), no check changes from pass to fail or back. In the three sessions of the
   frozen refit no tolerance changes at all. Elsewhere the only narrower ones are the scans' per-node read
   touches (point 2, on a node), which are checked only with local execution off. The refit, its adequacy and
   the ranking table stand.
5. **Nothing else changes**: the checks, C k, the factor 4, the hypotheses and thresholds.

### Amendment 20 (2026-12-29): no client cap for banking; the choices the minimum subset's harness makes

**Timing.** Same as amendment 19: after the ranking table and the harness, before any validation run on the VM.
No validation data had been seen: the only banking runs are amendment 19's local emulated dry run, which stopped at
its first probe and measures nothing.

1. **Amendment 11, point 8's client cap does not apply to banking, in either layout.** Both layouts run the full
   probe ladder (9, 18, 33, 66, 129), with the plateau rule (amendment 9, point 1: the smallest N within 3% of the
   largest probe throughput) and amendment 13's 240-backend cap, unchanged. "No workload runs past its own probed
   plateau" still holds. **Reason.** The cap was set from the scan workloads, where every transaction is one
   multi-shard statement and the collapse came from the connections those statements open once a worker
   saturates. In banking the only multi-shard statement is A's overview read of accounts by customer, in the
   overview template of weight 2 in 100: about one multi-shard statement per 50 transactions, and none under C.
   The single-shard calibration workloads did not collapse (point-read: 4,146 at 18 clients, 3,195 at 129). Read
   per layout, the cap would hold A at 9 clients while C ran at its own plateau, which biases the comparison
   towards C. Read as 9 for both, it could leave both below saturation, and H1 compares saturated throughputs.
   The plateau rule and the slot cap guard against the collapse the cap was for. **TPC-C is not decided here**:
   its cap is set by an amendment before its runs.
2. **The minimum subset's harness, as built (commits `7f21520` and this amendment's)**, where the plan says
   nothing:
   - **Probe windows**: 30 s warm-up + 60 s measured per step, as in calibration (amendment 9).
   - **Diagnostic runs**: one per layout per point, at its plateau N, 30 s + 60 s, local execution off, where the
     per-node counts are checked (amendment 11, point 7, which defined them for calibration). They are not used
     for throughput or for H1.
   - **One database, two schemas** (`val_c`, `val_a`) instead of section 1.4's separate databases. Each layout's
     tables are distributed in their own colocation groups, so the layouts share no shard.
   - **s\*_m's interval**: the 2.5 and 97.5 percentiles of the crossing over the bootstrap resamples that have
     one; the share of resamples with a crossing is reported beside it.
   - **H3 on the minimum subset** is computed and printed as provisional, not scored: its grid (1.0 to 1.4) is
     narrower than H3's [0.9, 1.5]. The full matrix decides.
   - **Driver CPU above 50% of its cores** (section 2.6) stops the session: this VM has no cores to add (amendment
     6, point 4), and a further amendment then decides.
   - **Hot keys** (`citus_stat_tenants`, section 2.6's table) are recorded and reported, not compared with the
     model's distribution and not scored.
3. **Saturation reported beside each point**, not judged:
   - **Plateau at the top step**: a layout whose plateau is the highest step it ran (129, or the last below the
     slot cap). The plateau rule then means the step below was more than 3% lower, so throughput was still
     rising.
   - **Bottleneck not saturated**: a layout whose predicted bottleneck node (P1's, and P0's where it differs) is
     not saturated (section 2.6: mean CPU over the measured window above 85% of its cores) in a measured run. Its
     mean CPU is reported beside it.
4. **Nothing else changes**: the points, repetitions, windows, interleaving, hypotheses and thresholds.
