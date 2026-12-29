#!/usr/bin/env python3
"""Tests of bench/validation/analyze.py on synthetic sessions against the committed ranking table (no cluster)."""
import json
import pathlib
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import analyze  # noqa: E402

TABLE = json.loads(analyze.RANKING.read_text())


def plan_of(throughputs, reps=3, gap=None):
    """A session plan.json with measured runs: throughputs {s: (C runs, A runs)}."""
    done = {}
    for s, (c, a) in throughputs.items():
        layouts = {}
        for l, runs in (("C", c), ("A", a)):
            layouts[l] = {"gap": gap == (s, l), "measured": [
                {"rep": i + 1, "clients": 33, "committedPerSecond": v, "uniform": True, "maxShareDeviation": 0.01,
                 "driverCpuMean": 0.2, "workerPeak": 60, "saturatedNodes": ["worker2:5432"],
                 "nodeCpu": {"worker1:5432": 0.5, "worker2:5432": 0.95, "worker3:5432": 0.6},
                 "hotKeys": [{"tenant": "1", "statements": 9}]}
                for i, v in enumerate(runs)], "superseded": [],
                "probes": {"9": 1.0, "18": 2.0, "33": 2.5}, "plateau": 33 if l == "A" else 18, "overCapStep": None}
        done[str(s)] = {"s": s, "offset": 0, "layouts": layouts}
    return {"rtt": "0.5", "offset": 0, "reps": reps, "points": list(throughputs), "pointsDone": done}


def close(a, b, tol):
    assert abs(a - b) <= tol, (a, b)


def test_clear_crossing():
    # C ahead at 1.0, A ahead from 1.2: the measured crossing is between 1.0 and 1.2, as P1 predicts (1.109)
    t = {1.0: ([1900, 1905, 1895], [1850, 1852, 1848]), 1.2: ([1800, 1802, 1798], [1850, 1851, 1849]),
         1.25: ([1780, 1782, 1778], [1851, 1853, 1850]), 1.3: ([1755, 1757, 1753], [1852, 1850, 1851]),
         1.4: ([1700, 1702, 1698], [1851, 1852, 1850])}
    rep = analyze.analyse(plan_of(t), TABLE, resamples=2000)
    assert all(p["decided"] for p in rep["points"])
    assert [p["measuredWinner"] for p in rep["points"]] == ["C", "A", "A", "A", "A"]
    assert rep["scores"]["P1"]["right"] == 5 and rep["scores"]["P1"]["minimumSubset"].startswith("5 of 5")
    assert rep["scores"]["P0"]["right"] == 3, rep["scores"]["P0"]   # P0: C at 1.2 and 1.25
    assert rep["scores"]["P0"]["h1Rule"] == "inconclusive"         # 3 of 5 is 60%: not under 60%
    # mean differences -50 at 1.0 and +50 at 1.2: s*_m = 1.1
    close(rep["measuredSStar"]["sStar"], 1.1, 1e-9)
    lo, hi = rep["measuredSStar"]["bootstrapCI"]
    assert 1.0 < lo <= 1.1 <= hi < 1.2, (lo, hi)
    assert rep["measuredSStar"]["shareWithCrossing"] == 1.0
    close(rep["predictedSStar"]["P1"], 1.109, 0.001)
    assert rep["h3Provisional"]["verdict"] == "success"
    # predicted bottlenecks from the table: the saturated worker2 is flagged where it is not the predicted one
    assert isinstance(rep["diagnostics"]["flaggedVsP1"], list)
    # amendment 20, point 3: A's plateau is its top step; a predicted bottleneck other than worker2 is unsaturated
    for p in rep["points"]:
        a, c = p["layouts"]["A"], p["layouts"]["C"]
        assert a["plateauAtTop"] and not c["plateauAtTop"] and a["topStep"] == 33
        for r in (a, c):
            for k, v in r["bottleneckCpu"].items():
                assert (k in r["bottleneckNotSaturated"]) == (not k.endswith("worker2")), (k, r)
        assert a["hotKeys"][0]["tenant"] == "1"
    assert "plateau at the top step (33): still rising" in analyze.text(rep)


def test_undecided_and_missing():
    t = {1.0: ([1900, 1700, 1800], [1810, 1790, 1800]), 1.2: ([1800, 1802, 1798], [1850, 1851, 1849]),
         1.25: ([1780, 1782, 1778], [1851, 1853, 1850]), 1.3: ([1755, 1757, 1753], [1852, 1850, 1851]),
         1.4: ([1700, 1702, 1698], [1851, 1852, 1850])}
    rep = analyze.analyse(plan_of(t, gap=(1.4, "A")), TABLE, resamples=2000)
    assert [m["s"] for m in rep["missing"]] == [1.4]
    assert [p["decided"] for p in rep["points"]] == [False, True, True, True]
    assert rep["scores"]["P1"]["undecided"] == [1.0]
    assert rep["scores"]["P1"]["minimumSubset"] == "inconclusive: 3 of 5 points decided"


def test_no_crossing():
    # A ahead everywhere: no measured crossing where P1 predicts one -> H3 (provisional) failure
    t = {s: ([1700, 1701, 1699], [1850, 1851, 1849]) for s in (1.0, 1.2, 1.25, 1.3, 1.4)}
    rep = analyze.analyse(plan_of(t), TABLE, resamples=500)
    assert rep["measuredSStar"]["sStar"] is None and rep["measuredSStar"]["bootstrapCI"] is None
    assert rep["scores"]["P1"]["right"] == 4 and rep["scores"]["P1"]["minimumSubset"].startswith("4 of 5: a near-miss")
    assert rep["h3Provisional"]["verdict"] == "failure"


def test_deterministic_and_outputs():
    t = {1.0: ([1900, 1905, 1895], [1850, 1852, 1848]), 1.2: ([1800, 1802, 1798], [1850, 1851, 1849]),
         1.25: ([1780, 1782, 1778], [1851, 1853, 1850]), 1.3: ([1755, 1757, 1753], [1852, 1850, 1851]),
         1.4: ([1700, 1702, 1698], [1851, 1852, 1850])}
    a = analyze.analyse(plan_of(t), TABLE, resamples=300)
    b = analyze.analyse(plan_of(t), TABLE, resamples=300)
    assert a == b
    d = pathlib.Path(tempfile.mkdtemp())
    (d / "session").mkdir()
    (d / "session" / "plan.json").write_text(json.dumps(plan_of(t)))
    assert analyze.main([str(d / "session"), str(d / "out")]) == 0
    for f in ("analysis.json", "analysis.txt", "figure.svg"):
        assert (d / "out" / f).stat().st_size > 0
    assert (d / "out" / "figure.svg").read_text().startswith("<svg")


def test_unknown_point():
    t = {1.05: ([1, 1, 1], [2, 2, 2])}
    try:
        analyze.analyse(plan_of(t), TABLE, resamples=10)
    except ValueError as e:
        assert "not in the ranking table" in str(e)
    else:
        raise AssertionError("an s outside the table must stop the analysis")


if __name__ == "__main__":
    for name, f in sorted(globals().items()):
        if name.startswith("test_") and callable(f):
            f()
            print(f"ok {name}")
