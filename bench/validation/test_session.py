#!/usr/bin/env python3
"""Tests of bench/validation/session.py with a fake harness (no cluster, no driver): the probe ladder and its caps,
the plateau, the interleaving, the slot-cap re-measure, the diagnostic runs and fail-fast."""
import argparse
import json
import pathlib
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import session as vs  # noqa: E402

C_PROFILE = {"statements": {"unrouted_read": 0.0, "unrouted_write": 0.0},
             "touches": {"unrouted_read": {"w1": 0, "w2": 0, "w3": 0}, "unrouted_write": {"w1": 0, "w2": 0, "w3": 0}}}
A_PROFILE = {"statements": {"unrouted_read": 0.02, "unrouted_write": 0.0},
             "touches": {"unrouted_read": {"w1": 0.2, "w2": 0.22, "w3": 0.22},
                         "unrouted_write": {"w1": 0, "w2": 0, "w3": 0}}}


def args(**kw):
    a = argparse.Namespace(rtt="0.5", points=[1.25], offset=0, reps=3, steps=(9, 18, 33, 66, 129), warmup=120,
                           duration=300, probe_warmup=30, probe_duration=60, jobs=4, local=True, scale=1)
    for k, v in kw.items():
        setattr(a, k, v)
    return a


class Fake(vs.Session):
    """run.sh replaced: throughput by layout and clients, backend peaks, and failures on demand."""

    def __init__(self, a, base, tp, peaks=None, fail=None):
        super().__init__(a, base)
        self.tp, self.peaks, self.fail = tp, peaks or {}, fail
        self.calls = []
        self.n = 0

    def distributions(self, s):
        self.calls.append(("distributions", s))

    def profile(self, s, layout):
        return C_PROFILE if layout == "C" else A_PROFILE

    def harness(self, cmd, out, **env):
        env = {k: str(v) for k, v in env.items()}
        self.calls.append((cmd, env.get("LAYOUT"), env.get("CLIENTS"), env.get("REP"), env.get("LOCAL_EXEC"),
                           env.get("DURATION")))
        out.mkdir(parents=True, exist_ok=True)
        if cmd != "measure":
            return 0, "C load 1 s: load: ok\nA load 1 s: load: ok\n"
        self.n += 1
        d = out / f"run{self.n}"
        d.mkdir()
        layout, clients, dur, le = env["LAYOUT"], int(env["CLIENTS"]), int(env["DURATION"]), env["LOCAL_EXEC"]
        peak = self.peaks.get((layout, clients, int(env["DURATION"])), 50)
        manifest = {"cluster": {"nodes": {"w1": {"counterSettings": {"citus.enable_local_execution": le}}},
                                "emulation": {"emulated": True}, "errors": []}, "emulated": True,
                    "counters": {"before": {"errors": []}, "after": {"errors": []}},
                    "clusterCpu": {"valid": False, "saturatedNodes": [], "errors": []},
                    "entryShares": {"uniform": True, "maxShareDeviation": 0.0},
                    "backendPeak": {"peak": {"worker1": peak, "worker2": 10, "worker3": 10}}}
        ok = not (self.fail and self.fail == (layout, clients, le))
        counts = {"ok": ok, "failed": 0, "measuredSeconds": dur}
        result = {"throughput": {"failed": 0, "committedPerSecond": self.tp(layout, clients)}, "measuredSeconds": dur,
                  "driverCpu": {"overLimit": False}}
        for name, obj in (("manifest", manifest), ("counts", counts), ("result", result)):
            (d / f"{name}.json").write_text(json.dumps(obj))
        return (0 if ok else 1), f"run: {d}\n"


def tp(layout, clients):
    # C rises to 33 clients and then flattens; A is capped at 9 (amendment 11, point 8)
    return {"C": {9: 900.0, 18: 1500.0, 33: 1800.0, 66: 1810.0, 129: 1790.0}, "A": {9: 1200.0}}[layout][clients]


def new(**kw):
    base = pathlib.Path(tempfile.mkdtemp())
    return Fake(args(), base, **kw)


def measures(s):
    return [c for c in s.calls if c[0] == "measure"]


def test_ladder_plateau_interleave_diagnostic():
    s = new(tp=tp)
    s.point(1.25)
    m = measures(s)
    probes = [(c[1], c[2]) for c in m if c[5] == "60" and c[4] == "on"]
    assert probes == [("C", "9"), ("C", "18"), ("C", "33"), ("C", "66"), ("C", "129"), ("A", "9")], probes
    rec = s.plan["pointsDone"]["1.25"]["layouts"]
    assert rec["C"]["plateau"] == 33 and rec["A"]["plateau"] == 9 and rec["A"]["clientCap"] == 9
    measured = [(c[1], c[2], c[3]) for c in m if c[5] == "300"]
    assert measured == [("C", "33", "1"), ("A", "9", "1"), ("A", "9", "2"), ("C", "33", "2"), ("C", "33", "3"),
                        ("A", "9", "3")], measured
    diag = [(c[1], c[2]) for c in m if c[4] == "off"]
    assert diag == [("C", "33"), ("A", "9")]
    assert s.calls[0] == ("distributions", 1.25) and s.calls[1][0] == "deploy"


def test_probe_over_slot_cap_stops_ladder():
    s = new(tp=tp, peaks={("C", 66, 60): 250})
    s.point(1.25)
    rec = s.plan["pointsDone"]["1.25"]["layouts"]["C"]
    assert rec["overCapStep"] == 66 and set(rec["probes"]) == {"9", "18", "33"} and rec["plateau"] == 33
    assert not any(c[1] == "C" and c[2] == "129" for c in measures(s))


def test_measured_over_slot_cap_remeasures_one_step_down():
    s = new(tp=tp, peaks={("C", 33, 300): 241})
    s.point(1.25)
    rec = s.plan["pointsDone"]["1.25"]["layouts"]["C"]
    assert rec["plateau"] == 18 and len(rec["superseded"]) == 3 and len(rec["measured"]) == 3 and not rec["gap"]
    assert all(r["clients"] == 18 for r in rec["measured"])


def test_failed_check_stops():
    s = new(tp=tp, fail=("A", 9, "on"))
    try:
        s.point(1.25)
    except vs.Stopped as e:
        assert "count check not ok" in str(e), e
    else:
        raise AssertionError("a failed count check must stop the session")
    # it stopped at A's first probe: nothing measured
    assert not any(c[5] == "300" for c in measures(s))


def test_vm_windows_enforced():
    try:
        vs.main(["--rtt", "0.5", "--warmup", "10"])
    except SystemExit as e:
        assert e.code == 2
    else:
        raise AssertionError("shortened windows must be refused on the VM")


if __name__ == "__main__":
    for name, f in sorted(globals().items()):
        if name.startswith("test_") and callable(f):
            f()
            print(f"ok {name}")
