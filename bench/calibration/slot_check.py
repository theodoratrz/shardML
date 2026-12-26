#!/usr/bin/env python3
"""Plan amendment 13's slot cap for the cells of one session (points 4 and 6).

    python3 bench/calibration/slot_check.py SESSION_DIR      prints JSON; exit 0 within the cap, 1 over it, 2 no runs

For every run under SESSION_DIR (session.py's measured/ and diagnostic/, and with --rates its idle/ and fixed-rate/,
plan amendment 16), a run is over the cap when a node's Postgres log (SESSION_DIR/docker-logs/, and after a resume
docker-logs-resume-*/, saved by session.py) holds a "too many clients" refusal inside the run's window
(startedAt to finishedAt), or, for a measured run only, when any worker's peak
client backends (manifest backendPeak) exceed 240 (0.8 of max_connections 300). Amendment 13 applies the peak to
measured runs (point 4) and refusals to measured and diagnostic windows (point 6); a diagnostic run's peak is
reported, not judged. Amendment 16's near-idle and fixed-rate runs are measured runs: peak and refusals are both
judged. A run with no backendPeak is judged on the refusals alone.
"""
import datetime
import json
import pathlib
import re
import sys

CAP = 240  # plan amendment 13, point 3: 0.8 of the pool of 300
KINDS = ("measured", "diagnostic", "idle", "fixed-rate")  # session.py's run directories (amendment 16's last two)
REFUSAL = re.compile(r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)(?:\.\d+)? UTC \[\d+\] FATAL:  sorry, too many clients already")


def refusals(lines):
    """(node, UTC time) of every refusal in a node's log lines.

    >>> refusals(["2026-12-22T04:24:05.7Z 2026-12-22 04:24:05.728 UTC [243636] FATAL:  sorry, too many clients already",
    ...           "2026-12-22 04:24:06.000 UTC [1] LOG:  checkpoint starting"])
    [datetime.datetime(2026, 12, 22, 4, 24, 5, tzinfo=datetime.timezone.utc)]
    """
    out = []
    for line in lines:
        m = REFUSAL.search(line)
        if m:
            out.append(datetime.datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=datetime.timezone.utc))
    return out


def judge(manifest, refusal_times, peak_counts=True):
    """One run's verdict.

    >>> t = lambda s: datetime.datetime.fromisoformat(s)
    >>> m = {"startedAt": "2026-12-22T04:00:00Z", "finishedAt": "2026-12-22T04:05:00Z",
    ...      "backendPeak": {"peak": {"coordinator": 5, "worker1": 200, "worker2": 241, "worker3": 10}}}
    >>> judge(m, {})["over"], judge(m, {})["maxWorkerPeak"]
    (True, 241)
    >>> m["backendPeak"]["peak"]["worker2"] = 240
    >>> judge(m, {"worker3": [t("2026-12-22T04:06:00+00:00")]})["over"]  # a refusal outside the window
    False
    >>> r = judge(m, {"worker3": [t("2026-12-22T04:01:00+00:00")]}); r["over"], r["refusals"]
    (True, {'worker3': 1})
    >>> judge(dict(m, backendPeak=None), {})["maxWorkerPeak"] is None
    True
    >>> m["backendPeak"]["peak"]["worker2"] = 269  # a diagnostic run: its peak is reported, not judged
    >>> r = judge(m, {}, peak_counts=False); r["over"], r["maxWorkerPeak"]
    (False, 269)
    """
    start = datetime.datetime.fromisoformat(manifest["startedAt"].replace("Z", "+00:00"))
    end = datetime.datetime.fromisoformat(manifest["finishedAt"].replace("Z", "+00:00"))
    peak = (manifest.get("backendPeak") or {}).get("peak")
    worst = max((v for k, v in peak.items() if k.startswith("worker")), default=None) if peak else None
    counts = {node: sum(start <= x <= end for x in times) for node, times in refusal_times.items()}
    counts = {k: v for k, v in counts.items() if v}
    return {"maxWorkerPeak": worst, "refusals": counts,
            "over": bool(counts) or (peak_counts and worst is not None and worst > CAP)}


def main(argv):
    if len(argv) != 2:
        sys.exit(__doc__)
    base = pathlib.Path(argv[1])
    times = {}
    for log in sorted(base.glob("docker-logs*/*.log")):  # docker-logs/, and a resumed part's (amendment 17)
        node = re.sub(r"^shardml-bench-|-\d+\.log$", "", log.name)
        times.setdefault(node, []).extend(refusals(log.read_text(errors="replace").splitlines()))
    runs = []
    for kind in KINDS:
        for m in sorted((base / kind).glob("*/runs/**/manifest.json")):
            v = judge(json.loads(m.read_text()), times, peak_counts=(kind != "diagnostic"))
            runs.append({"kind": kind, "manifest": str(m.relative_to(base)), **v})
    result = {"cap": CAP, "logsFound": sorted(times), "runs": runs, "over": any(r["over"] for r in runs),
              "rule": "plan amendment 13, points 4 and 6: a worker's peak client backends above 240 in a measured "
                      "run (amendment 16's near-idle and fixed-rate runs included), or a \"too many clients\" "
                      "refusal in any run's window"}
    print(json.dumps(result, indent=2))
    if not runs:
        return 2
    return 1 if result["over"] else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
