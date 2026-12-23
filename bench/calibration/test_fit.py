#!/usr/bin/env python3
"""fit.py on synthetic data only: a fake calibration tree with the 42 cells of the procedure, CPU generated from
known costs plus noise. Checks that the fit recovers the costs and that every stop of section 1 stops it.

    python3 bench/calibration/test_fit.py
"""
import json
import pathlib
import random
import shutil
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import fit  # noqa: E402

TRUE = {"c_bg": 0.02, "c_read": 40e-6, "c_write": 70e-6, "c_shard": 25e-6, "c_stmt_scan": 120e-6,
        "c_ref_read": 30e-6, "c_ref_write": 90e-6, "c_plan": 60e-6, "a_2pc": 80e-6, "b_2pc": 15e-6}
KINDS = ("routed_read", "routed_write", "unrouted_read", "unrouted_write", "reference_read", "reference_write")
THIRD = 1 / 3


def model(wdir, schema):
    t = {k: dict(w1=0.0, w2=0.0, w3=0.0) for k in KINDS}
    st = dict.fromkeys(KINDS, 0.0)
    part = dict(w1=0.0, w2=0.0, w3=0.0)
    if wdir in ("point_read", "ref_join"):
        t["routed_read"] = dict(w1=THIRD, w2=THIRD, w3=THIRD); st["routed_read"] = 1
    elif wdir == "point_write":
        t["routed_write"] = dict(w1=THIRD, w2=THIRD, w3=THIRD); st["routed_write"] = 1
    elif wdir == "scan":
        k = int(schema.rsplit("_", 1)[1]) / 3
        t["unrouted_read"] = dict(w1=k, w2=k, w3=k); st["unrouted_read"] = 1
    elif wdir == "twopc_1x2":
        t["routed_write"]["w1"] = 2; st["routed_write"] = 2
    elif wdir == "twopc_1x3":
        t["routed_write"]["w1"] = 3; st["routed_write"] = 3
    elif wdir == "twopc_2":
        t["routed_write"].update(w1=1, w2=1); st["routed_write"] = 2; part.update(w1=1, w2=1)
    elif wdir == "twopc_3":
        t["routed_write"] = dict(w1=1, w2=1, w3=1); st["routed_write"] = 3; part = dict(w1=1, w2=1, w3=1)
    elif wdir == "ref_read":
        t["reference_read"] = dict(w1=THIRD, w2=THIRD, w3=THIRD); st["reference_read"] = 1
    elif wdir == "ref_write":
        t["reference_write"] = dict(w1=1, w2=1, w3=1); st["reference_write"] = 1; part = dict(w1=1, w2=1, w3=1)
    return {"touches": t, "statements": st, "two_phase_participation": part}


def rtt_of(level, rng):
    return {"0.5": 0.5 + rng.uniform(-0.01, 0.01), "2": 2.03 + rng.uniform(-0.01, 0.01),
            "native": rng.uniform(0.018, 0.035)}[level]


def manifest(mt, entry, rtt, local_exec, with_rtt_checks, cpu, uniform, dev):
    pairs = dict.fromkeys(fit.PAIRS, rtt)
    m = {"modelTouches": mt,
         "entryShares": {"targets": [{"target": f"127.0.0.1:{p}", "statements": entry[n]}
                                     for p, n in fit.PORT_NODE.items()],
                         "uniform": uniform, "maxShareDeviation": dev},
         "cluster": {"errors": [], "emulation": {"emulated": False},
                     "nodes": {f"{n}:5432": {"counterSettings": {"citus.enable_local_execution": local_exec}}
                               for n in ("coordinator",) + fit.NODES}},
         "counters": {"before": {"errors": [], "nodes": {f"{n}:5432": {"cpuUsageMicros": 1_000_000}
                                                         for n in cpu}},
                      "after": {"errors": [], "nodes": {f"{n}:5432": {"cpuUsageMicros": 1_000_000 + int(v * 1e6)}
                                                        for n, v in cpu.items()}}},
         "clusterCpu": {"valid": True, "errors": []}, "emulated": False}
    if with_rtt_checks:
        m["rttChecks"] = {"preRun": {"medianMs": pairs}, "afterRun": {"medianMs": pairs}}
    return m


def write_run(d, m, executed, seconds):
    d.mkdir(parents=True)
    (d / "manifest.json").write_text(json.dumps(m))
    (d / "counts.json").write_text(json.dumps({"ok": True, "failed": 0, "executed": executed,
                                               "measuredSeconds": seconds, "emulated": False}))
    (d / "result.json").write_text(json.dumps({"measuredSeconds": seconds, "throughput": {"failed": 0}}))


def build(root, seed=7, noise=0.003):
    rng = random.Random(seed)
    truth = [TRUE[p] for p in fit.PARAMS]
    rtts = {}
    for i, (level, session, wdir, schema, clients) in enumerate(fit.CELLS):
        mt = model(wdir, schema)
        old_session = session == fit._S05  # the 0.5 ms redo: no per-run RTT record, a cell-level check
        block = root / session / "measured" / f"2026121{i:02d}T000000Z-keys1000000-rtt{level}"
        cell_rtt = rtt_of(level, rng)
        if old_session:
            block.mkdir(parents=True)
            (block / "environment.json").write_text(json.dumps(
                {"ping": {p: {"medianMs": cell_rtt} for p in fit.PAIRS}}))
        for rep in (1, 2, 3):
            executed = rng.randint(20_000, 200_000)
            stmts = executed * sum(mt["statements"].values())
            shares = [THIRD + rng.uniform(-0.03, 0.03) for _ in range(2)]
            shares.append(1 - sum(shares))
            entry = dict(zip(fit.NODES, (s * stmts for s in shares)))
            dev = max(abs(s - THIRD) for s in shares)
            rtt = cell_rtt if old_session else rtt_of(level, rng)
            rows = fit.regressors({"modelTouches": mt, "entryShares": {"targets": [
                {"target": f"127.0.0.1:{p}", "statements": entry[n]} for p, n in fit.PORT_NODE.items()]}},
                executed, rtt)
            cpu = {n: sum(r * t for r, t in zip(rows[n], truth)) * (1 + rng.gauss(0, noise)) for n in fit.NODES}
            cpu["coordinator"] = 3.0
            m = manifest(mt, entry, rtt, "on", not old_session, cpu, dev <= 0.02, dev)
            d = block / "runs" / wdir / schema / "workers" / f"closed-c{clients}" / "defaults-k0" / f"seed-1-rep-{rep}"
            write_run(d, m, executed, 300)
            rtts.setdefault(level, []).append(rtt)
        if wdir != "ref_read":
            dm = manifest(mt, entry, rtt, "off", True, {n: v * 0.2 * 1.1 for n, v in cpu.items()}, True, 0.0)
            dd = root / session / "diagnostic" / f"2026121{i:02d}T010000Z-keys1000000-rtt{level}" / "runs" / wdir \
                / schema / "workers" / f"closed-c{clients}" / "defaults-k0" / "seed-1-rep-1"
            write_run(dd, dm, executed // 5, 60)
    # labels like the real ones: a cell superseded that is not a listed cell
    (root / fit._S0 / "SUPERSEDED").write_text(
        "Plan amendment 13, point 8: superseded for scan-64/scan only (129 clients, measured peaks 252/303/304).")
    return rtts


def expect_stop(root, mutate, what):
    mutate(root)
    try:
        fit.load(root)
    except fit.Stop as e:
        print(f"ok   stops: {what} ({str(e).splitlines()[0][:90]})")
        return
    raise AssertionError(f"did not stop: {what}")


def first_run(root, session, wdir, rep=1):
    return next((root / session).glob(f"measured/*/runs/{wdir}/*/workers/*/*/seed-1-rep-{rep}"))


def main():
    base = pathlib.Path(tempfile.mkdtemp(prefix="fit-test-"))
    try:
        root = base / "good"
        rtts = build(root)
        cells, checks = fit.load(root)
        assert len(cells) == 42 and sum(c["fitted"] for c in cells) == 39, len(cells)
        point, intervals = fit.fit(cells, resamples=300)
        rep = fit.report(cells, checks, point, intervals, 300)
        assert rep["fittedRows"] == 351, rep["fittedRows"]
        for i, p in enumerate(fit.PARAMS):
            est, (lo, hi) = point[i], intervals[i]
            rel = abs(est - TRUE[p]) / TRUE[p]
            assert rel < 0.05, (p, est, TRUE[p])
            assert lo <= est <= hi, (p, lo, est, hi)
            print(f"ok   {p:<12} true {TRUE[p]:.6g}  fitted {est:.6g}  ({rel:.2%})  interval {lo:.6g}..{hi:.6g}")
        fitted_native = [r["rtt"] for c in cells if c["fitted"] and c["level"] == "native" for r in c["runs"]]
        assert len(rtts["native"]) == 42 and len(fitted_native) == 39
        assert rep["nativeMedianRttMs"] == fit.statistics.median(fitted_native)
        n_flag = sum(1 for c in cells if c["fitted"] for r in c["runs"] if not r["uniform"])
        assert len(rep["nonUniformRuns"]) == n_flag
        assert len(rep["localVersusRemote"]) == 39 and len(rep["refJoin"]) == 9
        assert rep["rttSources"] == ["cell's pre-run check", "pre and post"], rep["rttSources"]
        print("ok   report: 351 rows, native median RTT, non-uniform list, 39 local/remote cells, ref-join rows")
        # exact data, no noise: the fit recovers the costs to rounding
        exact = base / "exact"
        build(exact, noise=0.0)
        cells_e, _ = fit.load(exact)
        pe, _ = fit.fit(cells_e, resamples=5)
        for i, p in enumerate(fit.PARAMS):
            assert abs(pe[i] - TRUE[p]) / TRUE[p] < 1e-6, (p, pe[i])
        print("ok   noiseless data: every cost recovered to 1e-6")
        # the stops
        def copy(name):
            d = base / name
            shutil.copytree(root, d)
            return d
        expect_stop(copy("record"), lambda r: (r / fit._S2B / "RECORD").write_text("record"), "a listed session labelled RECORD")
        expect_stop(copy("sup-cell"), lambda r: (r / fit._S0B / "SUPERSEDED").write_text(
            "superseded for scan-64/scan only (66 clients, ...)"), "a listed cell labelled superseded")
        expect_stop(copy("sup-all"), lambda r: (r / fit._S2 / "SUPERSEDED").write_text("void session"),
                    "a listed session superseded as a whole")
        expect_stop(copy("missing"), lambda r: shutil.rmtree(first_run(r, fit._S2, "point_read", 3)),
                    "a cell with 2 measured runs")
        def failed(r):
            c = first_run(r, fit._S0, "twopc_2") / "counts.json"
            d = json.loads(c.read_text()); d["failed"] = 1; c.write_text(json.dumps(d))
        expect_stop(copy("failed"), failed, "a failed transaction")
        def counts_not_ok(r):
            c = first_run(r, fit._S05, "ref_write") / "counts.json"
            d = json.loads(c.read_text()); d["ok"] = False; c.write_text(json.dumps(d))
        expect_stop(copy("countsbad"), counts_not_ok, "a count check not ok")
        def local_off(r):
            m = first_run(r, fit._S05B, "scan") / "manifest.json"
            d = json.loads(m.read_text())
            d["cluster"]["nodes"]["worker2:5432"]["counterSettings"]["citus.enable_local_execution"] = "off"
            m.write_text(json.dumps(d))
        expect_stop(copy("localoff"), local_off, "local execution off in a measured run")
        def sampler(r):
            m = first_run(r, fit._S2, "scan") / "manifest.json"
            d = json.loads(m.read_text()); d["clusterCpu"]["valid"] = False; m.write_text(json.dumps(d))
        expect_stop(copy("sampler"), sampler, "an invalid CPU sampler")
        def errors(r):
            m = first_run(r, fit._S0, "point_write") / "manifest.json"
            d = json.loads(m.read_text()); d["counters"]["after"]["errors"] = ["worker3: refused"]
            m.write_text(json.dumps(d))
        expect_stop(copy("errors"), errors, "a counter error")
        def window(r):
            c = first_run(r, fit._S0, "ref_read") / "result.json"
            d = json.loads(c.read_text()); d["measuredSeconds"] = 299; c.write_text(json.dumps(d))
        expect_stop(copy("window"), window, "a 299 s window")
        def no_env(r):
            next((r / fit._S05).glob("measured/*/environment.json")).unlink()
        expect_stop(copy("noenv"), no_env, "a 0.5 ms cell with no RTT record")
        print("test_fit.py: ok")
    finally:
        shutil.rmtree(base)


if __name__ == "__main__":
    main()
