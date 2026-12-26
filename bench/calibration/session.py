#!/usr/bin/env python3
"""One calibration session on the VM at one RTT (plan section 1a, amendment 9; step P4.0c).

    python3 bench/calibration/session.py --rtt 0.5

Brings the pinned cluster up at the RTT (bench/phase4/cluster.py up), then for every calibration workload:
  1. saturation probes: one harness run (bench/calibration/run.sh, CLUSTER=phase4, ENTRY=workers) per client
     count in 9, 18, 33, 66, 129, each 30 s warm-up + 60 s measured, one repetition;
  2. the plateau N: the smallest N whose throughput is within 3% of the largest (plan 1.2, amendment 9);
  3. the measured runs: one harness run at that N, 3 repetitions of 120 s warm-up + 300 s measured;
  4. the diagnostic run (plan amendment 11, point 7): one harness run at that N, 30 s warm-up + 60 s measured,
     with local execution off on every node, where the per-node counts are checked; none for ref-read.
Every run has local execution on (Citus's default) but the diagnostic ones, and unnamed statements
(run.sh's PREPARE_THRESHOLD=0), per amendment 11.
Everything goes under bench-runs/calibration/rtt<R>-<stamp>/: probes/, measured/, diagnostic/, plan.json (the
probe throughputs and the chosen N per workload), progress.log, and DONE (the summary) when the session ends.
Before every harness call run.sh verifies the cluster, retuning netem once when only the pings fail; a run still
refused after that (run.sh exit 3) aborts the session at once (fail fast; DONE says ABORTED). The retunes are
counted in progress.log and DONE; each run's manifest records its RTT before and after the run (rttChecks) and
each node's memory.swap.max after it (swapAfterRun). At the end (or an abort) the session records, recorded only,
the systemd "Reloading requested" journal lines of its window (systemd-reloads.log) and the runs whose swap
setting was not 0 afterwards; both are counted in progress.log and DONE. It also saves every cluster container's
log since the session started into docker-logs/, before anything can recreate the containers. At the native level (--rtt 0, plan
amendment 12) the runs whose median RTT over the pairs, before or after the run, lies outside 0.010-0.060 ms are
counted there too: a flag only, never a reason to refuse or void a run.
Nothing is fitted here. The cluster is left up; the VM is stopped by whoever started the session.

    python3 bench/calibration/session.py --rtt 0.5 --rates bench/calibration/rates.json

With --rates (plan amendment 16), the session makes the refit's fixed-rate runs instead, open loop, 120 s + 300 s,
3 repetitions: first the near-idle windows (rates.json "idle": point-read, 3 clients, 3 tx/s), then every workload
of the level (rates.json "levels", keyed by --rtt) at each of its rates, at its client count. Results go under
idle/ and fixed-rate/. After every harness call each of its runs is checked: the procedure's checks
(fit.run_checks: count check, no failed transaction, no counter error, a valid sampler, not emulated, local
execution on, a 300 s window) and the achieved rate at least 95% of the offered (the driver's achievedPerSecond
over offeredPerSecond). The session stops at the first failed check or rejected run (fail fast; DONE says STOPPED).
"""
import argparse
import datetime
import json
import os
import pathlib
import re
import subprocess
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import fit  # noqa: E402  (the procedure's per-run checks)

ROOT = pathlib.Path(__file__).resolve().parents[2]
RUN = ROOT / "bench" / "calibration" / "run.sh"
CLUSTER = ROOT / "bench" / "phase4" / "cluster.py"

# model/workload, in the harness's order (run.sh BENCHMARKS)
WORKLOADS = [
    "point/point-read", "point/point-write",
    "scan-4/scan", "scan-8/scan", "scan-16/scan", "scan-32/scan", "scan-64/scan",
    "twopc/twopc-1x2", "twopc/twopc-2", "twopc/twopc-1x3", "twopc/twopc-3",
    "reference/ref-read", "reference/ref-write", "reference/ref-join",
]
# no diagnostic run: with local execution off Citus reads a reference table on the coordinator (amendment 11)
NO_DIAGNOSTIC = {"reference/ref-read"}
STEPS = (9, 18, 33, 66, 129)
WITHIN = 0.03
REFUSED = 3  # run.sh: the cluster does not verify, after at most one netem retune
RETUNE_MARK = "netem: only the RTT is off; tuning once more"
ACHIEVED_MIN = 0.95  # plan amendment 16, point 4


def rate_check(result):
    """Amendment 16, point 4 for one open-loop run: (ok, achieved / offered).

    >>> rate_check({"mode": "open", "throughput": {"offeredPerSecond": 100.0, "achievedPerSecond": 96.0}})
    (True, 0.96)
    >>> rate_check({"mode": "open", "throughput": {"offeredPerSecond": 100.0, "achievedPerSecond": 94.9}})
    (False, 0.949)
    >>> rate_check({"mode": "closed", "throughput": {}})
    (False, None)
    """
    tp = result.get("throughput") or {}
    if result.get("mode") != "open" or not tp.get("offeredPerSecond"):
        return False, None
    ratio = round(tp["achievedPerSecond"] / tp["offeredPerSecond"], 6)
    return ratio >= ACHIEVED_MIN, ratio


def check_runs(records, window=300):
    """Every run under a harness records directory: (per-run summaries, failures, rejections).

    failures: the procedure's checks (fit.run_checks, local execution on), which stop a session. rejections: runs
    under rate_check's 95%, which reject their step without stopping the session (plan amendment 17)."""
    runs, failures, rejections = [], [], []
    manifests = sorted(pathlib.Path(records).glob("runs/**/manifest.json")) if records else []
    if not manifests:
        return runs, ["no run recorded"], rejections
    for m in manifests:
        d = m.parent
        if not (d / "counts.json").exists() or not (d / "result.json").exists():
            failures.append(f"{d.name}: counts.json or result.json missing")
            continue
        manifest, counts, result = (json.loads((d / f).read_text()) for f in ("manifest.json", "counts.json", "result.json"))
        bad = fit.run_checks(manifest, counts, result, "on", window)
        ok, ratio = rate_check(result)
        if not ok:
            rejections.append(f"{d.parent.parent.name}/{d.name}: achieved/offered {ratio} under {ACHIEVED_MIN}")
        tp = result["throughput"]
        runs.append({"run": str(d.relative_to(ROOT)) if d.is_relative_to(ROOT) else str(d),
                     "targetRate": result.get("targetRate"), "offeredPerSecond": tp.get("offeredPerSecond"),
                     "achievedPerSecond": tp.get("achievedPerSecond"), "achievedOverOffered": ratio,
                     "uniform": manifest["entryShares"]["uniform"],
                     "maxShareDeviation": manifest["entryShares"]["maxShareDeviation"],
                     "saturatedNodes": manifest["clusterCpu"].get("saturatedNodes"), "failed": bad,
                     "rateOk": ok})
        failures += [f"{d.parent.parent.name}/{d.name}: {b}" for b in bad]
    return runs, failures, rejections


def rate_steps(rates, rtt, only=""):
    """The amendment 16 runs of one level, in order: [(label, workload, clients, rate, out subdirectory)].

    >>> r = {"idle": {"workload": "point/point-read", "clients": 3, "rate": 3},
    ...      "levels": {"0.5": {"scan-4/scan": {"clients": 9, "rates": [408, 980]},
    ...                         "point/point-read": {"clients": 18, "rates": [1125, 2699]}}}}
    >>> [s[:4] for s in rate_steps(r, "0.5")]
    [('idle', 'point/point-read', 3, 3), ('fixed-rate', 'point/point-read', 18, 1125), ('fixed-rate', 'point/point-read', 18, 2699), ('fixed-rate', 'scan-4/scan', 9, 408), ('fixed-rate', 'scan-4/scan', 9, 980)]
    >>> [s[3] for s in rate_steps(r, "0.5", only="scan")]
    [3, 408, 980]
    """
    level = rates["levels"][rtt]
    idle = rates["idle"]
    steps = [("idle", idle["workload"], idle["clients"], idle["rate"], "idle")]
    for w in WORKLOADS:  # the harness's order
        if w in level and re.search(only, w):
            for r in level[w]["rates"]:
                steps.append(("fixed-rate", w, level[w]["clients"], r, "fixed-rate"))
    return steps


def refusal(output):
    """Why run.sh refused a run: the checks that failed in its last verification, and whether netem was retuned.

    >>> refusal("  FAIL ping worker1-worker3: median 0.0855 ms\\nnetem: only the RTT is off; tuning once more\\n"
    ...         "  FAIL ping worker1-worker3: median 0.087 ms\\n")
    'the cluster does not verify after one netem retune (failed: ping worker1-worker3)'
    >>> refusal("  FAIL coordinator no swap: memory.swap.max max\\n  FAIL worker1 no swap: memory.swap.max max\\n")
    'the cluster does not verify; not retuned, a check other than the pings failed (failed: coordinator no swap, worker1 no swap)'
    """
    last = output.split(RETUNE_MARK)[-1]
    failed = re.findall(r"^\s*FAIL ([^:]+):", last, re.M)
    names = f" (failed: {', '.join(failed)})" if failed else ""
    if RETUNE_MARK in output:
        return "the cluster does not verify after one netem retune" + names
    return "the cluster does not verify; not retuned, a check other than the pings failed" + names


def swap_not_zero(base):
    """(runs whose swapAfterRun has a value other than 0, runs with a swapAfterRun) under a session directory.

    >>> import tempfile
    >>> d = pathlib.Path(tempfile.mkdtemp())
    >>> for i, v in enumerate(["0", "max"]):
    ...     (d / str(i)).mkdir(); _ = (d / str(i) / "manifest.json").write_text(json.dumps({"swapAfterRun": {"w1": v}}))
    >>> swap_not_zero(d)
    (1, 2)
    """
    bad = total = 0
    for f in pathlib.Path(base).glob("**/manifest.json"):
        swap = json.loads(f.read_text()).get("swapAfterRun")
        if swap is not None:
            total += 1
            bad += any(v != "0" for v in swap.values())
    return bad, total


def native_flagged(base):
    """(runs flagged by the native-RTT sanity range, runs with the check) under a session directory.

    >>> import tempfile
    >>> d = pathlib.Path(tempfile.mkdtemp())
    >>> for i, flag in enumerate([False, True, None]):
    ...     (d / str(i)).mkdir()
    ...     rc = {} if flag is None else {"nativeSanity": {"flagged": flag}}
    ...     _ = (d / str(i) / "manifest.json").write_text(json.dumps({"rttChecks": rc}))
    >>> native_flagged(d)
    (1, 2)
    """
    flagged = total = 0
    for f in pathlib.Path(base).glob("**/manifest.json"):
        sanity = (json.loads(f.read_text()).get("rttChecks") or {}).get("nativeSanity")
        if sanity is not None:
            total += 1
            flagged += bool(sanity["flagged"])
    return flagged, total


def container_names(ps_output):
    """The cluster's container names from `docker ps -a --format {{.Names}}`.

    >>> container_names("shardml-bench-worker1-1 other shardml-bench-coordinator-1")
    ['shardml-bench-coordinator-1', 'shardml-bench-worker1-1']
    """
    return sorted(n for n in ps_output.split() if n.startswith("shardml-bench-"))


def save_docker_logs(s, started, suffix=""):
    """Every cluster container's log since the session started into docker-logs/ (recorded only): the Postgres
    logs, "too many clients" refusals included, are lost when the containers are recreated."""
    since = datetime.datetime.strptime(started, "%Y-%m-%d %H:%M:%S UTC").strftime("%Y-%m-%dT%H:%M:%SZ")
    names = container_names(subprocess.run(["docker", "ps", "-a", "--format", "{{.Names}}"],
                                           capture_output=True, text=True).stdout)
    out = s.base / f"docker-logs{suffix}"
    out.mkdir(exist_ok=True)
    saved = 0
    for name in names:
        with (out / f"{name}.log").open("w") as f:
            saved += subprocess.run(["docker", "logs", "--timestamps", "--since", since, name], stdout=f,
                                    stderr=subprocess.STDOUT).returncode == 0
    return saved, len(names)


def session_records(s, started, suffix=""):
    """The session's own records, recorded only: systemd reload requests in its window, swap after its runs,
    and every container's log (docker-logs/; a resumed part's in docker-logs-resume-<time>/)."""
    logs_saved, containers = save_docker_logs(s, started, suffix)
    j = subprocess.run(["sudo", "-n", "journalctl", "--since", started, "--no-pager", "-o", "short-iso"],
                       capture_output=True, text=True)
    lines = [l for l in j.stdout.splitlines() if "Reloading requested" in l]
    (s.base / f"systemd-reloads{suffix}.log").write_text(("\n".join(lines) + "\n") if lines else "")
    bad, total = swap_not_zero(s.base)
    text = (f"recorded only: systemd reload requests in the session window {len(lines)}"
            + ("" if j.returncode == 0 else " (journal not readable)")
            + f"; runs with memory.swap.max not 0 after the run {bad} of {total}"
            + f"; container logs saved {logs_saved} of {containers}")
    flagged, checked = native_flagged(s.base)
    if checked:
        text += f"; native RTT outside 0.010-0.060 ms (flag only) {flagged} of {checked} runs"
    s.log(text)
    return text


class Aborted(Exception):
    """A harness call was refused: the cluster does not verify even after one netem retune."""


def plateau(throughputs, within=WITHIN):
    """The smallest client count whose throughput is within `within` of the largest; None if none ran.

    >>> plateau({9: 100.0, 18: 190.0, 33: 200.0, 66: 201.0, 129: 199.0})
    33
    >>> plateau({9: 50.0, 18: None, 33: 49.0})
    9
    >>> plateau({9: None})
    """
    ran = {n: t for n, t in throughputs.items() if t is not None}
    if not ran:
        return None
    best = max(ran.values())
    return min(n for n, t in ran.items() if t >= (1 - within) * best)


def throughput(records):
    """Committed transactions per second of the one run under a harness session directory."""
    results = sorted(pathlib.Path(records).glob("runs/**/result.json"))
    if len(results) != 1:
        return None
    return json.loads(results[0].read_text())["throughput"]["committedPerSecond"]


class Session:
    def __init__(self, rtt, base, steps, reps):
        self.rtt, self.base, self.steps, self.reps = rtt, base, steps, reps
        self.log_file = base / "progress.log"
        self.retunes = 0

    def log(self, text):
        line = f"{datetime.datetime.now(datetime.timezone.utc):%Y-%m-%dT%H:%M:%SZ} {text}"
        print(line, flush=True)
        with self.log_file.open("a") as f:
            f.write(line + "\n")

    def harness(self, workload, clients, reps, warmup, duration, out, local_exec="on", rate=None):
        """One run.sh call for one workload; returns (exit code, records directory or None). With a rate, the
        driver runs open loop at that many transactions per second (amendment 16)."""
        env = dict(os.environ, CLUSTER="phase4", ENTRY="workers", CLIENTS=str(clients), REPS=str(reps),
                   WARMUP=str(warmup), DURATION=str(duration), ONLY=f"^{re.escape(workload)}$", OUT=str(out),
                   LOCAL_EXEC=local_exec, PREPARE_THRESHOLD="0", MODE="open" if rate else "closed",
                   RATE=str(rate) if rate else "")
        out.mkdir(parents=True, exist_ok=True)
        with (out / "harness.log").open("a") as log:
            log.write(f"\n### {workload} clients={clients} reps={reps} warmup={warmup} duration={duration}"
                      f" local_exec={local_exec} prepare_threshold=0"
                      + (f" mode=open rate={rate}" if rate else "") + "\n")
            log.flush()
            proc = subprocess.run(["bash", str(RUN)], env=env, cwd=ROOT, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, text=True)
            log.write(proc.stdout)
        what = f"{workload} clients {clients} reps {reps} local_exec {local_exec}" + (f" rate {rate}" if rate else "")
        if RETUNE_MARK in proc.stdout:
            self.retunes += 1
            self.log(f"retune {self.retunes}: netem retuned before {what} (pings only; manifest rttChecks)")
        if proc.returncode == REFUSED:
            raise Aborted(f"{what}: {refusal(proc.stdout)} (see {out / 'harness.log'})")
        found = re.findall(r"^records: (.+)$", proc.stdout, re.M)
        return proc.returncode, (ROOT / found[-1] if found else None)

    def run(self, workloads):
        plan = {"rtt": self.rtt, "steps": list(self.steps), "within": WITHIN, "localExecution": "on",
                "diagnosticLocalExecution": "off", "prepareThreshold": 0, "workloads": {}}
        failed = []
        for w in workloads:
            name = w.replace("/", "-")
            probes = {}
            for n in self.steps:
                code, records = self.harness(w, n, 1, 30, 60, self.base / "probes" / name)
                tp = throughput(records) if records else None
                probes[n] = tp
                self.log(f"probe {w} clients {n}: " + (f"{tp:.1f} tx/s" if tp is not None else "no result")
                         + ("" if code == 0 else f" (harness exit {code})"))
            n = plateau(probes)
            plan["workloads"][w] = {"probes": {str(k): v for k, v in probes.items()}, "plateau": n}
            (self.base / "plan.json").write_text(json.dumps(plan, indent=2) + "\n")
            if n is None:
                self.log(f"SKIP {w}: no probe ran")
                failed.append(w)
                continue
            self.log(f"plateau {w}: {n} clients")
            code, records = self.harness(w, n, self.reps, 120, 300, self.base / "measured")
            plan["workloads"][w]["measured"] = str(records.relative_to(ROOT)) if records else None
            plan["workloads"][w]["harnessExit"] = code
            (self.base / "plan.json").write_text(json.dumps(plan, indent=2) + "\n")
            self.log(f"measured {w}: " + ("ok" if code == 0 else f"harness exit {code}"))
            if w not in NO_DIAGNOSTIC:
                dcode, drecords = self.harness(w, n, 1, 30, 60, self.base / "diagnostic", local_exec="off")
                plan["workloads"][w]["diagnostic"] = str(drecords.relative_to(ROOT)) if drecords else None
                plan["workloads"][w]["diagnosticExit"] = dcode
                (self.base / "plan.json").write_text(json.dumps(plan, indent=2) + "\n")
                self.log(f"diagnostic {w} (local execution off): " + ("ok" if dcode == 0 else f"harness exit {dcode}"))
                code = code or dcode
            if code != 0:
                failed.append(w)
        return failed


    def run_rates(self, steps, plan=None):
        """Amendment 16's runs, in order, from the first step not yet in `plan` (a resume, amendment 17).

        A step whose runs fail the rate check is rejected: reported, not rerun, and the session goes on. Any
        other failed check stops the session. Returns (failures that stopped it, rejected steps)."""
        if plan is None:
            plan = {"rtt": self.rtt, "amendment": 16, "localExecution": "on", "prepareThreshold": 0,
                    "reps": self.reps, "warmup": 120, "duration": 300, "steps": []}
        plan["rejectionRule"] = "plan amendment 17"
        for kind, w, clients, rate, sub in steps[len(plan["steps"]):]:
            code, records = self.harness(w, clients, self.reps, 120, 300, self.base / sub, rate=rate)
            runs, failures, rejections = check_runs(records)
            if code != 0:
                failures.insert(0, f"harness exit {code}")
            status = "failed" if failures else ("rejected" if rejections else "ok")
            plan["steps"].append({"kind": kind, "workload": w, "clients": clients, "rate": rate,
                                  "records": (str(records.relative_to(ROOT)) if records.is_relative_to(ROOT)
                                              else str(records)) if records else None,
                                  "harnessExit": code, "runs": runs, "status": status, "failures": failures,
                                  "rejections": rejections})
            (self.base / "plan.json").write_text(json.dumps(plan, indent=2) + "\n")
            ratios = ", ".join(f"{r['achievedOverOffered']}" for r in runs)
            self.log(f"{kind} {w} clients {clients} rate {rate}: achieved/offered {ratios}; "
                     + {"ok": "ok", "failed": "FAILED: " + "; ".join(failures),
                        "rejected": "REJECTED by the rate check, not fitted, continuing (amendment 17): "
                                    + "; ".join(rejections)}[status])
            if failures:
                return [f"{w} rate {rate}: " + "; ".join(failures)], rejected_steps(plan)
        return [], rejected_steps(plan)


def rejected_steps(plan):
    """The steps a plan records as rejected by the rate check.

    >>> rejected_steps({"steps": [{"workload": "a/b", "rate": 5, "status": "ok"},
    ...                           {"workload": "scan-4/scan", "rate": 941, "status": "rejected"}]})
    ['scan-4/scan rate 941']
    """
    return [f"{st['workload']} rate {st['rate']}" for st in plan["steps"] if st.get("status") == "rejected"]


def resume_plan(base, steps, from_step):
    """The plan of a stopped fixed-rate session to resume at step `from_step` (1-based; amendment 17).

    The recorded steps must be the first from_step - 1 of `steps`, and each must have passed every check but
    the rate check: those that failed only the rate check are marked rejected. Raises ValueError otherwise."""
    plan = json.loads((base / "plan.json").read_text())
    done = plan.get("steps", [])
    if from_step != len(done) + 1:
        raise ValueError(f"{len(done)} steps recorded: the resume starts at step {len(done) + 1}, not {from_step}")
    want = [st[:4] for st in steps[:len(done)]]
    got = [(st["kind"], st["workload"], st["clients"], st["rate"]) for st in done]
    if got != want:
        raise ValueError("the recorded steps are not the first steps of this level's rates.json")
    for st in done:
        records = ROOT / st["records"] if st.get("records") else None
        runs, failures, rejections = check_runs(records)
        if st.get("harnessExit") != 0:
            failures.insert(0, f"harness exit {st.get('harnessExit')}")
        if failures:
            raise ValueError(f"{st['workload']} rate {st['rate']} failed a check other than the rate check: "
                             f"{failures[0]}")
        st.update(runs=runs, failures=[], rejections=rejections, status="rejected" if rejections else "ok")
    return plan


def done_summary(steps, failed, rejected, retunes, records):
    """DONE's text for a fixed-rate session.

    >>> done_summary(range(27), [], ["scan-4/scan rate 941"], 1, "r")
    '27 of 27 steps run; 26 ok, 1 rejected by the rate check (amendment 17, not fitted): scan-4/scan rate 941; netem retunes before runs: 1; r'
    """
    n = len(steps)
    if failed:
        head = f"STOPPED: {failed[0]}" + (f"; rejected earlier: {', '.join(rejected)}" if rejected else "")
    else:
        head = (f"{n} of {n} steps run; {n - len(rejected)} ok, {len(rejected)} rejected by the rate check"
                f" (amendment 17, not fitted)" + (f": {', '.join(rejected)}" if rejected else ""))
    return f"{head}; netem retunes before runs: {retunes}; {records}"


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--rtt", required=True, help="netem RTT in ms (0.1, 0.5 or 2)")
    p.add_argument("--only", default="", help="regex over model/workload (a partial session)")
    p.add_argument("--reps", type=int, default=3)
    p.add_argument("--steps", default=",".join(map(str, STEPS)))
    p.add_argument("--rates", default="", help="amendment 16's fixed-rate runs from this rates.json, not the ladder")
    p.add_argument("--resume", default="", help="with --rates: a stopped session directory to continue (amendment 17)")
    p.add_argument("--from-step", type=int, default=0, help="with --resume: the 1-based step to continue from")
    a = p.parse_args()
    now = datetime.datetime.now(datetime.timezone.utc)
    started = now.strftime("%Y-%m-%d %H:%M:%S UTC")
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    commit = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    steps = rate_steps(json.loads(pathlib.Path(a.rates).read_text()), a.rtt, a.only) if a.rates else None
    plan, suffix = None, ""
    if a.resume:
        if not steps or a.only or not a.from_step:
            p.error("--resume needs --rates and --from-step, and no --only")
        base = pathlib.Path(a.resume).resolve()
        try:
            plan = resume_plan(base, steps, a.from_step)
        except (ValueError, OSError, KeyError) as e:
            p.error(f"cannot resume {base}: {e}")
        if plan.get("rtt") != a.rtt:
            p.error(f"cannot resume {base}: its rtt is {plan.get('rtt')}, not {a.rtt}")
        suffix = f"-resume-{stamp}"
        if (base / "DONE").exists():
            (base / "DONE").rename(base / f"DONE.before{suffix}")
        plan.setdefault("resumes", []).append({"at": stamp, "fromStep": a.from_step, "commit": commit})
    else:
        base = ROOT / "bench-runs" / "calibration" / f"rtt{a.rtt}-{stamp}"
        base.mkdir(parents=True)
    s = Session(a.rtt, base, tuple(int(x) for x in a.steps.split(",")), a.reps)
    if plan is not None:
        s.log(f"session resumed at step {a.from_step} of {len(steps)} (amendment 17), commit {commit}; "
              f"rejected so far: {', '.join(rejected_steps(plan)) or 'none'}")
    else:
        s.log(f"session rtt {a.rtt} ms, commit {commit}, " + (f"fixed-rate runs (amendment 16) from {a.rates}: "
              f"{len(steps)} steps" if steps else f"steps {s.steps}") + f", reps {a.reps}")
    up = subprocess.run([sys.executable, str(CLUSTER), "up", "--rtt", a.rtt], cwd=ROOT,
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    (base / f"cluster-up{suffix}.log").write_text(up.stdout)
    if up.returncode != 0:
        s.log(f"cluster up failed (exit {up.returncode}); see cluster-up.log")
        (base / "DONE").write_text("FAILED: cluster up\n")
        return 1
    s.log("cluster up and verified")
    workloads = [w for w in WORKLOADS if re.search(a.only, w)]
    if steps:
        rejected = rejected_steps(plan) if plan else []
        try:
            failed, rejected = s.run_rates(steps, plan)
        except Aborted as e:
            failed = [f"ABORTED: {e}"]
            if (base / "plan.json").exists():
                rejected = rejected_steps(json.loads((base / "plan.json").read_text()))
        records = session_records(s, started, suffix)
        summary = done_summary(steps, failed, rejected, s.retunes, records)
        s.log("session done: " + summary)
        (base / "DONE").write_text(summary + "\n")
        return 1 if failed else 0
    try:
        failed = s.run(workloads)
    except Aborted as e:
        s.log(f"ABORTED: {e}; netem retunes before runs: {s.retunes}")
        records = session_records(s, started)
        (base / "DONE").write_text(f"ABORTED: {e}; netem retunes before runs: {s.retunes}; {records}\n")
        return 1
    summary = f"{len(workloads) - len(failed)} of {len(workloads)} workloads ok" + (
        f"; failed: {', '.join(failed)}" if failed else "") + f"; netem retunes before runs: {s.retunes}"
    summary += "; " + session_records(s, started)
    s.log("session done: " + summary)
    (base / "DONE").write_text(summary + "\n")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
