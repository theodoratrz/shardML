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
