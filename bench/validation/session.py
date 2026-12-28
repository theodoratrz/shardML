#!/usr/bin/env python3
"""The minimum subset's closed-loop session (plan section 6, P4.7; sections 1.2 to 1.4; amendments 9, 11, 13, 18).

    python3 bench/validation/session.py --rtt 0.5

Banking C (by customer) vs A (by account), rank offset 0, s in 1.0, 1.2, 1.25, 1.3, 1.4, mode (b), local
execution on and unnamed statements (amendment 11), 3 repetitions of 120 s warm-up + 300 s measured. Per point:
  0. the distribution check (plan 2.3; `driver verify-distributions`, no cluster): a failure stops the session;
  1. deploy and load both layouts on the same cluster (bench/validation/run.sh deploy; the loader's row check,
     plan 2.5, stops the session on a mismatch);
  2. saturation probes per layout, C then A (plan 1.2, amendment 9): one run per client count in 9, 18, 33, 66,
     129, 30 s warm-up + 60 s measured, with two caps:
       - amendment 11, point 8: a layout whose statements include a multi-shard one runs at most 9 clients, or 18
         when none touches more than 4 shards (from the model's touch profile of that layout at that point);
       - amendment 13, point 3: the ladder stops at the first step whose run has a worker above 240 client
         backends (backendPeak); that step is not a candidate;
     the plateau N per layout: the smallest N within 3% of the largest probe throughput;
  3. the measured runs, interleaved C, A, A, C, C, A (plan 1.3), each layout at its plateau N; a layout with a
     measured run above 240 backends is measured again, 3 runs, one step down (amendment 13, point 4); if that is
     over too, the layout's point is a gap;
  4. one diagnostic run per layout (amendment 11, point 7): at its N, 30 s + 60 s, local execution off, where the
     per-node counts are checked; it is not used for throughput.
Every run is checked: the procedure's checks (bench/calibration/fit.run_checks: count check, no failed transaction,
no counter error, a valid CPU sampler, not emulated, the planned local execution, the full window) and the driver's
CPU (plan 2.6: above 50% of its cores fails, since amendment 6, point 4 leaves no cores to add). The first failed
check stops the session (fail fast; DONE says STOPPED); a cluster that does not verify after one netem retune
aborts it (ABORTED). The saturation flags (amendment 4) and entry-share uniformity are recorded, not judged here.

Records go under bench-runs/validation/min-rtt<R>-<stamp>/: inputs/, point-s<S>/ (deploy, probes, measured,
diagnostic), plan.json, progress.log, DONE, and on the VM docker-logs/ and systemd-reloads.log
(bench/calibration/session.py's session records). The cluster is left up; whoever started the session stops the VM.

    python3 bench/validation/session.py --rtt 0.5 --local --points 1.25 --scale 100 --steps 3,6 \\
        --warmup 5 --duration 20 --probe-warmup 3 --probe-duration 10

--local runs on the emulated local cluster (bench/up.sh): counts only, nothing measured is a result; the CPU and
emulation checks are skipped and the model's sizes are divided by --scale.
"""
import argparse
import datetime
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "bench" / "calibration"))
import importlib.util  # noqa: E402
import fit  # noqa: E402  (the procedure's per-run checks)

# bench/calibration/session.py (plateau, refusal, session records), under its own name: this file is session.py too
_spec = importlib.util.spec_from_file_location("calibration_session", ROOT / "bench" / "calibration" / "session.py")
cal = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cal)

RUN = HERE / "run.sh"
CLUSTER = ROOT / "bench" / "phase4" / "cluster.py"
EXAMPLES = ROOT / "examples" / "cost"
INPUT_FILES = ("banking.workload", "banking.msql", "banking-by-customer.shardml", "banking-by-account.shardml")
POINTS = (1.0, 1.2, 1.25, 1.3, 1.4)
STEPS = (9, 18, 33, 66, 129)
ORDER = ("C", "A", "A", "C", "C", "A")  # plan 1.3, three repetitions per layout
SLOT_CAP = 240  # amendment 13, point 3: 0.8 of max_connections 300
WITHIN = cal.WITHIN


class Stopped(Exception):
    """A failed check: the session stops."""


def interleave(reps):
    """The measured runs' order and repetition numbers (plan 1.3: C, A, A, C, C, A, ...).

    >>> interleave(3)
    [('C', 1), ('A', 1), ('A', 2), ('C', 2), ('C', 3), ('A', 3)]
    >>> interleave(5)[6:]
    [('A', 4), ('C', 4), ('C', 5), ('A', 5)]
    """
    seq, count = [], {"C": 0, "A": 0}
    pattern = ("C", "A", "A", "C")
    i = 0
    while count["C"] < reps or count["A"] < reps:
        layout = pattern[i % 4]
        i += 1
        if count[layout] < reps:
            count[layout] += 1
            seq.append((layout, count[layout]))
    return seq


def client_cap(profile):
    """Amendment 11, point 8 for one layout at one point, from its model touch profile: None (no multi-shard
    statement), 18 (none touches more than 4 shards) or 9.

    >>> t = {k: {"w1": 0, "w2": 0, "w3": 0} for k in ("unrouted_read", "unrouted_write")}
    >>> client_cap({"statements": {"unrouted_read": 0, "unrouted_write": 0}, "touches": t})
    >>> t["unrouted_read"] = {"w1": 0.22, "w2": 0.22, "w3": 0.2}
    >>> client_cap({"statements": {"unrouted_read": 0.02, "unrouted_write": 0}, "touches": t})
    9
    >>> t["unrouted_read"] = {"w1": 0.04, "w2": 0.04, "w3": 0.0}
    >>> client_cap({"statements": {"unrouted_read": 0.02, "unrouted_write": 0}, "touches": t})
    18
    """
    st = profile["statements"]["unrouted_read"] + profile["statements"]["unrouted_write"]
    if st <= 0:
        return None
    t = profile["touches"]
    shards = sum(t[k][n] for k in ("unrouted_read", "unrouted_write") for n in t[k]) / st
    return 18 if shards <= 4 + 1e-9 else 9


def ladder(steps, cap):
    """The probe steps at or below the cap.

    >>> ladder((9, 18, 33, 66, 129), 9), ladder((9, 18, 33, 66, 129), None)
    ([9], [9, 18, 33, 66, 129])
    """
    return [n for n in steps if cap is None or n <= cap]


def worker_peak(manifest):
    """The largest worker's peak client backends in a run (backendPeak), or None when not recorded.

    >>> worker_peak({"backendPeak": {"peak": {"coordinator": 300, "worker1": 20, "worker2": 41, "worker3": 7}}})
    41
    >>> worker_peak({}) is None
    True
    """
    peak = (manifest.get("backendPeak") or {}).get("peak")
    if not peak:
        return None
    return max(v for n, v in peak.items() if n.startswith("worker"))


def run_failures(manifest, counts, result, local_exec, window, local):
    """The checks one run fails (a list; empty when it passes).

    >>> on = {"counterSettings": {"citus.enable_local_execution": "on"}}
    >>> m = {"cluster": {"nodes": {"w1": on}, "emulation": {"emulated": True}}, "emulated": True,
    ...      "counters": {"before": {}, "after": {}}, "clusterCpu": {"valid": False}}
    >>> c = {"ok": True, "failed": 0, "emulated": True, "measuredSeconds": 20}
    >>> r = {"throughput": {"failed": 0}, "measuredSeconds": 20, "driverCpu": {"overLimit": True}}
    >>> run_failures(m, c, r, "on", 20, local=True)
    []
    >>> run_failures(m, c, r, "on", 20, local=False)
    ['CPU sampler not valid', 'emulated', 'driver CPU above 50% of its cores (plan 2.6)']
    """
    bad = fit.run_checks(manifest, counts, result, local_exec, window)
    if local:
        return [b for b in bad if b not in ("CPU sampler not valid", "emulated")]
    if (result.get("driverCpu") or {}).get("overLimit"):
        bad.append("driver CPU above 50% of its cores (plan 2.6)")
    return bad


def summary(rundir):
    """One run's record for plan.json."""
    d = pathlib.Path(rundir)
    if not d.is_absolute():
        d = ROOT / d
    manifest, counts, result = (json.loads((d / f).read_text()) for f in ("manifest.json", "counts.json", "result.json"))
    return manifest, counts, result, {
        "run": str(d.relative_to(ROOT)) if d.is_relative_to(ROOT) else str(d),
        "committedPerSecond": result["throughput"]["committedPerSecond"],
        "uniform": manifest["entryShares"]["uniform"],
        "maxShareDeviation": manifest["entryShares"]["maxShareDeviation"],
        "saturatedNodes": manifest["clusterCpu"].get("saturatedNodes"),
        "driverCpuMean": (result.get("driverCpu") or {}).get("mean"),
        "workerPeak": worker_peak(manifest),
    }


def scaled_inputs(dest, scale):
    """Copy the banking inputs into dest; with scale > 1 divide the model's sizes (a local counts-only run)."""
    dest.mkdir(parents=True, exist_ok=True)
    for f in INPUT_FILES:
        shutil.copy(EXAMPLES / f, dest / f)
    if scale > 1:
        w = dest / "banking.workload"
        text = w.read_text()
        for n in (10000, 1000000, 2000000):
            text = re.sub(rf"\b{n}\b", str(n // scale), text)
        w.write_text(text)


class Session:
    def __init__(self, a, base):
        self.a, self.base = a, base
        self.log_file = base / "progress.log"
        self.retunes = 0
        self.inputs = base / "inputs"
        self.cluster = "local" if a.local else "phase4"
        self.plan = {"plan": "section 6 P4.7 (closed loop); sections 1.2-1.4, 2.5, 2.6; amendments 9, 11, 13, 18",
                     "rtt": a.rtt, "offset": a.offset, "points": list(a.points), "steps": list(a.steps),
                     "within": WITHIN, "reps": a.reps, "order": [list(x) for x in interleave(a.reps)],
                     "warmup": a.warmup, "duration": a.duration, "probeWarmup": a.probe_warmup,
                     "probeDuration": a.probe_duration, "localExecution": "on", "diagnosticLocalExecution": "off",
                     "prepareThreshold": 0, "slotCap": SLOT_CAP, "cluster": self.cluster, "scale": a.scale,
                     "pointsDone": {}}

    def log(self, text):
        line = f"{datetime.datetime.now(datetime.timezone.utc):%Y-%m-%dT%H:%M:%SZ} {text}"
        print(line, flush=True)
        with self.log_file.open("a") as f:
            f.write(line + "\n")

    def save(self):
        (self.base / "plan.json").write_text(json.dumps(self.plan, indent=2) + "\n")

    def java(self):
        home = os.environ.get("JAVA_HOME")
        return str(pathlib.Path(home) / "bin" / "java") if home else "java"

    def jar(self, pattern):
        found = sorted((ROOT).glob(pattern))
        if not found:
            raise Stopped(f"no jar {pattern}; run mvn install")
        return str(found[-1])

    def harness(self, cmd, out, **env):
        """One run.sh call; returns (exit code, output). Exit 3 (the cluster does not verify) aborts."""
        e = dict(os.environ, INPUTS=str(self.inputs), CLUSTER=self.cluster, OUT=str(out),
                 **{k: str(v) for k, v in env.items()})
        out.mkdir(parents=True, exist_ok=True)
        proc = subprocess.run(["bash", str(RUN), cmd], env=e, cwd=ROOT, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True)
        with (out / "harness.log").open("a") as log:
            log.write(f"\n### {cmd} " + " ".join(f"{k}={v}" for k, v in env.items()) + "\n" + proc.stdout)
        if cal.RETUNE_MARK in proc.stdout:
            self.retunes += 1
            self.log(f"retune {self.retunes}: netem retuned before {cmd} {env}")
        if proc.returncode == cal.REFUSED:
            raise cal.Aborted(f"{cmd} {env}: {cal.refusal(proc.stdout)} (see {out / 'harness.log'})")
        return proc.returncode, proc.stdout

    def distributions(self, s):
        out = self.base / f"point-s{s}"
        out.mkdir(parents=True, exist_ok=True)
        proc = subprocess.run([self.java(), "-jar", self.jar("shardml.bench/target/*-driver.jar"),
                               "verify-distributions", "--set", f"s={s}", "--rank-offset", str(self.a.offset),
                               str(self.inputs / "banking.workload"), str(self.inputs / "banking-by-customer.shardml"),
                               str(self.inputs / "banking-by-account.shardml")],
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        (out / "distributions.txt").write_text(proc.stdout)
        if proc.returncode != 0 or "PASSED" not in proc.stdout:
            raise Stopped(f"s={s}: the distribution check (plan 2.3) failed; see {out / 'distributions.txt'}")

    def profile(self, s, layout):
        model = self.inputs / ("banking-by-customer.shardml" if layout == "C" else "banking-by-account.shardml")
        proc = subprocess.run([self.java(), "-jar", self.jar("shardml.bench/target/*-driver.jar"), "touches", "--json",
                               "--set", f"s={s}", "--rank-offset", str(self.a.offset),
                               str(self.inputs / "banking.workload"), str(model)],
                              capture_output=True, text=True)
        if proc.returncode != 0:
            raise Stopped(f"s={s} {layout}: driver touches failed")
        return json.loads(proc.stdout)

    def one_run(self, s, layout, clients, rep, warmup, duration, out, local_exec="on"):
        """One measure call, checked. Returns the run's summary; raises Stopped on a failed check."""
        what = f"s={s} {layout} clients {clients} rep {rep}" + (" (diagnostic, local execution off)" if local_exec == "off" else "")
        code, output = self.harness("measure", out, S=s, OFFSET=self.a.offset, LAYOUT=layout, CLIENTS=clients,
                                    REP=rep, WARMUP=warmup, DURATION=duration, LOCAL_EXEC=local_exec)
        found = re.findall(r"^run: (.+)$", output, re.M)
        if not found:
            raise Stopped(f"{what}: no run recorded (harness exit {code}); see {out / 'harness.log'}")
        manifest, counts, result, rec = summary(found[-1])
        bad = run_failures(manifest, counts, result, local_exec, duration, self.a.local)
        if code != 0 and not bad:
            bad = [f"harness exit {code}"]
        rec.update({"layout": layout, "clients": clients, "rep": rep, "localExecution": local_exec, "failed": bad})
        self.log(f"{what}: {rec['committedPerSecond']:.1f} tx/s, worker peak {rec['workerPeak']}, uniform "
                 f"{rec['uniform']}" + (f"; FAILED: {'; '.join(bad)}" if bad else ""))
        if bad:
            raise Stopped(f"{what}: {'; '.join(bad)}")
        return rec

    def point(self, s):
        a = self.a
        pdir = self.base / f"point-s{s}"
        rec = {"s": s, "offset": a.offset, "layouts": {}}
        self.plan["pointsDone"][str(s)] = rec
        self.distributions(s)
        code, output = self.harness("deploy", pdir / "deploy", S=s, OFFSET=a.offset, JOBS=a.jobs)
        rec["deploy"] = {"exit": code, "log": output.strip().splitlines()[-6:]}
        self.save()
        if code != 0:
            raise Stopped(f"s={s}: deploy or load failed (exit {code}); see {pdir / 'deploy' / 'harness.log'}")
        self.log(f"s={s}: deployed and loaded; " + " | ".join(l for l in output.splitlines() if " load " in l))
        for layout in ("C", "A"):
            cap = client_cap(self.profile(s, layout))
            steps = ladder(a.steps, cap)
            probes, over = {}, None
            for n in steps:
                r = self.one_run(s, layout, n, 1, a.probe_warmup, a.probe_duration, pdir / "probes" / layout)
                if r["workerPeak"] is not None and r["workerPeak"] > SLOT_CAP:
                    over = n
                    self.log(f"s={s} {layout}: probe at {n} over the slot cap ({r['workerPeak']} > {SLOT_CAP}); "
                             "the ladder stops (amendment 13, point 3)")
                    break
                probes[n] = r["committedPerSecond"]
            n = cal.plateau(probes, WITHIN)
            if n is None:
                raise Stopped(f"s={s} {layout}: no probe below the slot cap")
            rec["layouts"][layout] = {"clientCap": cap, "ladder": steps, "probes": {str(k): v for k, v in probes.items()},
                                      "overCapStep": over, "plateau": n, "measured": [], "superseded": [],
                                      "gap": False}
            self.log(f"s={s} {layout}: plateau {n} clients (cap {cap}, probes {probes})")
            self.save()
        for layout, rep in interleave(a.reps):
            L = rec["layouts"][layout]
            L["measured"].append(self.one_run(s, layout, L["plateau"], rep, a.warmup, a.duration, pdir / "measured"))
            self.save()
        for layout in ("C", "A"):
            L = rec["layouts"][layout]
            if any(r["workerPeak"] is not None and r["workerPeak"] > SLOT_CAP for r in L["measured"]):
                lower = [n for n in L["ladder"] if n < L["plateau"]]
                L["superseded"], L["measured"] = L["measured"], []
                if not lower:
                    L["gap"] = True
                    self.log(f"s={s} {layout}: measured over the slot cap and no lower step: a gap (amendment 13, 4)")
                    continue
                L["plateau"] = lower[-1]
                self.log(f"s={s} {layout}: measured over the slot cap; re-measured at {L['plateau']} (amendment 13, 4)")
                for rep in range(1, a.reps + 1):
                    L["measured"].append(self.one_run(s, layout, L["plateau"], rep, a.warmup, a.duration,
                                                      pdir / "remeasured"))
                    self.save()
                if any(r["workerPeak"] is not None and r["workerPeak"] > SLOT_CAP for r in L["measured"]):
                    L["gap"] = True
                    self.log(f"s={s} {layout}: re-measure over the slot cap too: a gap (amendment 13, 4)")
        for layout in ("C", "A"):
            L = rec["layouts"][layout]
            L["diagnostic"] = self.one_run(s, layout, L["plateau"], 1, a.probe_warmup, a.probe_duration,
                                           pdir / "diagnostic", local_exec="off")
            self.save()

    def run(self):
        self.save()
        try:
            for s in self.a.points:
                self.point(s)
        finally:
            self.harness("drop", self.base / "drop", S=self.a.points[0])


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--rtt", required=True, help="netem RTT in ms: 0.5 for the minimum subset")
    p.add_argument("--points", default=",".join(map(str, POINTS)))
    p.add_argument("--offset", type=int, default=0)
    p.add_argument("--reps", type=int, default=3)
    p.add_argument("--steps", default=",".join(map(str, STEPS)))
    p.add_argument("--warmup", type=int, default=120)
    p.add_argument("--duration", type=int, default=300)
    p.add_argument("--probe-warmup", type=int, default=30)
    p.add_argument("--probe-duration", type=int, default=60)
    p.add_argument("--jobs", type=int, default=4)
    p.add_argument("--local", action="store_true", help="the emulated local cluster: counts only, not a result")
    p.add_argument("--scale", type=int, default=1, help="with --local: divide the model's sizes by this")
    a = p.parse_args(argv)
    a.points = [float(x) for x in a.points.split(",")]
    a.steps = tuple(int(x) for x in a.steps.split(","))
    if a.scale != 1 and not a.local:
        p.error("--scale is for --local runs only")
    if not a.local and (a.warmup, a.duration, a.probe_warmup, a.probe_duration, a.reps) != (120, 300, 30, 60, 3):
        p.error("on the VM the windows and repetitions are the plan's: 120 + 300 s, probes 30 + 60 s, 3 reps")
    now = datetime.datetime.now(datetime.timezone.utc)
    started = now.strftime("%Y-%m-%d %H:%M:%S UTC")
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    base = ROOT / "bench-runs" / "validation" / (f"{'local-' if a.local else ''}min-rtt{a.rtt}-{stamp}")
    base.mkdir(parents=True)
    s = Session(a, base)
    commit = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    s.plan["commit"] = commit
    scaled_inputs(s.inputs, a.scale)
    s.log(f"session rtt {a.rtt} ms, commit {commit}, points {a.points}, offset {a.offset}, reps {a.reps}, "
          f"cluster {s.cluster}" + (f", scale 1/{a.scale} (counts only, not a result)" if a.local else ""))
    if a.local:
        up = subprocess.run(["bash", str(ROOT / "bench" / "up.sh")], cwd=ROOT, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)
    else:
        up = subprocess.run([sys.executable, str(CLUSTER), "up", "--rtt", a.rtt], cwd=ROOT,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    (base / "cluster-up.log").write_text(up.stdout)
    if up.returncode != 0:
        s.log(f"cluster up failed (exit {up.returncode}); see cluster-up.log")
        (base / "DONE").write_text("FAILED: cluster up\n")
        return 1
    s.log("cluster up and verified")
    status = 0
    try:
        s.run()
        text = f"{len(a.points)} of {len(a.points)} points measured"
        gaps = [f"s={k} {l}" for k, v in s.plan["pointsDone"].items() for l, L in v["layouts"].items() if L["gap"]]
        if gaps:
            text += f"; gaps (amendment 13, point 4): {', '.join(gaps)}"
    except cal.Aborted as e:
        text, status = f"ABORTED: {e}", 1
    except Stopped as e:
        text, status = f"STOPPED: {e}", 1
    text += f"; netem retunes before runs: {s.retunes}"
    if not a.local:
        text += "; " + cal.session_records(s, started)
    s.save()
    s.log("session done: " + text)
    (base / "DONE").write_text(text + "\n")
    return status


if __name__ == "__main__":
    sys.exit(main())
