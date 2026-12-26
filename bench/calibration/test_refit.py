#!/usr/bin/env python3
"""refit.py on synthetic data only: the first fit's 42 closed-loop cells (test_fit's tree) plus three fake
amendment 16 sessions whose CPU is generated from known per-level costs and a known background per node. Checks
that the refit recovers both, computes the 39 adequacy values and the closed-loop comparison, reports an adequacy
failure without stopping, applies amendment 17 to steps rejected by the rate check (not fitted, gaps, missing
costs, a level without background), and that every pre-fit check stops it.

    python3 bench/calibration/test_refit.py
"""
import json
import pathlib
import random
import shutil
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import fit  # noqa: E402
import refit  # noqa: E402
import session  # noqa: E402
import test_fit  # noqa: E402

SESSIONS = {"0.5": "rtt0.5-20270101T000000Z", "2": "rtt2-20270102T000000Z", "native": "rtt0-20270103T000000Z"}
TRUE = {  # CPU-seconds per operation, per level: different at each level, as the refit allows
    "0.5": dict(c_read=200e-6, c_write=150e-6, c_shard=90e-6, c_stmt_scan=140e-6, c_ref_read=80e-6,
                c_ref_write=120e-6, c_plan=35e-6, c_2pc=160e-6),
    "2": dict(c_read=210e-6, c_write=155e-6, c_shard=95e-6, c_stmt_scan=145e-6, c_ref_read=85e-6,
              c_ref_write=130e-6, c_plan=36e-6, c_2pc=210e-6),
    "native": dict(c_read=170e-6, c_write=140e-6, c_shard=85e-6, c_stmt_scan=130e-6, c_ref_read=75e-6,
                   c_ref_write=110e-6, c_plan=30e-6, c_2pc=140e-6),
}
BG = {"0.5": dict(worker1=0.031, worker2=0.029, worker3=0.034, coordinator=0.042),
      "2": dict(worker1=0.030, worker2=0.032, worker3=0.028, coordinator=0.041),
      "native": dict(worker1=0.027, worker2=0.026, worker3=0.029, coordinator=0.040)}
RTT = {"0.5": 0.5, "2": 2.03, "native": 0.02}


def write_run(d, m, executed, offered, achieved):
    d.mkdir(parents=True)
    (d / "manifest.json").write_text(json.dumps(m))
    (d / "counts.json").write_text(json.dumps({"ok": True, "failed": 0, "executed": executed,
                                               "measuredSeconds": 300, "emulated": False}))
    (d / "result.json").write_text(json.dumps({"mode": "open", "measuredSeconds": 300, "throughput": {
        "failed": 0, "offeredPerSecond": offered, "achievedPerSecond": achieved}}))


def build_level(root, level, rates, rng, noise, inflate=None, reject=(), statuses=False):
    """reject: (workload, rate) steps whose rep 2 runs at 0.9 of its offered rate; statuses: plan.json and DONE
    as amendment 17's session.py writes them."""
    sdir = root / SESSIONS[level]
    truth = [TRUE[level][p] for p in refit.PARAMS]
    steps = session.rate_steps(rates, refit.RATES_KEY[level])
    plan = {"rtt": refit.RATES_KEY[level], "amendment": 16, "localExecution": "on", "prepareThreshold": 0,
            "reps": 3, "warmup": 120, "duration": 300, "steps": []}
    for i, (kind, workload, clients, rate, sub) in enumerate(steps):
        wdir, schema = refit.paths_of(workload)
        mt = test_fit.model(wdir, schema)
        block = sdir / sub / f"2027010{i:02d}T000000Z-keys1000000-rtt{refit.RATES_KEY[level]}"
        for rep in (1, 2, 3):
            executed = int(rate * 300 * rng.uniform(0.98, 1.02))
            stmts = executed * sum(mt["statements"].values())
            shares = [1 / 3 + rng.uniform(-0.01, 0.01) for _ in range(2)]
            shares.append(1 - sum(shares))
            entry = dict(zip(fit.NODES, (s * stmts for s in shares)))
            dev = max(abs(s - 1 / 3) for s in shares)
            rows = fit.regressors({"modelTouches": mt, "entryShares": {"targets": [
                {"target": f"127.0.0.1:{p}", "statements": entry[n]} for p, n in fit.PORT_NODE.items()]}},
                executed, 0.0)
            cpu = {}
            for n in fit.NODES:
                work = 0.0 if kind == "idle" else sum(a * t for a, t in zip(rows[n][refit.FIRST_COLUMNS], truth))
                if inflate and inflate[:2] == (level, refit.short(workload)) and rate == inflate[2]:
                    work *= 2.5  # load-dependent: only one of the two rates, so no single cost absorbs it
                cpu[n] = (BG[level][n] * 300 + work) * (1 + rng.gauss(0, noise))
            cpu["coordinator"] = BG[level]["coordinator"] * 300 * (1 + rng.gauss(0, noise))
            m = test_fit.manifest(mt, entry, RTT[level], "on", True, cpu, dev <= 0.02, dev)
            d = block / "runs" / wdir / schema / "workers" / f"open-c{clients}-r{rate}" / "defaults-k0" \
                / f"seed-1-rep-{rep}"
            rejected = (refit.short(workload), rate) in reject
            write_run(d, m, executed, executed / 300, executed / 300 * (0.9 if rejected and rep == 2 else 1.0))
        plan["steps"].append({"kind": kind, "workload": workload, "clients": clients, "rate": rate})
        if statuses:
            plan["steps"][-1]["status"] = "rejected" if (refit.short(workload), rate) in reject else "ok"
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "plan.json").write_text(json.dumps(plan))
    n = len(steps)
    (sdir / "DONE").write_text((f"{n} of {n} steps run; {n - len(reject)} ok, {len(reject)} rejected by the rate "
                                f"check (amendment 17, not fitted)" if statuses else f"{n} of {n} steps ok")
                               + "; netem retunes before runs: 0\n")


def build(root, rates, seed=11, noise=0.003, inflate=None, reject=None, statuses=()):
    """reject: {level: {(workload, rate), ...}}; statuses: the levels written as amendment 17's session.py does."""
    test_fit.build(root)  # the first fit's 42 closed-loop cells
    rng = random.Random(seed)
    for level in refit.LEVELS:
        build_level(root, level, rates, rng, noise, inflate, (reject or {}).get(level, ()), level in statuses)


def step_dir(root, level, wdir, rate=None, rep=1):
    pat = f"*/*/runs/{wdir}/*/workers/open-c*-r{rate if rate is not None else '*'}/*/seed-1-rep-{rep}"
    return next((root / SESSIONS[level]).glob(pat))


def expect_stop(root, rates, mutate, what, sessions=SESSIONS):
    mutate(root)
    try:
        refit.load(root, dict(sessions), rates)
    except refit.Stop as e:
        print(f"ok   stops: {what} ({str(e).splitlines()[0][:90]})")
        return
    raise AssertionError(f"did not stop: {what}")


def edit_json(path, change):
    d = json.loads(path.read_text())
    change(d)
    path.write_text(json.dumps(d))


def main():
    rates = json.loads(refit.RATES.read_text())
    base = pathlib.Path(tempfile.mkdtemp(prefix="refit-test-"))
    try:
        root = base / "good"
        build(root, rates)
        rep = refit.run_refit(root, SESSIONS, rates, resamples=300)
        for lv in refit.LEVELS:
            L = rep["levels"][lv]
            assert L["fittedRows"] == 234, L["fittedRows"]
            for p in refit.PARAMS:
                e, t = L["estimates"][p], TRUE[lv][p] * 1e6
                rel = abs(e["value"] - t) / t
                assert rel < 0.05, (lv, p, e["value"], t)
                assert e["low"] <= e["value"] <= e["high"], (lv, p, e)
            worst = max(abs(L["estimates"][p]["value"] - TRUE[lv][p] * 1e6) / (TRUE[lv][p] * 1e6)
                        for p in refit.PARAMS)
            for n, v in BG[lv].items():
                assert abs(L["background"][n]["cpuSecondsPerSecond"] - v) / v < 0.01, (lv, n)
            assert len(L["adequacy"]) == 13 and all(a["passed"] for a in L["adequacy"].values())
            print(f"ok   level {lv}: 8 costs within {worst:.2%} of the truth, intervals contain them; background "
                  f"per node within 1%; 13 adequacy values, all pass")
        assert rep["adequacy"]["pairs"] == 39 and rep["adequacy"]["passed"] and not rep["adequacy"]["failed"]
        cl = rep["closedLoop"]
        assert len(cl) == 42 and sum(c["fitted"] for c in cl) == 39, len(cl)
        c0 = cl[0]
        ys = [v for n in fit.NODES for v in c0["perWorker"][n]["measured"]]
        ps = [v for n in fit.NODES for v in c0["perWorker"][n]["predicted"]]
        assert abs(c0["predictedOverMeasured"] - sum(ps) / sum(ys)) < 1e-12
        assert rep["firstFit"]["estimates"]["c_bg"]["value"] > 0
        print("ok   report: 39 adequacy pairs, 42 closed-loop cells (39 fitted, ref-join's 3), first fit alongside")
        # noiseless: exact recovery
        exact = base / "exact"
        build(exact, rates, noise=0.0)
        rep_e = refit.run_refit(exact, SESSIONS, rates, resamples=5)
        for lv in refit.LEVELS:
            for p in refit.PARAMS:
                v, t = rep_e["levels"][lv]["estimates"][p]["value"], TRUE[lv][p] * 1e6
                assert abs(v - t) / t < 1e-6, (lv, p, v, t)
            assert max(a["value"] for a in rep_e["levels"][lv]["adequacy"].values()) < 1e-6
        print("ok   noiseless data: every cost recovered to 1e-6 at every level, adequacy values 0")
        # an inadequate workload: reported, not a stop
        bad = base / "inadequate"
        build(bad, rates, inflate=("2", "ref-write", 49))
        rep_b = refit.run_refit(bad, SESSIONS, rates, resamples=50)
        failed = {(f["level"], f["workload"]) for f in rep_b["adequacy"]["failed"]}
        assert ("2", "ref-write") in failed and not rep_b["adequacy"]["passed"], failed
        assert "no second refit" in refit.text(rep_b)
        print(f"ok   an inadequate workload is reported, not a stop: failed pairs {sorted(failed)}")
        # amendment 17: one rejected step at 2 ms, both ref-write steps rejected at native
        rj = base / "rejected"
        rej = {"2": {("scan-4", 941)}, "native": {("ref-write", 67), ("ref-write", 160)}}
        build(rj, rates, reject=rej, statuses=("2", "native"))
        rep_r = refit.run_refit(rj, SESSIONS, rates, resamples=300)
        L2, L0 = rep_r["levels"]["2"], rep_r["levels"]["native"]
        assert L2["fittedRows"] == 225 and L0["fittedRows"] == 216, (L2["fittedRows"], L0["fittedRows"])
        assert [(x["workload"], x["rate"]) for x in L2["rejectedSteps"]] == [("scan-4", 941)], L2["rejectedSteps"]
        assert L2["rejectedSteps"][0]["runs"][1]["achievedOverOffered"] == 0.9
        assert not L2["adequacy"]["scan-4"]["gap"] and L2["adequacy"]["scan-4"]["passed"]
        for p in refit.PARAMS:
            t = TRUE["2"][p] * 1e6
            assert abs(L2["estimates"][p]["value"] - t) / t < 0.05, (p, L2["estimates"][p])
        assert L0["estimates"]["c_ref_write"]["missing"] and L0["estimates"]["c_ref_write"]["value"] is None
        assert all(not L0["estimates"][p]["missing"] for p in refit.PARAMS if p != "c_ref_write")
        assert L0["adequacy"]["ref-write"]["gap"] and not L0["adequacy"]["ref-write"]["passed"]
        assert rep_r["adequacy"]["gaps"] == [{"level": "native", "workload": "ref-write"}]
        assert not rep_r["adequacy"]["passed"] and not rep_r["adequacy"]["failed"]
        miss = [c["cell"] for c in rep_r["closedLoop"] if "missing" in c]
        assert miss == ["ref-write @ native, 9 clients"], miss
        txt = refit.text(rep_r)
        assert "GAP  native ref-write" in txt and "c_ref_write     missing" in txt and "NOT PASSED" in txt
        print("ok   amendment 17: a rejected step leaves 225 rows and accurate costs; both ref-write rates rejected "
              "at native make a gap, c_ref_write missing there, its closed-loop cell's prediction missing")
        # a rejected near-idle step: no background, the level is not fitted
        ri = base / "rejected-idle"
        build(ri, rates, reject={"0.5": {("point-read", 3)}}, statuses=("0.5",))
        rep_i = refit.run_refit(ri, SESSIONS, rates, resamples=20)
        L = rep_i["levels"]["0.5"]
        assert not L["fitted"] and L["estimates"] is None and len(L["rejectedSteps"]) == 1
        assert len(rep_i["adequacy"]["gaps"]) == 13 and not rep_i["adequacy"]["passed"]
        assert sum(1 for c in rep_i["closedLoop"] if c.get("missing") == "level not fitted") == 14
        assert "NOT FITTED" in refit.text(rep_i)
        print("ok   a rejected near-idle step: the level is not fitted, 13 gaps, its 14 closed-loop cells missing")
        # the stops
        def copy(name):
            d = base / name
            shutil.copytree(root, d)
            return d
        st = base / "statuses"
        build(st, rates, statuses=("2",))
        expect_stop(st, rates, lambda r: edit_json(step_dir(r, "2", "scan", rate=276, rep=2) / "result.json",
                    lambda d: d["throughput"].update(achievedPerSecond=0.94 * d["throughput"]["offeredPerSecond"])),
                    "a run at 0.94 that plan.json records as ok")
        expect_stop(copy("failed"), rates, lambda r: edit_json(step_dir(r, "native", "twopc_2") / "counts.json",
                    lambda d: d.update(failed=1)), "a failed transaction")
        expect_stop(copy("missing"), rates, lambda r: shutil.rmtree(step_dir(r, "0.5", "ref_write", rep=3)),
                    "a step with 2 runs")
        def seed2(r):
            d = step_dir(r, "native", "point_read", rate=1390, rep=1)
            d.rename(d.parent / "seed-2-rep-1")
        expect_stop(copy("seed"), rates, seed2, "a run with seed 2")
        expect_stop(copy("local"), rates, lambda r: edit_json(step_dir(r, "2", "point_write") / "manifest.json",
                    lambda d: d["cluster"]["nodes"]["worker3:5432"]["counterSettings"].update(
                        {"citus.enable_local_execution": "off"})), "local execution off")
        expect_stop(copy("sampler"), rates, lambda r: edit_json(step_dir(r, "0.5", "point_read", rate=3) /
                    "manifest.json", lambda d: d["clusterCpu"].update(valid=False)), "an invalid sampler (near-idle)")
        expect_stop(copy("amend"), rates, lambda r: edit_json(r / SESSIONS["2"] / "plan.json",
                    lambda d: d.update(amendment=15)), "plan.json not amendment 16")
        expect_stop(copy("steps"), rates, lambda r: edit_json(r / SESSIONS["native"] / "plan.json",
                    lambda d: d["steps"][4].update(rate=d["steps"][4]["rate"] + 1)), "steps not rates.json's")
        expect_stop(copy("done"), rates, lambda r: (r / SESSIONS["0.5"] / "DONE").write_text(
                    "STOPPED: fixed-rate scan-4/scan rep 2"), "DONE not every step ok")
        expect_stop(copy("record"), rates, lambda r: (r / SESSIONS["2"] / "RECORD").write_text("record"),
                    "a refit session labelled RECORD")
        expect_stop(copy("firstcells"), rates, lambda r: (r / fit._S2B / "RECORD").write_text("record"),
                    "a first-fit session labelled RECORD")
        expect_stop(copy("levels"), rates, lambda r: None, "a level missing",
                    sessions={k: v for k, v in SESSIONS.items() if k != "native"})
        print("test_refit.py: ok")
    finally:
        shutil.rmtree(base)


if __name__ == "__main__":
    main()
