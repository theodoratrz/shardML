### Amendment 13 (DRAFT, not committed): a connection-slot cap on the probe ladder

**Timing.** Before any fit and before any validation run. It rests on the 2 ms calibration session
(`bench-runs/calibration/rtt2-20261222T004726Z`, commit `779264d`). The native session
(`rtt0-20261222T115906Z`, commit `a4abbe6`) was running when this draft was written. Its `backendPeak`
records exist, but no backendPeak value from any session was read before the threshold below was fixed.

1. **What happened.** At 2 ms, scan-32's probe throughput rose at every step (55, 64, 74, 77, 85 tx/s at 9 to
   129 clients). So the plateau rule (amendment 9, point 1) chose 129, the top step. The 129-client probe itself
   logged no refused connection. During the measured runs at 129 clients, worker3 refused 9,672 connections
   ("sorry, too many clients already", max_connections 300), with a few on worker1 and worker2. Every measured
   rep and the diagnostic run failed because the harness's CPU counter could not connect to worker3. The
   transactions did not fail (0 failed, 0 connection errors), since Citus treats its extra parallel connections as
   optional. Measured throughput was 51.9 tx/s against the probe's 84.9, so the limit also throttled the runs.
   scan-64's 129-client probe at 2 ms hit the same limit: worker2 and worker3 refused connections during it.
   Its plateau was 66, and its measured runs at 66 were clean.
2. **Why only at 2 ms.** Citus's adaptive executor opens extra connections to a worker when its tasks wait.
   At 2 ms each scan holds its connections longer, so the same client count takes more slots than at 0.5 ms.
   There, scan-32's plateau was 9 and scan-64 ran cleanly at 129. Slot use also grew after the probe: the 60 s
   probe at 129 showed no refusals, and the 120 s warm-up that followed did.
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
   keeps growing past what a probe sees. It is fixed here, before any backendPeak value has been read.
6. **What it does to earlier cells.**
   - **0.5 ms:** not decidable from the records. No run before `a4abbe6` recorded backend counts, the session's
     container logs are gone (the cluster was recreated), and every counter read succeeded. scan-64 (plateau
     129) is the most likely cell to be over the cap. Applying the rule needs a probe-only rerun at 0.5 ms with
     backendPeak (14 workloads x 5 steps x about 2.4 min: about 2.8 VM hours), then a re-measured run for any
     cell whose plateau changes (about 25 min each, with its diagnostic run).
   - **2 ms:** the same probe-only rerun (about 2.8 VM hours). scan-64's 129-client step is certainly over the
     cap, since refusals mean all 300 slots were taken. Without it, its plateau is chosen from 9 to 66
     (26.8, 44.6, 55.1, 60.9 tx/s), which gives **66, unchanged**, provided the 66-client probe stays under
     240. scan-32's 129-client step may or may not be over the cap in its probe (point 1). If it isn't, point 4
     catches it in the measured run and moves it to 66.
   - **Native:** decided from this session's own backendPeak records, by the same rule, before any fit.
7. **Considered and not proposed: a worst-case bound instead of a measurement.** One could cap the ladder where
   a computed maximum would exceed 240. The maximum is clients/3 per entry worker, plus, per client, up to
   min(that worker's shards, citus.max_adaptive_executor_pool_size = 16) connections from each entry worker,
   itself included when local execution is off. That gives caps of: scan-4 66, scan-8 66, scan-16 33,
   scan-32 18, scan-64 9; the other workloads are uncapped (at most 172 at 129 clients). It needs no rerun of
   the probes, but it is far from what was observed. scan-4 at 129 clients has a bound of 301, yet ran cleanly at
   every level. It would also move scan-64's plateau from 129 to 9 at 0.5 ms, where it ran cleanly, and from 66
   to 9 at 2 ms, which would mean re-measuring both.
8. **Cost.** About 5.6 VM hours of probes (0.5 and 2 ms), plus about 25 min per changed cell. Around £2 of
   trial credit on top of the native session.
