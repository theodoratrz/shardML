#!/usr/bin/env python3
"""P4.0c: fit P1's costs from the calibration runs, as docs/p4.0c-fit-procedure.md states.

    python3 bench/calibration/fit.py CALIBRATION_DIR OUT_DIR [--resamples N]

CALIBRATION_DIR holds the session directories (rtt0.5-..., rtt2-..., rtt0-...). The script reads exactly the 42
cells of the procedure's section 1 (CELLS below), runs every check of section 1 and stops without fitting (exit 1)
if any fails. Otherwise it fits the 351 worker rows of the 39 fitted cells by non-negative least squares
(section 4), bootstraps over repetitions within cells (10,000 resamples, seed 1), and writes OUT_DIR/fit.json and
OUT_DIR/fit.txt with the reported-only items of section 5. Plain Python, no third-party packages.
"""
import json
import math
import pathlib
import random
import re
import statistics
import sys

NODES = ("worker1", "worker2", "worker3")
MODEL_NODE = {"worker1": "w1", "worker2": "w2", "worker3": "w3"}
PORT_NODE = {"5434": "worker1", "5435": "worker2", "5436": "worker3"}  # bench/docker-compose.yml's host ports
PAIRS = ("coordinator-worker1", "coordinator-worker2", "coordinator-worker3",
         "worker1-worker2", "worker1-worker3", "worker2-worker3")
PARAMS = ("c_bg", "c_read", "c_write", "c_shard", "c_stmt_scan", "c_ref_read", "c_ref_write", "c_plan",
          "a_2pc", "b_2pc")
WINDOW = 300
RESAMPLES = 10_000
SEED = 1

# Section 1's table: (level, session, workload directory, schema, clients). Nothing else is read as a fitted cell.
_S05, _S05B = "rtt0.5-20261218T205523Z", "rtt0.5-20261223T013706Z"
_S2, _S2B = "rtt2-20261222T004726Z", "rtt2-20261223T001428Z"
_S0, _S0B = "rtt0-20261222T115906Z", "rtt0-20261223T020508Z"


def _level(level, main, extra, clients, extra_cell):
    cells = []
    for (wdir, schema), n in clients.items():
        cells.append((level, main, wdir, schema, n))
    cells.append((level, extra) + extra_cell)
    return cells


CELLS = (
    _level("0.5", _S05, _S05B, {
        ("point_read", "calib_point"): 18, ("point_write", "calib_point"): 33,
        ("scan", "calib_scan_4"): 9, ("scan", "calib_scan_8"): 9, ("scan", "calib_scan_16"): 9,
        ("scan", "calib_scan_32"): 9,
        ("twopc_1x2", "calib_twopc"): 18, ("twopc_2", "calib_twopc"): 33, ("twopc_1x3", "calib_twopc"): 9,
        ("twopc_3", "calib_twopc"): 18,
        ("ref_read", "calib_reference"): 9, ("ref_write", "calib_reference"): 9, ("ref_join", "calib_reference"): 18,
    }, ("scan", "calib_scan_64", 66))
    + _level("2", _S2, _S2B, {
        ("point_read", "calib_point"): 33, ("point_write", "calib_point"): 33,
        ("scan", "calib_scan_4"): 18, ("scan", "calib_scan_8"): 9, ("scan", "calib_scan_16"): 9,
        ("scan", "calib_scan_64"): 66,
        ("twopc_1x2", "calib_twopc"): 9, ("twopc_2", "calib_twopc"): 33, ("twopc_1x3", "calib_twopc"): 18,
        ("twopc_3", "calib_twopc"): 33,
        ("ref_read", "calib_reference"): 9, ("ref_write", "calib_reference"): 9, ("ref_join", "calib_reference"): 33,
    }, ("scan", "calib_scan_32", 66))
    + _level("native", _S0, _S0B, {
        ("point_read", "calib_point"): 18, ("point_write", "calib_point"): 18,
        ("scan", "calib_scan_4"): 9, ("scan", "calib_scan_8"): 9, ("scan", "calib_scan_16"): 9,
        ("scan", "calib_scan_32"): 9,
        ("twopc_1x2", "calib_twopc"): 9, ("twopc_2", "calib_twopc"): 18, ("twopc_1x3", "calib_twopc"): 9,
        ("twopc_3", "calib_twopc"): 18,
        ("ref_read", "calib_reference"): 9, ("ref_write", "calib_reference"): 9, ("ref_join", "calib_reference"): 18,
    }, ("scan", "calib_scan_64", 66))
)


class Stop(Exception):
    """A check of section 1 failed: nothing is fitted."""


def cell_name(wdir, schema):
    """The name the session labels use.

    >>> cell_name("scan", "calib_scan_32"), cell_name("point_read", "calib_point")
    ('scan-32', 'point-read')
    """
    if wdir == "scan":
        return "scan-" + schema.rsplit("_", 1)[1]
    return wdir.replace("_", "-")


def superseded_cells(text):
    """(name, clients) of each cell a SUPERSEDED label names; None when the label supersedes the whole session.

    >>> superseded_cells("Plan amendment 13, point 8: superseded for scan-64/scan only (129 clients, ...)")
    {('scan-64', 129)}
    >>> superseded_cells("Amendment 12, point 7: this session is superseded.") is None
    True
    """
    found = {(m.group(1), int(m.group(2))) for m in re.finditer(r"superseded for (\S+?)/\S+ only \((\d+) clients", text)}
    return found or None


def median6(medians, what):
    missing = [p for p in PAIRS if p not in medians]
    if missing:
        raise Stop(f"{what}: RTT pairs missing: {missing}")
    return statistics.median(float(medians[p]) for p in PAIRS)


def run_rtt(manifest, run_dir):
    """RTT_r in ms (section 2): the mean of the pre-run and post-run medians over the six pairs. Runs without a
    per-run record (the 0.5 ms redo) use the six-pair check before their cell's first repetition
    (the cell's environment.json, `ping`), for all three repetitions.

    >>> m = {"rttChecks": {"preRun": {"medianMs": dict.fromkeys(PAIRS, 2.03)},
    ...                    "afterRun": {"medianMs": dict.fromkeys(PAIRS, 2.05)}}}
    >>> round(run_rtt(m, None)[0], 4), run_rtt(m, None)[1]
    (2.04, 'pre and post')
    """
    rc = manifest.get("rttChecks") or {}
    pre = (rc.get("preRun") or {}).get("medianMs")
    if pre:
        pre_m = median6(pre, "pre-run")
        post = (rc.get("afterRun") or {}).get("medianMs")
        if post:
            return (pre_m + median6(post, "post-run")) / 2, "pre and post"
        return pre_m, "pre only"
    env = run_dir.parents[6] / "environment.json"  # measured/<block>/runs/wdir/schema/workers/cN/defaults/rep
    if not env.is_file():
        raise Stop(f"{run_dir}: no RTT record (no rttChecks, no {env})")
    ping = json.loads(env.read_text()).get("ping") or {}
    return median6({p: v["medianMs"] for p, v in ping.items()}, str(env)), "cell's pre-run check"


def cpu_seconds(manifest, node):
    before = manifest["counters"]["before"]["nodes"][node + ":5432"]["cpuUsageMicros"]
    after = manifest["counters"]["after"]["nodes"][node + ":5432"]["cpuUsageMicros"]
    return (after - before) / 1e6


def entry_statements(manifest):
    """The driver's statements per worker in the measured window (entryShares), by host port."""
    out = {}
    for t in manifest["entryShares"]["targets"]:
        port = t["target"].rsplit(":", 1)[1]
        if port not in PORT_NODE:
            raise Stop(f"unknown target {t['target']}")
        out[PORT_NODE[port]] = t["statements"]
    if sorted(out) != list(NODES):
        raise Stop(f"targets {sorted(out)} are not the three workers")
    return out


def regressors(manifest, executed, rtt):
    """The 10 regressors of section 2 for each worker, in PARAMS order.

    >>> mt = {"touches": {k: dict(w1=0, w2=0, w3=0) for k in ("routed_read", "routed_write", "unrouted_read",
    ...       "unrouted_write", "reference_read", "reference_write")},
    ...       "statements": {"routed_read": 0, "routed_write": 0, "unrouted_read": 1, "unrouted_write": 0,
    ...                      "reference_read": 0, "reference_write": 0},
    ...       "two_phase_participation": dict(w1=0, w2=0, w3=0)}
    >>> mt["touches"]["unrouted_read"] = dict(w1=4/3, w2=4/3, w3=4/3)
    >>> m = {"modelTouches": mt, "entryShares": {"targets": [{"target": "127.0.0.1:543" + p, "statements": s}
    ...      for p, s in (("4", 100), ("5", 110), ("6", 90))]}}
    >>> [round(float(v), 3) for v in regressors(m, 300, 0.5)["worker2"]]
    [300.0, 0.0, 0.0, 400.0, 110.0, 0.0, 0.0, 110.0, 0.0, 0.0]
    """
    mt = manifest["modelTouches"]
    t, st = mt["touches"], mt["statements"]
    total = sum(st.values())
    if total <= 0:
        raise Stop("model statements per transaction are 0")
    unrouted_share = (st["unrouted_read"] + st["unrouted_write"]) / total
    ref_read_share = st["reference_read"] / total
    entry = entry_statements(manifest)
    rows = {}
    for n in NODES:
        w = MODEL_NODE[n]
        p = executed * mt["two_phase_participation"][w]
        rows[n] = [
            WINDOW,
            executed * t["routed_read"][w],
            executed * t["routed_write"][w],
            executed * (t["unrouted_read"][w] + t["unrouted_write"][w]),
            entry[n] * unrouted_share,
            entry[n] * ref_read_share,
            executed * t["reference_write"][w],
            entry[n],
            p,
            p * rtt,
        ]
    return rows


def run_checks(manifest, counts, result, local_exec, window):
    """Section 1's checks for one run: a list of the ones that failed."""
    bad = []
    if counts.get("ok") is not True:
        bad.append("count check not ok")
    if counts.get("failed") != 0 or result["throughput"]["failed"] != 0:
        bad.append("failed transactions")
    errs = (manifest["cluster"].get("errors") or []) + (manifest["counters"]["before"].get("errors") or []) \
        + (manifest["counters"]["after"].get("errors") or []) + (manifest["clusterCpu"].get("errors") or [])
    if errs:
        bad.append(f"counter errors: {errs[:2]}")
    if manifest["clusterCpu"].get("valid") is not True:
        bad.append("CPU sampler not valid")
    if manifest.get("emulated") or counts.get("emulated") or manifest["cluster"]["emulation"].get("emulated"):
        bad.append("emulated")
    settings = {n: v["counterSettings"].get("citus.enable_local_execution")
                for n, v in manifest["cluster"]["nodes"].items()}
    if set(settings.values()) != {local_exec}:
        bad.append(f"local execution {settings}, planned {local_exec}")
    if not (counts.get("measuredSeconds") == result.get("measuredSeconds") == window):
        bad.append(f"window {counts.get('measuredSeconds')}/{result.get('measuredSeconds')} s, planned {window}")
    return bad


def runs_of(root, session, kind, wdir, schema, clients):
    pattern = f"{kind}/*/runs/{wdir}/{schema}/workers/closed-c{clients}/*/seed-*-rep-*/manifest.json"
    return sorted((root / session).glob(pattern), key=lambda p: int(re.search(r"rep-(\d+)", str(p)).group(1)))


def load_run(path):
    d = path.parent
    return (json.loads(path.read_text()), json.loads((d / "counts.json").read_text()),
            json.loads((d / "result.json").read_text()))


def load(root):
    """Every fitted, reported and diagnostic run of section 1, after the checks; raises Stop on any failure."""
    root = pathlib.Path(root)
    failures, checks = [], []
    sessions = sorted({c[1] for c in CELLS})
    for s in sessions:
        if not (root / s).is_dir():
            failures.append(f"{s}: session missing")
            continue
        if (root / s / "RECORD").exists():
            failures.append(f"{s}: labelled RECORD")
        label = root / s / "SUPERSEDED"
        if label.exists():
            named = superseded_cells(label.read_text())
            if named is None:
                failures.append(f"{s}: superseded as a whole")
            else:
                for c in CELLS:
                    if c[1] == s and (cell_name(c[2], c[3]), c[4]) in named:
                        failures.append(f"{s}: {cell_name(c[2], c[3])} at {c[4]} is labelled superseded")
    checks.append(("labels: no listed session RECORD or wholly superseded, no listed cell superseded", not failures))
    cells = []
    for level, session, wdir, schema, clients in CELLS:
        name = f"{cell_name(wdir, schema)} @ {level} ms, {clients} clients" if level != "native" else \
            f"{cell_name(wdir, schema)} @ native, {clients} clients"
        paths = runs_of(root, session, "measured", wdir, schema, clients)
        if len(paths) != 3:
            failures.append(f"{name}: {len(paths)} measured runs, not 3")
            continue
        runs = []
        for rep, p in enumerate(paths, 1):
            m, c, r = load_run(p)
            bad = run_checks(m, c, r, "on", WINDOW)
            if bad:
                failures.append(f"{name} rep {rep}: {'; '.join(bad)}")
                continue
            try:
                rtt, rtt_source = run_rtt(m, p.parent)
                rows = regressors(m, c["executed"], rtt)
            except (Stop, KeyError) as e:
                failures.append(f"{name} rep {rep}: {e}")
                continue
            runs.append({"rep": rep, "path": str(p.relative_to(root)), "executed": c["executed"], "rtt": rtt,
                         "rttSource": rtt_source, "rows": rows,
                         "cpu": {n: cpu_seconds(m, n) for n in NODES + ("coordinator",)},
                         "uniform": m["entryShares"]["uniform"],
                         "maxShareDeviation": m["entryShares"]["maxShareDeviation"]})
        diag = None
        if wdir != "ref_read":  # amendment 11, point 7: no diagnostic run for ref-read
            dpaths = runs_of(root, session, "diagnostic", wdir, schema, clients)
            if len(dpaths) != 1:
                failures.append(f"{name}: {len(dpaths)} diagnostic runs, not 1")
            else:
                m, c, r = load_run(dpaths[0])
                bad = run_checks(m, c, r, "off", 60)
                if bad:
                    failures.append(f"{name} diagnostic: {'; '.join(bad)}")
                else:
                    diag = {"path": str(dpaths[0].relative_to(root)), "executed": c["executed"],
                            "cpu": {n: cpu_seconds(m, n) for n in NODES + ("coordinator",)},
                            "uniform": m["entryShares"]["uniform"],
                            "maxShareDeviation": m["entryShares"]["maxShareDeviation"]}
        cells.append({"name": name, "level": level, "session": session, "workload": cell_name(wdir, schema),
                      "clients": clients, "fitted": wdir != "ref_join", "runs": runs, "diagnostic": diag})
    checks.append(("42 cells, 3 measured runs each, every run passing section 1's checks", not failures))
    if failures:
        raise Stop("\n".join(failures))
    return cells, checks


# --- non-negative least squares on the normal equations (Lawson and Hanson's active set) ---

def _solve(a, b):
    """Gaussian elimination with partial pivoting; a is k x k."""
    k = len(b)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for col in range(k):
        piv = max(range(col, k), key=lambda r: abs(m[r][col]))
        if abs(m[piv][col]) < 1e-300:
            raise ZeroDivisionError("singular")
        m[col], m[piv] = m[piv], m[col]
        for r in range(col + 1, k):
            f = m[r][col] / m[col][col]
            if f:
                for j in range(col, k + 1):
                    m[r][j] -= f * m[col][j]
    x = [0.0] * k
    for r in range(k - 1, -1, -1):
        x[r] = (m[r][k] - sum(m[r][j] * x[j] for j in range(r + 1, k))) / m[r][r]
    return x


def nnls(gram, rhs):
    """min ||A x - y||^2 subject to x >= 0, given G = A'A and h = A'y.

    >>> [round(v, 6) for v in nnls([[2.0, 0.0], [0.0, 1.0]], [4.0, -1.0])]  # unconstrained (2, -1)
    [2.0, 0.0]
    >>> [round(v, 6) for v in nnls([[1.0, 1.0], [1.0, 2.0]], [3.0, 5.0])]
    [1.0, 2.0]
    """
    k = len(rhs)
    s = [math.sqrt(gram[i][i]) if gram[i][i] > 0 else 0.0 for i in range(k)]
    live = [i for i in range(k) if s[i] > 0]
    g = [[gram[i][j] / (s[i] * s[j]) for j in live] for i in live]
    h = [rhs[i] / s[i] for i in live]
    n = len(live)
    x = [0.0] * n
    passive = []
    tol = 1e-12 * max(1.0, max(abs(v) for v in h)) if h else 0.0
    for _ in range(10 * n + 10):
        w = [h[i] - sum(g[i][j] * x[j] for j in range(n)) for i in range(n)]
        cand = [i for i in range(n) if i not in passive and w[i] > tol]
        if not cand:
            break
        passive.append(max(cand, key=lambda i: w[i]))
        while True:
            zp = _solve([[g[i][j] for j in passive] for i in passive], [h[i] for i in passive])
            z = [0.0] * n
            for i, v in zip(passive, zp):
                z[i] = v
            if all(z[i] > 0 for i in passive):
                x = z
                break
            alpha = min(x[i] / (x[i] - z[i]) for i in passive if z[i] <= 0)
            x = [x[i] + alpha * (z[i] - x[i]) for i in range(n)]
            passive = [i for i in passive if x[i] > 1e-15]
            for i in range(n):
                if i not in passive:
                    x[i] = 0.0
    out = [0.0] * k
    for idx, i in enumerate(live):
        out[i] = x[idx] / s[i]
    return out


def _gram(rows_and_y):
    k = len(PARAMS)
    g = [[0.0] * k for _ in range(k)]
    h = [0.0] * k
    for row, y in rows_and_y:
        for i in range(k):
            ri = row[i]
            if ri:
                h[i] += ri * y
                gi = g[i]
                for j in range(k):
                    gi[j] += ri * row[j]
    return g, h


def _add(acc, part):
    g, h = acc
    pg, ph = part
    for i in range(len(h)):
        h[i] += ph[i]
        gi, pgi = g[i], pg[i]
        for j in range(len(h)):
            gi[j] += pgi[j]


def fit_rows(cells):
    return [(r["rows"][n], r["cpu"][n]) for c in cells if c["fitted"] for r in c["runs"] for n in NODES]


def fit(cells, resamples=RESAMPLES, seed=SEED):
    """The point estimate and the bootstrap over repetitions within cells (section 4)."""
    fitted = [c for c in cells if c["fitted"]]
    per_run = [[_gram([(r["rows"][n], r["cpu"][n]) for n in NODES]) for r in c["runs"]] for c in fitted]
    k = len(PARAMS)
    total = ([[0.0] * k for _ in range(k)], [0.0] * k)
    for runs in per_run:
        for part in runs:
            _add(total, part)
    point = nnls(*total)
    # every multiset of 3 draws from a cell's 3 runs, precomputed: a resample only looks these up
    combos = []
    for runs in per_run:
        table = {}
        for a in range(4):
            for b in range(4 - a):
                acc = ([[0.0] * k for _ in range(k)], [0.0] * k)
                for times, part in zip((a, b, 3 - a - b), runs):
                    for _ in range(times):
                        _add(acc, part)
                table[(a, b)] = acc
        combos.append(table)
    rng = random.Random(seed)
    draws = []
    for _ in range(resamples):
        acc = ([[0.0] * k for _ in range(k)], [0.0] * k)
        for table in combos:
            picks = [rng.randrange(3) for _ in range(3)]
            _add(acc, table[(picks.count(0), picks.count(1))])
        draws.append(nnls(*acc))
    intervals = []
    for i in range(k):
        vals = sorted(d[i] for d in draws)
        intervals.append((vals[int(0.025 * (resamples - 1))], vals[int(math.ceil(0.975 * (resamples - 1)))]))
    return point, intervals


def predict(row, params, with_bg=True):
    """The fit equation's value for a row; without c_bg's term it is D_n's share of the row (amendment 14).

    >>> predict([300, 10, 0, 0, 0, 0, 0, 0, 0, 0], [0.01] + [0.5] * 9), predict([300, 10] + [0] * 8, [0.01] + [0.5] * 9, False)
    (8.0, 5.0)
    """
    return sum(r * p for r, p in zip(row[0 if with_bg else 1:], params[0 if with_bg else 1:]))


def summarise(groups):
    out = {}
    for key, items in sorted(groups.items()):
        res = [i["residual"] for i in items]
        rat = [i["ratio"] for i in items]
        out[key] = {"rows": len(items), "meanResidual": statistics.fmean(res),
                    "rmsResidual": math.sqrt(statistics.fmean(r * r for r in res)),
                    "meanRatio": statistics.fmean(rat), "maxAbsRatio": max(abs(r) for r in rat)}
    return out


def report(cells, checks, point, intervals, resamples):
    rows = []
    for c in cells:
        if not c["fitted"]:
            continue
        for r in c["runs"]:
            for n in NODES:
                y = r["cpu"][n]
                f = predict(r["rows"][n], point)
                rows.append({"cell": c["name"], "level": c["level"], "workload": c["workload"], "rep": r["rep"],
                             "worker": n, "measured": y, "fitted": f, "residual": y - f,
                             "ratio": (y - f) / y if y else float("nan"), "twoPhase": r["rows"][n][8] > 0})
    by = lambda key, filt=lambda i: True: summarise(
        {k: [i for i in rows if i[key] == k and filt(i)] for k in sorted({i[key] for i in rows if filt(i)})})
    scale = {p: (1.0 if p == "c_bg" else 1e6) for p in PARAMS}
    estimates = {p: {"value": point[i] * scale[p], "low": intervals[i][0] * scale[p],
                     "high": intervals[i][1] * scale[p],
                     "unit": "CPU-seconds per second" if p == "c_bg" else
                     ("CPU-microseconds per participant per ms of RTT" if p == "b_2pc" else
                      "CPU-microseconds per operation")} for i, p in enumerate(PARAMS)}
    native = [r["rtt"] for c in cells if c["fitted"] and c["level"] == "native" for r in c["runs"]]
    nonuniform = [{"cell": c["name"], "rep": r["rep"], "maxShareDeviation": r["maxShareDeviation"]}
                  for c in cells if c["fitted"] for r in c["runs"] if not r["uniform"]]
    coordinator = {c["name"]: [r["cpu"]["coordinator"] / r["executed"] for r in c["runs"]] for c in cells}
    local_remote = []
    for c in cells:
        d = c["diagnostic"]
        if d is None:
            continue
        entry = {"cell": c["name"], "diagnosticUniform": d["uniform"],
                 "diagnosticMaxShareDeviation": d["maxShareDeviation"], "perWorker": {}}
        for n in NODES + ("sum",):
            def per_txn(cpu, executed):
                v = sum(cpu[x] for x in NODES) if n == "sum" else cpu[n]
                return v / executed
            dv = per_txn(d["cpu"], d["executed"])
            mv = [per_txn(r["cpu"], r["executed"]) for r in c["runs"]]
            mean = statistics.fmean(mv)
            entry["perWorker"][n] = {"diagnostic": dv, "measuredMean": mean, "measuredReps": mv,
                                     "difference": dv - mean, "ratio": dv / mean if mean else float("nan"),
                                     "differenceRange": [dv - max(mv), dv - min(mv)],
                                     "ratioRange": [dv / max(mv), dv / min(mv)] if min(mv) else None}
        local_remote.append(entry)
    ref_join = []
    for c in cells:
        if c["fitted"]:
            continue
        for n in NODES:
            meas = [r["cpu"][n] / r["executed"] for r in c["runs"]]
            fitted_eq = [predict(r["rows"][n], point) / r["executed"] for r in c["runs"]]
            d_n = [predict(r["rows"][n], point, with_bg=False) / r["executed"] for r in c["runs"]]
            ref_join.append({"cell": c["name"], "worker": n, "measuredPerTxn": meas,
                             "fitEquationPerTxn": fitted_eq, "dnPerTxn": d_n})
    return {
        "procedure": "docs/p4.0c-fit-procedure.md",
        "resamples": resamples, "seed": SEED,
        "checks": [{"check": c, "passed": ok} for c, ok in checks],
        "estimates": estimates,
        "fittedRows": len(rows),
        "residualsByLevel": by("level"), "residualsByWorkload": by("workload"), "residualsByWorker": by("worker"),
        "twoPhaseResidualsByLevel": by("level", lambda i: i["twoPhase"]),
        "nativeMedianRttMs": statistics.median(native) if native else None,
        "rttByLevel": {lv: [min(v), max(v)] for lv in ("0.5", "2", "native")
                       for v in [[r["rtt"] for c in cells if c["fitted"] and c["level"] == lv for r in c["runs"]]] if v},
        "rttSources": sorted({r["rttSource"] for c in cells for r in c["runs"]}),
        "nonUniformRuns": nonuniform,
        "coordinatorCpuPerTxn": coordinator,
        "localVersusRemote": local_remote,
        "refJoin": ref_join,
        "rows": rows,
    }


def text(rep):
    out = ["P4.0c fit (docs/p4.0c-fit-procedure.md)", ""]
    out.append(f"{'parameter':<12} {'value':>12} {'95% low':>12} {'95% high':>12}  unit")
    for p, e in rep["estimates"].items():
        out.append(f"{p:<12} {e['value']:>12.4f} {e['low']:>12.4f} {e['high']:>12.4f}  {e['unit']}")
    out += ["", f"rows fitted: {rep['fittedRows']}; resamples {rep['resamples']}, seed {rep['seed']}",
            f"native median RTT: {rep['nativeMedianRttMs']:.4f} ms; RTT range by level: {rep['rttByLevel']}",
            f"RTT sources: {rep['rttSources']}", ""]
    for title, key in (("residuals by level", "residualsByLevel"), ("residuals by workload", "residualsByWorkload"),
                       ("residuals by worker", "residualsByWorker"),
                       ("2PC rows' residuals by level", "twoPhaseResidualsByLevel")):
        out.append(f"{title} (CPU-seconds over the window; ratio = residual / measured)")
        for k, v in rep[key].items():
            out.append(f"  {k:<12} rows {v['rows']:>4}  mean {v['meanResidual']:>8.3f}  rms {v['rmsResidual']:>8.3f}"
                       f"  mean ratio {v['meanRatio']:>7.4f}  max |ratio| {v['maxAbsRatio']:.4f}")
        out.append("")
    out.append(f"non-uniform fitted runs: {len(rep['nonUniformRuns'])}")
    for n in rep["nonUniformRuns"]:
        out.append(f"  {n['cell']} rep {n['rep']}: {n['maxShareDeviation']:.4f}")
    out += ["", "local (measured, on) versus remote (diagnostic, off): CPU-ms per transaction, summed over workers"]
    for e in rep["localVersusRemote"]:
        s = e["perWorker"]["sum"]
        out.append(f"  {e['cell']:<40} diag {s['diagnostic'] * 1e3:8.3f}  measured {s['measuredMean'] * 1e3:8.3f}"
                   f"  ratio {s['ratio']:.3f} ({s['ratioRange'][0]:.3f}-{s['ratioRange'][1]:.3f})")
    out += ["", "ref-join (not fitted): CPU-ms per transaction per worker, measured / fit equation / D_n"]
    for e in rep["refJoin"]:
        out.append(f"  {e['cell']:<36} {e['worker']}  {statistics.fmean(e['measuredPerTxn']) * 1e3:7.3f} / "
                   f"{statistics.fmean(e['fitEquationPerTxn']) * 1e3:7.3f} / {statistics.fmean(e['dnPerTxn']) * 1e3:7.3f}")
    out += ["", "coordinator CPU-ms per transaction (reps)"]
    for k, v in rep["coordinatorCpuPerTxn"].items():
        out.append(f"  {k:<40} " + " ".join(f"{x * 1e3:.4f}" for x in v))
    out += ["", "checks:"] + [f"  {'ok  ' if c['passed'] else 'FAIL'} {c['check']}" for c in rep["checks"]]
    return "\n".join(out) + "\n"


def main(argv):
    args = argv[1:]
    resamples = RESAMPLES
    if "--resamples" in args:
        i = args.index("--resamples")
        resamples = int(args[i + 1])
        del args[i:i + 2]
    if len(args) != 2:
        sys.exit(__doc__)
    root, out = pathlib.Path(args[0]), pathlib.Path(args[1])
    try:
        cells, checks = load(root)
    except Stop as e:
        print("STOP: a check of section 1 failed; nothing is fitted\n" + str(e), file=sys.stderr)
        return 1
    point, intervals = fit(cells, resamples)
    rep = report(cells, checks, point, intervals, resamples)
    out.mkdir(parents=True, exist_ok=True)
    (out / "fit.json").write_text(json.dumps(rep, indent=1))
    (out / "fit.txt").write_text(text(rep))
    print(text(rep))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
