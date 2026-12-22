#!/usr/bin/env python3
"""Adds a run's RTT and swap records to its manifest.json (called by run.sh after each run; recorded only).

    python3 rtt_record.py MANIFEST ENVIRONMENT AFTER_JSON "coordinator=0 worker1=0 ..."

ENVIRONMENT is the harness call's cluster verification record (environment.json), AFTER_JSON the output of
`cluster.py ping` after the run ("null" when it could not be taken). Adds to the manifest:
- rttChecks: the target RTT, the pre-run pings (with the netem retune, if any), the after-run pings, and at the
  native level (target 0, plan amendment 12) nativeSanity: whether the median over the pairs before or after the
  run lies outside 0.010-0.060 ms. That is a flag only: no run is refused or voided on it.
- swapAfterRun: each node's memory.swap.max after the run.
"""
import json
import statistics
import sys

NATIVE_RANGE_MS = (0.010, 0.060)  # plan amendment 12, point 6: flag only


def native_sanity(target_ms, pre_medians, post_median):
    """The native-level sanity flag (amendment 12, point 6); None at a netem level.

    >>> native_sanity(0.5, {"a-b": 0.5}, 0.5) is None
    True
    >>> native_sanity(0, {"a-b": 0.02, "a-c": 0.03, "b-c": 0.04}, 0.025)["flagged"]
    False
    >>> r = native_sanity(0, {"a-b": 0.02, "a-c": 0.07, "b-c": 0.08}, 0.03)
    >>> r["preMedianMs"], r["flagged"], r["outside"]
    (0.07, True, ['pre'])
    >>> native_sanity(0, {"a-b": 0.02}, 0.005)["outside"]
    ['post']
    >>> native_sanity(0, {"a-b": 0.02}, None)["flagged"]  # no after-run record: judged on the pre-run median
    False
    """
    if target_ms != 0:
        return None
    lo, hi = NATIVE_RANGE_MS
    pre = round(statistics.median(pre_medians.values()), 4) if pre_medians else None
    outside = [name for name, v in (("pre", pre), ("post", post_median)) if v is not None and not lo <= v <= hi]
    return {"rangeMs": list(NATIVE_RANGE_MS), "preMedianMs": pre, "postMedianMs": post_median,
            "outside": outside, "flagged": bool(outside),
            "rule": "plan amendment 12, point 6: the median over the pairs, before or after the run; flag only"}


def swap_values(text):
    """'coordinator=0 worker1=max worker2=' -> {'coordinator': '0', 'worker1': 'max', 'worker2': None}

    >>> swap_values("coordinator=0 worker1=max worker2= ")
    {'coordinator': '0', 'worker1': 'max', 'worker2': None}
    """
    return {k: (v or None) for k, _, v in (x.partition("=") for x in text.split())}


def record(manifest, env, after, swap_text):
    """The manifest with rttChecks and swapAfterRun added.

    >>> env = {"rttMs": 0, "createdAt": "t", "ok": True, "ping": {"a-b": {"medianMs": 0.03}}, "retune": None}
    >>> m = record({}, env, {"at": "u", "medianMs": {"a-b": 0.09}, "overallMedianMs": 0.09}, "w1=0")
    >>> m["rttChecks"]["nativeSanity"]["outside"], m["swapAfterRun"]
    (['post'], {'w1': '0'})
    >>> "nativeSanity" in record({}, dict(env, rttMs=0.5), None, "")["rttChecks"]
    False
    """
    pre = {k: p["medianMs"] for k, p in env["ping"].items()}
    checks = {
        "targetMs": env["rttMs"],
        "preRun": {"environment": env["createdAt"], "ok": env["ok"], "medianMs": pre, "retune": env.get("retune")},
        "afterRun": after,
        "rule": "preRun: the harness call's cluster verification (+-10% at a netem level), after at most one "
                "netem retune; afterRun: recorded only",
    }
    sanity = native_sanity(env["rttMs"], pre, after["overallMedianMs"] if after else None)
    if sanity is not None:
        checks["nativeSanity"] = sanity
    manifest["rttChecks"] = checks
    manifest["swapAfterRun"] = swap_values(swap_text)
    return manifest


def main():
    path, env_path, after_text, swap_text = sys.argv[1:5]
    after = json.loads(after_text) if after_text.startswith("{") else None
    with open(path) as f:
        manifest = json.load(f)
    with open(env_path) as f:
        env = json.load(f)
    with open(path, "w") as f:
        json.dump(record(manifest, env, after, swap_text), f, indent=2)


if __name__ == "__main__":
    main()
