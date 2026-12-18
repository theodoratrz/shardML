#!/usr/bin/env python3
"""The leak gate of plan amendment 11, point 9: on the VM, before any session under the amendment's rule.

    python3 bench/phase4/leak_gate.py            the gate: cluster up at 0.5 ms, 2 gate runs, then 2 controls

Gate runs (unnamed statements, PREPARE_THRESHOLD=0, local execution on): twopc-1x2 at 9 clients and twopc-1x3
at 18, each 30 s warm-up + 600 s measured. Controls, after both (prepared statements, PREPARE_THRESHOLD=5, local
execution on): the same workloads and clients, 30 s + 180 s. Every 10 s, the private memory (RssAnon) of every
driver backend (application_name shardml-driver) on every node is sampled, and each node's cgroup oom_kill count
is read before and after each run.

A gate run passes when all hold (the criterion is written in the amendment before the gate runs):
  (a) no driver backend's RssAnon exceeds 64 MB in any sample;
  (b) the largest backend's RssAnon grows by at most 8 MB from the sample at 120 s of the measured window to the last;
  (c) no OOM kill on any node;
  (d) the driver records no connection error and no failed transaction.
A control must show the leak: a driver backend above 256 MB, or an OOM kill; otherwise the gate is inconclusive.
The result goes under bench-runs/leak-gate-<stamp>/ (samples.json, gate.json, progress.log, DONE: PASS, FAIL or
INCONCLUSIVE). The gate stops after the gate runs if either fails: the controls are then not needed.
"""
import datetime
import json
import os
import pathlib
import re
import subprocess
import sys
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "bench" / "phase4"))
import cluster  # noqa: E402  (containers(), NODES)

RUN = ROOT / "bench" / "calibration" / "run.sh"
MB = 1024  # RssAnon is in kB
GATE_MAX_KB = 64 * MB
GATE_GROWTH_KB = 8 * MB
GROWTH_FROM_S = 120
CONTROL_LEAK_KB = 256 * MB
INTERVAL_S = 10
CASES = [  # (name, workload, clients, prepare threshold, measured seconds, kind)
    ("gate twopc-1x2", "twopc/twopc-1x2", 9, 0, 600, "gate"),
    ("gate twopc-1x3", "twopc/twopc-1x3", 18, 0, 600, "gate"),
    ("control twopc-1x2", "twopc/twopc-1x2", 9, 5, 180, "control"),
    ("control twopc-1x3", "twopc/twopc-1x3", 18, 5, 180, "control"),
]

SAMPLE_SH = r"""for p in $(psql -U postgres -qAtX -c "SELECT pid FROM pg_stat_activity WHERE application_name = 'shardml-driver'"); do
  kb=$(awk '/^RssAnon:/ {print $2}' /proc/$p/status 2>/dev/null) && [ -n "$kb" ] && echo "$p $kb"
done; true"""


def largest(sample):
    """The largest backend's RssAnon (kB) in one sample, 0 if no backend.

    >>> largest({"t": 0, "nodes": {"worker1": {"10": 2048, "11": 4096}, "worker2": {}}})
    4096
    >>> largest({"t": 0, "nodes": {}})
    0
    """
    return max((kb for node in sample["nodes"].values() for kb in node.values()), default=0)


def judge_gate(samples, measured_start, measured_end, oom_kills, connection_errors, failed):
    """The gate criterion (a)-(d) for one gate run; samples carry t (seconds, the clock of measured_start/end).

    >>> s = [{"t": t, "nodes": {"worker1": {"1": 20 * 1024 + t}}} for t in range(0, 640, 10)]
    >>> judge_gate(s, 30, 630, 0, 0, 0)["pass"]
    True
    >>> judge_gate(s, 30, 630, 1, 0, 0)["checks"]["c no OOM kill"]["ok"]
    False
    >>> leak = [{"t": t, "nodes": {"worker1": {"1": 20 * 1024 + 11 * 1024 * t}}} for t in range(0, 650, 10)]
    >>> r = judge_gate(leak, 30, 630, 0, 0, 0)
    >>> r["pass"], r["checks"]["a max RssAnon <= 64 MB"]["ok"], r["checks"]["b growth from 120 s <= 8 MB"]["ok"]
    (False, False, False)

    A sample after the run (no backend left) does not hide growth inside it:
    >>> grow = [{"t": t, "nodes": {"worker1": {"1": 20 * 1024 + 100 * t}}} for t in range(0, 640, 10)]
    >>> after = grow + [{"t": 640, "nodes": {"worker1": {}}}]
    >>> judge_gate(after, 30, 630, 0, 0, 0)["checks"]["b growth from 120 s <= 8 MB"]["ok"]
    False

    Fail closed: only samples that hold a driver backend count. A run is inconclusive (not a pass) when fewer
    than two of them fall in the window, or when its last one lies outside it.
    >>> judge_gate([], 30, 630, 0, 0, 0)["inconclusive"]
    True
    >>> gone = s[:-1] + [{"t": 625, "nodes": {"worker1": {}}}]  # backends closed before the manifest's end
    >>> r = judge_gate(gone, 30, 630, 0, 0, 0)
    >>> r["pass"], r["inconclusive"], r["checks"]["b growth from 120 s <= 8 MB"]["value_kb"]
    (True, False, 470)
    >>> empty = [{"t": t, "nodes": {"worker1": {}}} for t in range(0, 650, 10)]
    >>> r = judge_gate(empty, 30, 630, 0, 0, 0)
    >>> r["pass"], r["inconclusive"]
    (False, True)
    >>> late = s + [{"t": 640, "nodes": {"worker1": {"1": 20 * 1024}}}]
    >>> r = judge_gate(late, 30, 630, 0, 0, 0)
    >>> r["pass"], r["inconclusive"]
    (False, True)
    """
    held = [s for s in samples if largest(s) > 0]
    peak = max((largest(s) for s in held), default=None)
    window = [s for s in held if s["t"] - measured_start >= GROWTH_FROM_S and s["t"] <= measured_end]
    end_inside = bool(held) and held[-1]["t"] <= measured_end
    inconclusive = len(window) < 2 or not end_inside
    growth = None if inconclusive else largest(window[-1]) - largest(window[0])
    checks = {
        "a max RssAnon <= 64 MB": {"value_kb": peak, "ok": peak is not None and peak <= GATE_MAX_KB},
        "b growth from 120 s <= 8 MB": {"value_kb": growth, "ok": growth is not None and growth <= GATE_GROWTH_KB},
        "c no OOM kill": {"value": oom_kills, "ok": oom_kills == 0},
        "d no connection error, no failed transaction": {"value": [connection_errors, failed],
                                                         "ok": connection_errors == 0 and failed == 0},
    }
    if inconclusive:
        checks["window holds backend samples, last one inside it"] = {
            "value": {"inWindow": len(window), "lastBackendSample": held[-1]["t"] if held else None,
                      "measuredEnd": measured_end}, "ok": False}
    return {"pass": all(c["ok"] for c in checks.values()), "inconclusive": inconclusive, "checks": checks}


def judge_control(samples, oom_kills):
    """A control shows the leak: a backend above 256 MB, or an OOM kill.

    >>> judge_control([{"t": 0, "nodes": {"worker1": {"1": 300 * 1024}}}], 0)["leak shown"]
    True
    >>> judge_control([{"t": 0, "nodes": {"worker1": {"1": 30 * 1024}}}], 2)["leak shown"]
    True
    >>> judge_control([{"t": 0, "nodes": {"worker1": {"1": 30 * 1024}}}], 0)["leak shown"]
    False
    """
    peak = max((largest(s) for s in samples), default=0)
    return {"leak shown": peak > CONTROL_LEAK_KB or oom_kills > 0, "max_kb": peak, "oom_kills": oom_kills}


def oom_kill_counts(ids):
    out = {}
    for node, cid in ids.items():
        text = subprocess.run(["docker", "exec", cid, "cat", "/sys/fs/cgroup/memory.events"],
                              capture_output=True, text=True).stdout
        m = re.search(r"^oom_kill (\d+)", text, re.M)
        out[node] = int(m.group(1)) if m else None
    return out


class Sampler(threading.Thread):
    def __init__(self, ids, t0):
        super().__init__(daemon=True)
        self.ids, self.t0, self.samples, self.stop = ids, t0, [], threading.Event()

    def run(self):
        while not self.stop.is_set():
            t = time.time() - self.t0
            nodes = {}
            for node, cid in self.ids.items():
                out = subprocess.run(["docker", "exec", cid, "bash", "-c", SAMPLE_SH],
                                     capture_output=True, text=True).stdout
                nodes[node] = {p: int(kb) for p, kb in (line.split() for line in out.splitlines() if line.strip())}
            self.samples.append({"t": round(t, 1), "nodes": nodes})
            self.stop.wait(INTERVAL_S)


def utc(s):
    """Seconds since the epoch of a manifest timestamp (nanoseconds cut to microseconds).

    >>> round(utc("2026-12-12T17:22:48.459930491Z") - utc("2026-12-12T17:22:47Z"), 6)
    1.45993
    """
    m = re.match(r"^(.*?)(\.\d+)?Z$", s)
    return datetime.datetime.fromisoformat(m.group(1) + (m.group(2) or "")[:7] + "+00:00").timestamp()


def one_case(base, ids, log, name, workload, clients, threshold, duration):
    out = base / name.replace(" ", "-")
    out.mkdir(parents=True)
    oom0 = oom_kill_counts(ids)
    t0 = time.time()
    sampler = Sampler(ids, t0)
    sampler.start()
    env = dict(os.environ, CLUSTER="phase4", ENTRY="workers", CLIENTS=str(clients), REPS="1", WARMUP="30",
               DURATION=str(duration), ONLY=f"^{re.escape(workload)}$", OUT=str(out), LOCAL_EXEC="on",
               PREPARE_THRESHOLD=str(threshold))
    proc = subprocess.run(["bash", str(RUN)], env=env, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True)
    sampler.stop.set()
    sampler.join()
    oom1 = oom_kill_counts(ids)
    (out / "harness.log").write_text(proc.stdout)
    kills = sum((oom1[n] or 0) - (oom0[n] or 0) for n in ids)
    results = sorted(out.glob("*/runs/**/result.json"))
    connection_errors = failed = None
    measured_start = measured_end = None
    if results:
        r = json.loads(results[0].read_text())
        connection_errors, failed = r["errors"]["connection"], r["throughput"]["failed"]
        m = json.loads((results[0].parent / "manifest.json").read_text())
        measured_start = utc(m["startedAt"]) - t0
        measured_end = utc(m["finishedAt"]) - t0
    (out / "samples.json").write_text(json.dumps({"t0": t0, "measuredStart": measured_start, "measuredEnd": measured_end,
                                                  "samples": sampler.samples}, indent=1) + "\n")
    log(f"{name}: harness exit {proc.returncode}, {len(sampler.samples)} samples, largest backend "
        f"{max((largest(s) for s in sampler.samples), default=0) / MB:.1f} MB, OOM kills {kills}, "
        f"connection errors {connection_errors}, failed {failed}")
    return sampler.samples, measured_start, measured_end, kills, connection_errors, failed


def main():
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    base = ROOT / "bench-runs" / f"leak-gate-{stamp}"
    base.mkdir(parents=True)

    def log(text):
        line = f"{datetime.datetime.now(datetime.timezone.utc):%Y-%m-%dT%H:%M:%SZ} {text}"
        print(line, flush=True)
        with (base / "progress.log").open("a") as f:
            f.write(line + "\n")

    commit = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    log(f"leak gate (plan amendment 11, point 9), commit {commit}")
    up = subprocess.run([sys.executable, str(ROOT / "bench" / "phase4" / "cluster.py"), "up", "--rtt", "0.5"], cwd=ROOT,
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    (base / "cluster-up.log").write_text(up.stdout)
    if up.returncode != 0:
        log("cluster up failed; see cluster-up.log")
        (base / "DONE").write_text("FAILED: cluster up\n")
        return 2
    ids = cluster.containers()
    verdict = {"criterion": {"gateMaxMB": 64, "gateGrowthMB": 8, "growthFromSeconds": GROWTH_FROM_S,
                             "controlLeakMB": 256}, "cases": {}}
    gate_ok, gate_failed = True, False
    for name, workload, clients, threshold, duration, kind in CASES:
        if kind == "control" and not gate_ok:
            log(f"{name}: not run (a gate run failed)")
            continue
        samples, start, end, kills, conn, failed = one_case(base, ids, log, name, workload, clients, threshold, duration)
        if kind == "gate":
            if start is None:  # no driver result: the run cannot pass
                j = {"pass": False, "inconclusive": True, "checks": {"driver result": {"ok": False}}}
            else:
                j = judge_gate(samples, start, end, kills, conn, failed)
            gate_ok = gate_ok and j["pass"]
            gate_failed = gate_failed or (not j["pass"] and not j["inconclusive"])
        else:
            j = judge_control(samples, kills)
        j.update(workload=workload, clients=clients, prepareThreshold=threshold, measuredSeconds=duration)
        verdict["cases"][name] = j
        log(f"{name}: " + (("PASS" if j["pass"] else "INCONCLUSIVE" if j["inconclusive"] else "FAIL")
                           if kind == "gate" else
                           ("leak shown" if j["leak shown"] else "LEAK NOT SHOWN")))
        (base / "gate.json").write_text(json.dumps(verdict, indent=1) + "\n")
    controls = [c for n, c in verdict["cases"].items() if n.startswith("control")]
    if gate_failed:
        result = "FAIL"
    elif not gate_ok:
        result = "INCONCLUSIVE"  # counts as a failure
    elif len(controls) == 2 and all(c["leak shown"] for c in controls):
        result = "PASS"
    else:
        result = "INCONCLUSIVE"
    verdict["result"] = result
    (base / "gate.json").write_text(json.dumps(verdict, indent=1) + "\n")
    log(f"leak gate: {result}")
    (base / "DONE").write_text(result + "\n")
    return 0 if result == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
