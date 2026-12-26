#!/usr/bin/env python3
"""session.py's fixed-rate mode (plan amendments 16 and 17) without a cluster: a stub harness writes fake run
records. Checks the order of the steps, that a passing session runs them all, that a step rejected by the rate check
is recorded and the session goes on, that any other failed check stops it, and the resume of a stopped session.

    python3 bench/calibration/test_session_rates.py
"""
import json
import pathlib
import shutil
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import session  # noqa: E402
import test_fit  # noqa: E402

RATES = json.loads((HERE / "rates.json").read_text())


def fake_records(out, workload, rate, reps, achieved_ratio=1.0, failed=0):
    """One harness records directory with `reps` runs, shaped like run.sh's."""
    records = out / f"records-{workload.replace('/', '-')}-{rate}"
    mt = test_fit.model("point_read", "calib_point")
    for rep in range(1, reps + 1):
        entry = {n: 1000.0 for n in session.fit.NODES}
        cpu = {n: 10.0 for n in session.fit.NODES + ("coordinator",)}
        m = test_fit.manifest(mt, entry, 0.5, "on", True, cpu, True, 0.0)
        m["clusterCpu"]["saturatedNodes"] = []
        d = records / "runs" / "w" / "s" / "workers" / f"open-c9-r{rate}" / "defaults-k0" / f"seed-1-rep-{rep}"
        test_fit.write_run(d, m, 3000, 300)
        (d / "result.json").write_text(json.dumps({
            "mode": "open", "targetRate": rate, "measuredSeconds": 300,
            "throughput": {"failed": failed, "offeredPerSecond": float(rate),
                           "achievedPerSecond": rate * (achieved_ratio if rep == reps else 1.0)}}))
    return records


def run(tmp, steps, bad=None, plan=None, calls=None):
    """A Session whose harness is a stub; `bad` = (step index, kind) makes that step fail (index over all calls)."""
    base = tmp / "session"
    base.mkdir(exist_ok=True)
    s = session.Session("0.5", base, (), 3)
    calls = [] if calls is None else calls

    def harness(workload, clients, reps, warmup, duration, out, local_exec="on", rate=None):
        i = len(calls)
        calls.append((workload, clients, reps, warmup, duration, rate, out.name, local_exec))
        kind = bad[1] if bad and bad[0] == i else None
        if kind == "exit":
            return 1, fake_records(out, workload, rate, reps)
        return 0, fake_records(out, workload, rate, reps, achieved_ratio=0.94 if kind == "rate" else 1.0,
                               failed=1 if kind == "failed" else 0)
    s.harness = harness
    failed, rejected = s.run_rates(steps, plan)
    return failed, rejected, calls, json.loads((base / "plan.json").read_text())


def main():
    steps = session.rate_steps(RATES, "0.5")
    assert len(steps) == 1 + 13 * 2, len(steps)
    assert steps[0] == ("idle", "point/point-read", 3, 3, "idle"), steps[0]
    assert [s[1] for s in steps[1:3]] == ["point/point-read"] * 2 and steps[1][3] < steps[2][3]
    assert "reference/ref-join" not in {s[1] for s in steps}
    for lv in ("0.5", "2", "0"):
        assert len(session.rate_steps(RATES, lv)) == 27, lv
    print("ok   steps: idle first, then 13 workloads x 2 rates in the harness's order, at every level")
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="session-rates-"))
    try:
        (tmp / "all").mkdir()
        failed, rejected, calls, plan = run(tmp / "all", steps)
        assert failed == [] and rejected == [] and len(calls) == 27, (failed, len(calls))
        assert all(st["status"] == "ok" for st in plan["steps"]) and plan["rejectionRule"] == "plan amendment 17"
        assert all(c[2:5] == (3, 120, 300) and c[7] == "on" for c in calls)
        assert calls[0][5] == 3 and calls[0][6] == "idle" and calls[1][6] == "fixed-rate"
        assert all(r["achievedOverOffered"] == 1.0 for st in plan["steps"] for r in st["runs"])
        print("ok   a clean session: 27 harness calls, 3 reps of 120 + 300 s, local execution on, all checked")
        (tmp / "rate").mkdir()
        failed, rejected, calls, plan = run(tmp / "rate", steps, bad=(5, "rate"))
        assert failed == [] and len(calls) == 27, (failed, len(calls))
        assert rejected == [f"{steps[5][1]} rate {steps[5][3]}"], rejected
        st = plan["steps"][5]
        assert st["status"] == "rejected" and not st["failures"] and "0.94" in st["rejections"][0], st
        assert [x["status"] for x in plan["steps"]].count("ok") == 26
        print(f"ok   a step at 0.94 of its offered rate is rejected, recorded, and the session runs all 27: {rejected}")
        for kind, what in (("failed", "failed transactions"), ("exit", "harness exit 1")):
            d = tmp / kind
            d.mkdir()
            failed, rejected, calls, plan = run(d, steps, bad=(5, kind))
            assert len(calls) == 6 and len(failed) == 1 and what in failed[0], (kind, len(calls), failed)
            assert plan["steps"][-1]["failures"] and plan["steps"][-1]["status"] == "failed", plan["steps"][-1]
            print(f"ok   stops after the 6th of 27 steps on {kind}: {failed[0][:100]}")
        # the resume: a session stopped at step 7 by the rate check under amendment 16's fail-fast, as at 2 ms
        d = tmp / "resume"
        d.mkdir()
        _, _, calls, plan = run(d, steps[:7], bad=(6, "rate"))
        base = d / "session"
        for st in plan["steps"]:  # amendment 16's plan.json: no status, the rate failures among the failures
            st["failures"] = st.pop("rejections")
            del st["status"]
        del plan["rejectionRule"]
        (base / "plan.json").write_text(json.dumps(plan))
        (base / "DONE").write_text("STOPPED: scan-4/scan rate 980: ...")
        for bad_from in (7, 9):
            try:
                session.resume_plan(base, steps, bad_from)
                raise AssertionError(f"resumed from step {bad_from}")
            except ValueError as e:
                print(f"ok   refuses to resume from step {bad_from}: {e}")
        resumed = session.resume_plan(base, steps, 8)
        assert [x["status"] for x in resumed["steps"]] == ["ok"] * 6 + ["rejected"], resumed["steps"]
        failed, rejected, calls2, plan2 = run(d, steps, plan=resumed)
        assert failed == [] and len(calls2) == 20 and len(plan2["steps"]) == 27, (failed, len(calls2))
        assert calls2[0][0] == steps[7][1] and calls2[0][5] == steps[7][3], calls2[0]
        assert rejected == [f"{steps[6][1]} rate {steps[6][3]}"], rejected
        print(f"ok   resume from step 8: steps 1-6 kept ok, step 7 rejected, 20 more harness calls, 27 recorded")
        # a recorded step that failed another check cannot be resumed past
        d = tmp / "resume-bad"
        d.mkdir()
        _, _, _, plan = run(d, steps[:7], bad=(3, "failed"))
        try:
            session.resume_plan(d / "session", steps, len(plan["steps"]) + 1)
            raise AssertionError("resumed past a failed check")
        except ValueError as e:
            print(f"ok   refuses to resume past a check other than the rate check: {str(e)[:90]}")
        try:
            session.resume_plan(d / "session", session.rate_steps(RATES, "2"), len(plan["steps"]) + 1)
            raise AssertionError("resumed with another level's steps")
        except ValueError as e:
            print(f"ok   refuses another level's steps: {e}")
        print("test_session_rates.py: ok")
    finally:
        shutil.rmtree(tmp)


if __name__ == "__main__":
    main()
