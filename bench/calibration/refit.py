#!/usr/bin/env python3
"""Plan amendment 16: the one refit of section 4.3, per RTT level, from fixed-rate runs with measured background,
with amendment 17's rule for steps rejected by the rate check.

    python3 bench/calibration/refit.py CALIBRATION_DIR OUT_DIR \\
        --level 0.5=SESSION --level 2=SESSION --level native=SESSION [--resamples N]

CALIBRATION_DIR holds the session directories: the three amendment 16 sessions named on the command line, and the
first fit's 42 cells (fit.CELLS), whose closed-loop runs are reported against the refit (point 7), not fitted.

Before anything is fitted, every check below runs; any failure stops the script (exit 1) and nothing is fitted:
  - each amendment 16 session: no RECORD or SUPERSEDED label; plan.json says amendment 16, its level, local
    execution on, unnamed statements, 3 reps, 120 + 300 s; its steps are exactly rates.json's for the level, in
    order; DONE says every step ran (amendment 16's "N of N steps ok" or amendment 17's "N of N steps run");
  - each step: three runs, seed 1, reps 1 to 3; each passes the procedure's checks (fit.run_checks, local execution
    on, 300 s);
  - per level: 3 near-idle runs and 78 fixed-rate runs.
A step with any run under point 4's rate check (achieved / offered under 0.95, session.rate_check) is rejected
(amendment 17): its runs are reported, not fitted, and plan.json's status for it, where recorded, must agree.

Then, per level (points 5, 6 and 8):
  - b_n,L: the mean over the three near-idle runs of node n's CPU-seconds / window seconds, for the three workers
    and the coordinator; every row's CPU has b_n,L x window subtracted;
  - non-negative least squares over the remaining fixed-rate worker rows (234 less 9 per rejected step), 8 costs,
    no background term, no RTT product; a cost whose regressor is 0 in every remaining row is missing, not 0, and
    so is any prediction that needs it; a level whose near-idle step is rejected is not fitted;
  - bootstrap: 10,000 resamples, seed 1 (a fresh generator per level), over repetitions within workload x rate;
  - adequacy: per workload, over its remaining fixed-rate rows, sum |y - yhat| / sum y <= 0.20; all 39 pairs must
    pass. A workload with both rates rejected is a gap, which is not a pass. A failure or gap is reported, not a
    stop: there is no second refit and P1 is frozen at this refit.
Point 7: every closed-loop run of the first fit's 42 cells (39 fitted, ref-join's 3 reported), background-subtracted
with its level's b, against the level's refit prediction. The first fit's estimates are reported alongside.

Writes OUT_DIR/refit.json and OUT_DIR/refit.txt. Plain Python, no third-party packages.
"""
import hashlib
import json
import math
import pathlib
import random
import statistics
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import fit  # noqa: E402  (the procedure's checks, regressors, NNLS and the first fit's cells)
import session  # noqa: E402  (point 4's rate check and the level's steps)

HERE = pathlib.Path(__file__).resolve().parent
RATES = HERE / "rates.json"
FIRST_FIT = HERE.parents[1] / "docs" / "p4.0c" / "fit-20261223T221234Z" / "fit.json"
LEVELS = ("0.5", "2", "native")
RATES_KEY = {"0.5": "0.5", "2": "2", "native": "0"}  # rates.json's and session.py's --rtt for each level
PARAMS = ("c_read", "c_write", "c_shard", "c_stmt_scan", "c_ref_read", "c_ref_write", "c_plan", "c_2pc")
FIRST_COLUMNS = slice(1, 9)  # fit.regressors' columns for PARAMS: drops the window column and the RTT product
WINDOW = fit.WINDOW
NODES = fit.NODES
ADEQUACY = 0.20  # point 8
RESAMPLES = 10_000
SEED = 1


class Stop(Exception):
    """A pre-fit check failed: nothing is fitted."""


def paths_of(workload):
    """The harness's workload directory and schema for a rates.json workload.

    >>> paths_of("scan-16/scan"), paths_of("twopc/twopc-1x2"), paths_of("reference/ref-write")
    (('scan', 'calib_scan_16'), ('twopc_1x2', 'calib_twopc'), ('ref_write', 'calib_reference'))
    >>> paths_of("point/point-read")
    ('point_read', 'calib_point')
    """
    schema, name = workload.split("/")
    return name.replace("-", "_"), "calib_" + schema.replace("-", "_")


def short(workload):
    """The workload's name in the first fit's cells (fit.cell_name).

    >>> short("scan-16/scan"), short("twopc/twopc-1x2"), short("point/point-read")
    ('scan-16', 'twopc-1x2', 'point-read')
    """
    return fit.cell_name(*paths_of(workload))


def step_runs(sdir, kind, workload, clients, rate):
    wdir, schema = paths_of(workload)
    pattern = f"{kind}/*/runs/{wdir}/{schema}/workers/open-c{clients}-r{rate}/*/seed-*-rep-*/manifest.json"
    return sorted(sdir.glob(pattern), key=lambda p: p.parent.name)


def check_session(root, level, name, rates):
    """The session-level checks; returns (session dir, expected steps, failures, plan.json or {})."""
    sdir = root / name
    bad = []
    if not sdir.is_dir():
        return sdir, [], [f"{level}: session {name} missing"], {}
    for label in ("RECORD", "SUPERSEDED"):
        if (sdir / label).exists():
            bad.append(f"{name}: labelled {label}")
    plan_file = sdir / "plan.json"
    if not plan_file.is_file():
        return sdir, [], bad + [f"{name}: no plan.json"], {}
    plan = json.loads(plan_file.read_text())
    want = {"amendment": 16, "rtt": RATES_KEY[level], "localExecution": "on", "prepareThreshold": 0, "reps": 3,
            "warmup": 120, "duration": WINDOW}
    for k, v in want.items():
        if plan.get(k) != v:
            bad.append(f"{name}: plan.json {k} = {plan.get(k)!r}, expected {v!r}")
    steps = session.rate_steps(rates, RATES_KEY[level])
    got = [(s.get("kind"), s.get("workload"), s.get("clients"), s.get("rate")) for s in plan.get("steps", [])]
    if got != [s[:4] for s in steps]:
        bad.append(f"{name}: plan.json steps are not rates.json's for level {level}")
    done = sdir / "DONE"
    n = len(steps)
    if not done.is_file() or not done.read_text().startswith((f"{n} of {n} steps ok", f"{n} of {n} steps run;")):
        bad.append(f"{name}: DONE does not say '{n} of {n} steps ok' or '{n} of {n} steps run'")
    return sdir, steps, bad, plan if not bad else {}


def load_level(root, level, name, rates):
    """One level's near-idle and fixed-rate runs, after every check; (runs, failures)."""
    sdir, steps, failures, plan = check_session(root, level, name, rates)
    recorded = {(st.get("kind"), st.get("workload"), st.get("clients"), st.get("rate")): st.get("status")
                for st in plan.get("steps", [])}
    idle, fixed = [], []
    for kind, workload, clients, rate, _ in steps:
        what = f"{level} {kind} {workload} c{clients} r{rate}"
        paths = step_runs(sdir, kind, workload, clients, rate)
        reps = [p.parent.name for p in paths]
        if reps != ["seed-1-rep-1", "seed-1-rep-2", "seed-1-rep-3"]:
            failures.append(f"{what}: runs {reps}, expected seed 1, reps 1 to 3")
            continue
        step_runs_ = []
        for rep, p in enumerate(paths, 1):
            m, c, r = fit.load_run(p)
            bad = fit.run_checks(m, c, r, "on", WINDOW)
            ok, ratio = session.rate_check(r)
            if bad:
                failures.append(f"{what} rep {rep}: {'; '.join(bad)}")
                continue
            lat = (r.get("latencyMicros") or {}).get("overall") or {}
            run = {"level": level, "kind": kind, "workload": short(workload), "clients": clients, "rate": rate,
                   "rep": rep, "path": str(p.relative_to(root)), "executed": c["executed"],
                   "cpu": {n: fit.cpu_seconds(m, n) for n in NODES + ("coordinator",)},
                   "offeredPerSecond": r["throughput"]["offeredPerSecond"],
                   "achievedPerSecond": r["throughput"]["achievedPerSecond"], "achievedOverOffered": ratio,
                   "rateOk": ok, "unstarted": r["throughput"].get("unstarted"),
                   "latencyP50Ms": lat["p50"] / 1e3 if "p50" in lat else None,
                   "latencyP99Ms": lat["p99"] / 1e3 if "p99" in lat else None,
                   "uniform": m["entryShares"]["uniform"],
                   "maxShareDeviation": m["entryShares"]["maxShareDeviation"]}
            try:
                run["rtt"], run["rttSource"] = fit.run_rtt(m, p.parent)
                if kind == "fixed-rate":
                    regs = fit.regressors(m, c["executed"], 0.0)
                    run["x"] = {n: regs[n][FIRST_COLUMNS] for n in NODES}
            except (fit.Stop, KeyError) as e:
                failures.append(f"{what} rep {rep}: {e}")
                continue
            step_runs_.append(run)
        rejected = not all(x["rateOk"] for x in step_runs_)
        status = recorded.get((kind, workload, clients, rate))
        if status is not None and status != ("rejected" if rejected else "ok"):
            failures.append(f"{what}: plan.json says {status}, the runs say {'rejected' if rejected else 'ok'}")
        for x in step_runs_:
            x["rejected"] = rejected
        (idle if kind == "idle" else fixed).extend(step_runs_)
    if not failures:
        if len(idle) != 3 or len(fixed) != 78:
            failures.append(f"{level}: {len(idle)} near-idle and {len(fixed)} fixed-rate runs, expected 3 and 78")
    return idle, fixed, failures


def load(root, sessions, rates):
    """Every level's runs and the first fit's closed-loop cells, after every check; raises Stop on any failure."""
    root = pathlib.Path(root)
    failures, levels = [], {}
    if sorted(sessions) != sorted(LEVELS):
        raise Stop(f"levels given {sorted(sessions)}, expected {list(LEVELS)}")
    for level in LEVELS:
        idle, fixed, bad = load_level(root, level, sessions[level], rates)
        failures += bad
        levels[level] = {"session": sessions[level], "idle": idle, "fixed": fixed}
    try:
        cells, _ = fit.load(root)
    except fit.Stop as e:
        failures.append(f"the first fit's cells: {e}")
        cells = []
    if failures:
        raise Stop("\n".join(failures))
    return levels, cells


def background(idle):
    """b_n,L per node in CPU-seconds per second, and each repetition's value (point 5).

    >>> b, reps = background([{"cpu": {"worker1": 30.0, "worker2": 33.0, "worker3": 36.0, "coordinator": 12.0}}] * 3)
    >>> b["worker2"], reps["coordinator"]
    (0.11, [0.04, 0.04, 0.04])
    """
    reps = {n: [r["cpu"][n] / WINDOW for r in idle] for n in NODES + ("coordinator",)}
    return {n: statistics.fmean(v) for n, v in reps.items()}, reps


def rows_of(fixed, b):
    """The fitted rows of one level: (run, worker, x, y) with y background-subtracted."""
    return [(r, n, r["x"][n], r["cpu"][n] - b[n] * WINDOW) for r in fixed for n in NODES]


def gram(pairs, k=len(PARAMS)):
    g = [[0.0] * k for _ in range(k)]
    h = [0.0] * k
    for x, y in pairs:
        for i in range(k):
            xi = x[i]
            if xi:
                h[i] += xi * y
                gi = g[i]
                for j in range(k):
                    gi[j] += xi * x[j]
    return g, h


def zero(k=len(PARAMS)):
    return [[0.0] * k for _ in range(k)], [0.0] * k


def fit_level(rows, resamples=RESAMPLES, seed=SEED):
    """Point 6: the point estimate and the bootstrap over repetitions within workload x rate."""
    groups = {}
    for r, n, x, y in rows:
        groups.setdefault((r["workload"], r["rate"]), {}).setdefault(r["rep"], []).append((x, y))
    total = zero()
    per_group = []
    for key in sorted(groups):
        reps = [gram(groups[key][rep]) for rep in sorted(groups[key])]
        if len(reps) != 3:
            raise Stop(f"{key}: {len(reps)} repetitions")
        for part in reps:
            fit._add(total, part)
        per_group.append(reps)
    point = fit.nnls(*total)
    missing = [i for i in range(len(PARAMS)) if total[0][i][i] == 0]  # regressor 0 in every row (amendment 17)
    combos = []
    for reps in per_group:  # every multiset of 3 draws from the group's 3 runs, precomputed
        table = {}
        for a in range(4):
            for b in range(4 - a):
                acc = zero()
                for times, part in zip((a, b, 3 - a - b), reps):
                    for _ in range(times):
                        fit._add(acc, part)
                table[(a, b)] = acc
        combos.append(table)
    rng = random.Random(seed)
    draws = []
    for _ in range(resamples):
        acc = zero()
        for table in combos:
            picks = [rng.randrange(3) for _ in range(3)]
            fit._add(acc, table[(picks.count(0), picks.count(1))])
        draws.append(fit.nnls(*acc))
    intervals = []
    for i in range(len(PARAMS)):
        vals = sorted(d[i] for d in draws)
        intervals.append((vals[int(0.025 * (resamples - 1))], vals[int(math.ceil(0.975 * (resamples - 1)))]))
    for i in missing:
        point[i], intervals[i] = None, (None, None)
    return point, intervals


def predict(x, params):
    """A row's predicted CPU-seconds, background excluded; None when it needs a missing cost (amendment 17).

    >>> predict([10, 0, 0, 0, 0, 0, 2, 0], [1e-4] * 6 + [5e-4, 0])
    0.002
    >>> predict([10, 0, 0, 0, 0, 0, 2, 0], [None] + [1e-4] * 7) is None
    True
    >>> predict([10, 0, 0, 0, 0, 0, 2, 0], [1e-4] * 5 + [None, 5e-4, None])
    0.002
    """
    if params is None or any(p is None and a for a, p in zip(x, params)):
        return None
    return sum(a * p for a, p in zip(x, params) if p is not None)


def adequacy(rows, params, workloads):
    """Point 8 per workload: sum |y - yhat| / sum y over its remaining fixed-rate rows; None for a gap, a workload
    with no remaining row (amendment 17, point 4).

    >>> run = {"workload": "w"}
    >>> adequacy([(run, "worker1", [1.0], 10.0), (run, "worker2", [1.0], 12.0)], [11.0], ["v", "w"])
    {'v': None, 'w': 0.09090909090909091}
    """
    num, den = {}, {}
    for r, n, x, y in rows:
        w = r["workload"]
        num[w] = num.get(w, 0.0) + abs(y - predict(x, params))
        den[w] = den.get(w, 0.0) + y
    return {w: (None if w not in num else num[w] / den[w] if den[w] > 0 else float("inf")) for w in sorted(workloads)}


def closed_loop(cells, b_by_level, params_by_level):
    """Point 7: each first-fit cell's runs, background-subtracted, against its level's refit prediction."""
    out = []
    for c in cells:
        lv, b, p = c["level"], b_by_level[c["level"]], params_by_level[c["level"]]
        if b is None or p is None:  # the level is not fitted (amendment 17, point 3)
            out.append({"cell": c["name"], "level": lv, "workload": c["workload"], "clients": c["clients"],
                        "fitted": c["fitted"], "missing": "level not fitted"})
            continue
        per_worker = {}
        for n in NODES:
            ys = [r["cpu"][n] - b[n] * WINDOW for r in c["runs"]]
            ps = [predict(r["rows"][n][FIRST_COLUMNS], p) for r in c["runs"]]
            per_worker[n] = {"measured": ys, "predicted": ps}
        ys = [v for n in NODES for v in per_worker[n]["measured"]]
        ps = [v for n in NODES for v in per_worker[n]["predicted"]]
        if any(q is None for q in ps):
            out.append({"cell": c["name"], "level": lv, "workload": c["workload"], "clients": c["clients"],
                        "fitted": c["fitted"], "missing": "needs a cost missing at this level",
                        "perWorker": per_worker})
            continue
        out.append({"cell": c["name"], "level": lv, "workload": c["workload"], "clients": c["clients"],
                    "fitted": c["fitted"], "sumMeasured": sum(ys), "sumPredicted": sum(ps),
                    "predictedOverMeasured": sum(ps) / sum(ys) if sum(ys) else float("nan"),
                    "meanAbsResidualOverMeasured": sum(abs(y - q) for y, q in zip(ys, ps)) / sum(ys)
                    if sum(ys) else float("nan"),
                    "meanResidual": statistics.fmean(y - q for y, q in zip(ys, ps)),
                    "perTxnMeasuredMs": sum(ys) / sum(r["executed"] for r in c["runs"]) * 1e3,
                    "perTxnPredictedMs": sum(ps) / sum(r["executed"] for r in c["runs"]) * 1e3,
                    "perWorker": per_worker})
    return out


def first_fit(path):
    if not path.is_file():
        raise Stop(f"the first fit's record {path} is missing")
    data = path.read_bytes()
    rep = json.loads(data)
    return {"path": str(path.relative_to(HERE.parents[1])) if path.is_relative_to(HERE.parents[1]) else str(path),
            "sha256": hashlib.sha256(data).hexdigest(), "estimates": rep["estimates"],
            "nativeMedianRttMs": rep.get("nativeMedianRttMs")}


def run_refit(root, sessions, rates, resamples=RESAMPLES, first=FIRST_FIT):
    levels, cells = load(root, sessions, rates)
    ff = first_fit(pathlib.Path(first))
    out = {"amendment": "docs/phase4-validation-plan.md, amendment 16", "resamples": resamples, "seed": SEED,
           "adequacyThreshold": ADEQUACY, "firstFit": ff, "levels": {}}
    params_by, b_by = {}, {}
    for lv in LEVELS:
        d = levels[lv]
        workloads = sorted({r["workload"] for r in d["fixed"]})
        rejected_runs = [r for r in d["idle"] + d["fixed"] if r["rejected"]]
        rejected_steps = []
        for r in rejected_runs:
            key = (r["kind"], r["workload"], r["clients"], r["rate"])
            if not rejected_steps or rejected_steps[-1]["step"] != key:
                rejected_steps.append({"step": key, "runs": []})
            rejected_steps[-1]["runs"].append({k: r[k] for k in ("rep", "offeredPerSecond", "achievedPerSecond",
                                                                 "achievedOverOffered", "unstarted", "latencyP50Ms",
                                                                 "latencyP99Ms")})
        L = {"session": d["session"],
             "rejectedSteps": [{"kind": s_["step"][0], "workload": s_["step"][1], "clients": s_["step"][2],
                                "rate": s_["step"][3], "runs": s_["runs"]} for s_ in rejected_steps],
             "runs": [{k: v for k, v in r.items() if k != "x"} for r in d["idle"] + d["fixed"]]}
        out["levels"][lv] = L
        if any(r["rejected"] for r in d["idle"]):  # no measured background: the level is not fitted
            params_by[lv], b_by[lv] = None, None
            L.update(fitted=False, background=None, estimates=None, fittedRows=0,
                     adequacy={w: {"value": None, "passed": False, "gap": True} for w in workloads})
            continue
        b, b_reps = background(d["idle"])
        accepted = [r for r in d["fixed"] if not r["rejected"]]
        rows = rows_of(accepted, b)
        if len(rows) != 9 * (len(accepted) // 3) or len(accepted) % 3:
            raise Stop(f"{lv}: {len(rows)} fitted rows from {len(accepted)} runs")
        point, intervals = fit_level(rows, resamples)
        params_by[lv], b_by[lv] = point, b
        adeq = adequacy(rows, point, workloads)
        rtts = [r["rtt"] for r in d["fixed"]]
        scale = lambda v: None if v is None else v * 1e6
        L.update({
            "fitted": True,
            "background": {n: {"cpuSecondsPerSecond": b[n], "reps": b_reps[n]} for n in b},
            "estimates": {p: {"value": scale(point[i]), "low": scale(intervals[i][0]), "high": scale(intervals[i][1]),
                              "missing": point[i] is None,
                              "unit": "CPU-microseconds per " + ("2PC participant" if p == "c_2pc" else "operation")}
                          for i, p in enumerate(PARAMS)},
            "fittedRows": len(rows),
            "adequacy": {w: {"value": v, "passed": v is not None and v <= ADEQUACY, "gap": v is None}
                         for w, v in adeq.items()},
            "rttMs": {"min": min(rtts), "median": statistics.median(rtts), "max": max(rtts),
                      "sources": sorted({r["rttSource"] for r in d["fixed"]})},
            "nonUniformRuns": [{"workload": r["workload"], "rate": r["rate"], "rep": r["rep"],
                                "maxShareDeviation": r["maxShareDeviation"]}
                               for r in d["idle"] + d["fixed"] if not r["uniform"]],
            "rows": [{"workload": r["workload"], "rate": r["rate"], "rep": r["rep"], "worker": n, "x": x,
                      "measured": y, "predicted": predict(x, point),
                      "residual": None if predict(x, point) is None else y - predict(x, point)}
                     for r, n, x, y in rows],
        })
    pairs = [(lv, w, a["value"]) for lv in LEVELS for w, a in out["levels"][lv]["adequacy"].items()]
    gaps = [{"level": lv, "workload": w} for lv, w, v in pairs if v is None]
    failed = [{"level": lv, "workload": w, "value": v} for lv, w, v in pairs if v is not None and not v <= ADEQUACY]
    out["adequacy"] = {"pairs": len(pairs), "failed": failed, "gaps": gaps,
                       "passed": not failed and not gaps and len(pairs) == 39,
                       "rule": "amendment 16, point 8 and amendment 17, point 4: if any pair fails or is a gap there "
                               "is no second refit; P1 is frozen at this refit with the failures and gaps reported "
                               "alongside it and the first fit"}
    out["closedLoop"] = closed_loop(cells, b_by, params_by)
    return out


def _f(v, fmt):
    return "missing" if v is None else format(v, fmt)


def text(rep):
    out = ["Amendment 16 refit (docs/phase4-validation-plan.md), per RTT level, with amendment 17's rejections", ""]
    ff = rep["firstFit"]["estimates"]
    out.append(f"first fit (reported alongside, always): {rep['firstFit']['path']} sha256 "
               f"{rep['firstFit']['sha256'][:12]}")
    out.append("  " + ", ".join(f"{p} {e['value']:.4g}" for p, e in ff.items()) + "  (c_bg CPU-s/s, b_2pc per ms, "
               "else CPU-us)")
    out.append("")
    for lv in LEVELS:
        L = rep["levels"][lv]
        out.append(f"level {lv} ({L['session']})")
        out.append(f"  rejected steps (amendment 17, not fitted): {len(L['rejectedSteps'])}")
        for st in L["rejectedSteps"]:
            out.append(f"    {st['kind']} {st['workload']} c{st['clients']} r{st['rate']}: " + "; ".join(
                f"rep {x['rep']} {x['achievedPerSecond']:.1f}/{x['offeredPerSecond']:.1f} = {x['achievedOverOffered']}"
                f", p50 {_f(x['latencyP50Ms'], '.1f')} ms, unstarted {x['unstarted']}" for x in st["runs"]))
        if not L["fitted"]:
            out.append("  NOT FITTED: the near-idle step was rejected; every workload at this level is a gap")
            out.append("")
            continue
        out.append(f"  RTT ms min/median/max {L['rttMs']['min']:.4f} / {L['rttMs']['median']:.4f} / "
                   f"{L['rttMs']['max']:.4f}; rows fitted {L['fittedRows']}")
        out.append("  background b_n,L, CPU-seconds per second (reps):")
        for n, v in L["background"].items():
            out.append(f"    {n:<12} {v['cpuSecondsPerSecond']:.5f}  (" + ", ".join(f"{x:.5f}" for x in v["reps"]) + ")")
        out.append(f"  {'parameter':<12} {'value':>10} {'95% low':>10} {'95% high':>10}   CPU-us per operation"
                   " (c_2pc per participant)")
        for p, e in L["estimates"].items():
            out.append(f"  {p:<12} {_f(e['value'], '10.3f'):>10} {_f(e['low'], '10.3f'):>10} {_f(e['high'], '10.3f'):>10}")
        out.append(f"  adequacy, sum|y - yhat| / sum y over remaining rows (limit {rep['adequacyThreshold']}):")
        for w, a in L["adequacy"].items():
            out.append(f"    {w:<12} " + ("GAP (both rates rejected)" if a["gap"] else
                                          f"{a['value']:.4f}  {'ok' if a['passed'] else 'FAIL'}"))
        out.append(f"  non-uniform runs: {len(L['nonUniformRuns'])}" + "".join(
            f"\n    {u['workload']} r{u['rate']} rep {u['rep']}: {u['maxShareDeviation']:.4f}" for u in L["nonUniformRuns"]))
        out.append("")
    a = rep["adequacy"]
    out.append(f"adequacy: {a['pairs']} pairs, {len(a['failed'])} failed, {len(a['gaps'])} gaps: "
               f"{'PASSED' if a['passed'] else 'NOT PASSED'}")
    for f in a["failed"]:
        out.append(f"  FAIL {f['level']} {f['workload']}: {f['value']:.4f}")
    for g in a["gaps"]:
        out.append(f"  GAP  {g['level']} {g['workload']}")
    if not a["passed"]:
        out.append("  " + a["rule"])
    out += ["", "closed-loop runs of the first fit (not fitted), background-subtracted, against the refit:",
            f"  {'cell':<40} {'pred/meas':>9} {'mean|res|/meas':>14} {'meas ms/txn':>11} {'pred ms/txn':>11}"]
    for c in rep["closedLoop"]:
        name = c["cell"] + ("" if c["fitted"] else " (ref-join)")
        if "missing" in c:
            out.append(f"  {name:<40} prediction missing: {c['missing']}")
            continue
        out.append(f"  {name:<40} {c['predictedOverMeasured']:>9.3f} {c['meanAbsResidualOverMeasured']:>14.3f} "
                   f"{c['perTxnMeasuredMs']:>11.4f} {c['perTxnPredictedMs']:>11.4f}")
    return "\n".join(out) + "\n"


def main(argv):
    args = argv[1:]
    resamples, sessions = RESAMPLES, {}
    while "--resamples" in args:
        i = args.index("--resamples")
        resamples = int(args[i + 1])
        del args[i:i + 2]
    while "--level" in args:
        i = args.index("--level")
        lv, _, name = args[i + 1].partition("=")
        sessions[lv] = name
        del args[i:i + 2]
    if len(args) != 2:
        sys.exit(__doc__)
    root, out = pathlib.Path(args[0]), pathlib.Path(args[1])
    rates = json.loads(RATES.read_text())
    try:
        rep = run_refit(root, sessions, rates, resamples)
    except Stop as e:
        print("STOP: a pre-fit check failed; nothing is fitted\n" + str(e), file=sys.stderr)
        return 1
    out.mkdir(parents=True, exist_ok=True)
    (out / "refit.json").write_text(json.dumps(rep, indent=1))
    (out / "refit.txt").write_text(text(rep))
    print(text(rep))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
