#!/usr/bin/env python3
"""A short check, before a calibration session, that the pre-run RTT verification holds at one RTT (about 25 min).

    nohup python3 bench/phase4/rtt_validation.py --rtt 0.1 > bench-runs/rtt-validation.out 2>&1 &

Brings the pinned cluster up at the RTT (cluster.py up), then alternates standalone pre-run checks
(`cluster.py verify --retune`, as run.sh calls it) with short harness runs (run.sh: 9 clients, 30 s warm-up +
60 s measured, one repetition, local execution on, unnamed statements), each of which makes its own pre-run
check and records the RTT after the run in its manifest (rttChecks).

Pass criterion, stated before the first run: every pre-run check passes, each after at most one netem retune;
the ping tolerance stays +-10%. The first check that still fails after its retune ends the validation (FAIL).
A harness run that fails for any other reason also ends it (FAIL, other), to be reported.
Writes bench-runs/rtt-validation-<stamp>/: progress.log, summary.json, harness/ (the runs), and DONE.
"""
import argparse
import datetime
import json
import os
import pathlib
import re
import statistics
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
RUN = ROOT / "bench" / "calibration" / "run.sh"
CLUSTER = ROOT / "bench" / "phase4" / "cluster.py"
RETUNE_MARK = "netem: only the RTT is off; tuning once more"
WORKLOADS = ["point/point-read", "twopc/twopc-1x2", "reference/ref-read", "scan-8/scan", "point/point-write",
             "twopc/twopc-3"]
STANDALONE_PER_RUN = 3


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--rtt", default="0.1")
    a = p.parse_args()
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    base = ROOT / "bench-runs" / f"rtt-validation-{stamp}"
    (base / "harness").mkdir(parents=True)
    summary = {"rttMs": float(a.rtt), "criterion": "every pre-run check passes, each after at most one netem "
               "retune; ping tolerance +-10%", "checks": [], "runs": []}

    def log(text):
        line = f"{datetime.datetime.now(datetime.timezone.utc):%Y-%m-%dT%H:%M:%SZ} {text}"
        print(line, flush=True)
        with (base / "progress.log").open("a") as f:
            f.write(line + "\n")

    def finish(result):
        retunes = sum(c["retuned"] for c in summary["checks"])
        summary.update(result=result, preRunChecks=len(summary["checks"]), retunes=retunes)
        after = [r["afterRunMs"] for r in summary["runs"] if r.get("afterRunMs") is not None]
        if after:
            summary["afterRunOverallMedianMs"] = {"min": min(after), "max": max(after),
                                                  "median": round(statistics.median(after), 4)}
        (base / "summary.json").write_text(json.dumps(summary, indent=1) + "\n")
        log(f"rtt validation: {result}; {len(summary['checks'])} pre-run checks, {retunes} retunes")
        (base / "DONE").write_text(f"{result}\n")
        return 0 if result == "PASS" else 1

    commit = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    log(f"rtt validation at {a.rtt} ms, commit {commit}")
    up = subprocess.run([sys.executable, str(CLUSTER), "up", "--rtt", a.rtt], cwd=ROOT, stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT, text=True)
    (base / "cluster-up.log").write_text(up.stdout)
    summary["clusterUpRetuned"] = RETUNE_MARK in up.stdout
    if up.returncode != 0:
        log("cluster up failed; see cluster-up.log")
        return finish("FAIL: cluster up")
    log("cluster up and verified" + (" (after one retune)" if summary["clusterUpRetuned"] else ""))

    def check(kind, out, ok):
        env = json.loads((ROOT / "bench-runs" / "env" / "current.json").read_text())
        retuned = RETUNE_MARK in out
        summary["checks"].append({"kind": kind, "ok": ok, "retuned": retuned, "environment": env["createdAt"],
                                  "medianMs": {k: p["medianMs"] for k, p in env["ping"].items()},
                                  "retune": env.get("retune")})
        log(f"pre-run check ({kind}): " + ("ok" if ok else "REFUSED after one retune" if retuned else "FAILED")
            + (", after one retune" if retuned and ok else "")
            + "; medians " + " ".join(f"{v:g}" for v in summary["checks"][-1]["medianMs"].values()))
        return ok

    for w in WORKLOADS:
        for _ in range(STANDALONE_PER_RUN):
            v = subprocess.run([sys.executable, str(CLUSTER), "verify", "--retune"], cwd=ROOT, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, text=True)
            if not check("standalone", v.stdout, v.returncode == 0):
                return finish("FAIL")
        out = base / "harness" / w.replace("/", "-")
        env = dict(os.environ, CLUSTER="phase4", ENTRY="workers", CLIENTS="9", REPS="1", WARMUP="30", DURATION="60",
                   ONLY=f"^{re.escape(w)}$", OUT=str(out), LOCAL_EXEC="on", PREPARE_THRESHOLD="0")
        proc = subprocess.run(["bash", str(RUN)], env=env, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True)
        out.mkdir(parents=True, exist_ok=True)
        (out / "harness.log").write_text(proc.stdout)
        if proc.returncode == 3:
            check(f"harness {w}", proc.stdout, False)
            return finish("FAIL")
        check(f"harness {w}", proc.stdout, True)
        manifests = sorted(out.glob("*/runs/**/manifest.json"))
        rc = json.loads(manifests[0].read_text()).get("rttChecks") if manifests else None
        after = rc["afterRun"]["overallMedianMs"] if rc and rc.get("afterRun") else None
        summary["runs"].append({"workload": w, "exit": proc.returncode, "afterRunMs": after,
                                "afterRunMedianMs": rc["afterRun"]["medianMs"] if after is not None else None})
        log(f"run {w}: harness exit {proc.returncode}; RTT after the run (overall median) "
            + (f"{after:g} ms" if after is not None else "not recorded"))
        if proc.returncode != 0:
            return finish("FAIL, other: a harness run failed for another reason")
    return finish("PASS")


if __name__ == "__main__":
    sys.exit(main())
