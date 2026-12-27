#!/usr/bin/env python3
"""P4.0c's predicted ranking table (plan section 4.2, item 2), from the frozen refit, for every planned validation
point (amendment 18). Committed before any validation run.

    python3 bench/calibration/ranking.py REFIT_JSON OUT_DIR [--driver JAR] [--cli JAR]

The points (amendment 18, points 1 and 2):
  - banking C vs A at rank offsets 0, 1, 8, 13, 21, s in 0.9, 1.0, 1.1, 1.2, 1.25, 1.3, 1.35, 1.4, 1.5, at 0.5 ms;
  - banking at offset 0, s in 1.0, 1.2, 1.25, 1.3, 1.4 (the minimum subset), also at native and 2 ms;
  - TPC-C W vs S at remote 0, 0.01, 0.1, 0.3, 0.6, 1.0 (pay_remote 0.15), at 0.5 ms.

Per point and layout, from the model (examples/cost, the CLI's `cost --json` and the driver's `touches --json`):
  - P0 (section 4.2): the lower M4 bottleneck load wins on throughput; the lower 2PC share wins on p99 (H2).
  - P1 (section 1a, amendments 1, 14 and 16): per worker n, with the model's per-transaction counts and mode (b)'s
    round-robin entry shares (amendment 1, point 2),
      D_n = c_read R_n + c_write W_n + c_shard U_n + c_stmt_scan F_n + c_ref_read Q_n + c_ref_write V_n
            + c_plan E_n + c_2pc P_n
    in the frozen refit's costs for the point's level (CPU-microseconds), and X = min_n cores_n / D_n with
    cores_n = 1 (amendment 6), in transactions per second. The coordinator has no demand in mode (b). Higher X wins.
  - s* (amendment 18, point 3): per predictor, offset and RTT, where X_A - X_C (P1) or L_C - L_A (P0) changes sign,
    by linear interpolation between adjacent planned s values at that offset and RTT.
  - TPC-C S (amendment 18, point 4): the repartition join is excluded (cost 0) and flagged; a diagnostic X prices it
    as an unrouted read of every shard of order_line and stock (c_shard per shard on its node) plus one c_stmt_scan
    at the entry node (1/3 per worker).
  - Ties (point 6): layouts within 1e-9 relative name no winner.

Resemblance to the refit's failed adequacy workloads (an operational note, not pre-registered and not scored): a
point resembles a failed workload at its level when it has the operation that workload exercises:
  point-read: routed reads; point-write: routed writes; scan-k: unrouted statements over k shards;
  ref-read / ref-write: standalone reference reads / reference writes; twopc-2 / twopc-3: 2PC transactions (by the
  mean participants, under or over 2.5); twopc-1x2 / twopc-1x3: more than one routed write per transaction.
With each, the share of the bottleneck node's D_n carried by the costs that workload's rows weigh most
(point-write: c_write; scan-k: c_shard and c_stmt_scan; twopc-*: c_2pc and c_write; point-read: c_read;
ref-*: their own cost).

Writes OUT_DIR/ranking.json and OUT_DIR/ranking.txt. Plain Python and the two jars, no third-party packages.
"""
import hashlib
import json
import os
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
EXAMPLES = ROOT / "examples" / "cost"
DRIVER = ROOT / "shardml.bench" / "target" / "shardml.bench-1.0.0-SNAPSHOT-driver.jar"
CLI = ROOT / "shardml.cli" / "target" / "shardml.cli-1.0.0-SNAPSHOT-cli.jar"

PARAMS = ("c_read", "c_write", "c_shard", "c_stmt_scan", "c_ref_read", "c_ref_write", "c_plan", "c_2pc")
WORKERS = ("w1", "w2", "w3")
S_GRID = (0.9, 1.0, 1.1, 1.2, 1.25, 1.3, 1.35, 1.4, 1.5)
MINIMUM_S = (1.0, 1.2, 1.25, 1.3, 1.4)
OFFSETS = (0, 1, 8, 13, 21)
REMOTE = (0, 0.01, 0.1, 0.3, 0.6, 1.0)
PHASE3_S_STAR = {0: 1.277, 1: 0.980, 8: 0.946, 13: None, 21: 1.380}  # examples/cost/README.md (grid 0.5 .. 1.4)
TIE = 1e-9

BANKING = ("banking.workload", "banking-by-customer.shardml", "banking-by-account.shardml")
TPCC = ("tpcc.workload", "tpcc-by-warehouse.shardml", "tpcc-stock-by-item.shardml")
SHORT = {"banking_by_customer": "C", "banking_by_account": "A", "tpcc_by_warehouse": "W", "tpcc_stock_by_item": "S"}
# amendment 18, point 4's diagnostic: S's order_line (warehouse group) and stock (its own group), 32 shards each,
# bucket i on the database's node i mod 3 in declaration order w2, w3, w1 (PlacementResolver): 11, 11, 10 each
REPARTITION_SHARDS = {"w2": 22, "w3": 22, "w1": 20}


class Stop(Exception):
    pass


def points():
    """Every planned point as (example, offset, param, value, level), in table order.

    >>> p = points()
    >>> len(p), sum(1 for x in p if x[0] == "banking"), sum(1 for x in p if x[0] == "tpcc")
    (61, 55, 6)
    >>> sorted({x[4] for x in p if x[0] == "banking" and x[4] != "0.5"})
    ['2', 'native']
    """
    out = []
    for level in ("native", "0.5", "2"):
        for k in OFFSETS:
            if level != "0.5" and k != 0:
                continue
            for s in (S_GRID if level == "0.5" else MINIMUM_S):
                out.append(("banking", k, "s", s, level))
    for r in REMOTE:
        out.append(("tpcc", 0, "remote", r, "0.5"))
    return out


def vector(profile, worker):
    """P1's eight per-transaction counts for one worker, in PARAMS order, from a touch profile (mode (b)).

    >>> t = {k: dict(w1=0, w2=0, w3=0) for k in ("routed_read", "routed_write", "unrouted_read", "unrouted_write",
    ...      "reference_read", "reference_write")}
    >>> e = {k: dict(w1=0, w2=0, w3=0) for k in t}
    >>> t["routed_write"]["w1"] = 0.5; t["unrouted_read"]["w1"] = 0.2
    >>> e["routed_write"]["w1"] = 2 / 3; e["unrouted_read"]["w1"] = 0.02 / 3; e["reference_read"]["w1"] = 0.1
    >>> p = {"touches": t, "entry_statements": e, "two_phase_participation": dict(w1=0.3, w2=0, w3=0)}
    >>> [round(v, 4) for v in vector(p, "w1")]
    [0, 0.5, 0.2, 0.0067, 0.1, 0, 0.7733, 0.3]
    """
    t, e = profile["touches"], profile["entry_statements"]
    return [
        t["routed_read"][worker],
        t["routed_write"][worker],
        t["unrouted_read"][worker] + t["unrouted_write"][worker],
        e["unrouted_read"][worker] + e["unrouted_write"][worker],
        e["reference_read"][worker],
        t["reference_write"][worker],
        sum(e[k][worker] for k in e),
        profile["two_phase_participation"][worker],
    ]


def with_repartition(profile, worker):
    """vector() with amendment 18, point 4's diagnostic pricing of the repartition join added."""
    x = vector(profile, worker)
    r = profile["repartition_statements"]
    x[2] += r * REPARTITION_SHARDS[worker]
    x[3] += r / len(WORKERS)
    return x


def demand(x, costs):
    """D_n in CPU-microseconds per transaction; None when it needs a missing cost (amendment 17).

    >>> demand([1, 1, 0, 0, 0, 0, 3, 0.5], [300, 200, 0, 0, 0, 0, 250, 280])
    1390.0
    >>> demand([1, 0, 0, 0, 0, 0, 0, 0], [None] + [1] * 7) is None
    True
    """
    if any(c is None and a for a, c in zip(x, costs)):
        return None
    return sum(a * c for a, c in zip(x, costs) if c is not None)


def throughput(profile, costs, vec=vector):
    """X = min_n 1 / D_n (one core per node), tx/s, with the bottleneck worker and every D_n."""
    d = {w: demand(vec(profile, w), costs) for w in WORKERS}
    if any(v is None for v in d.values()):
        return None, None, d
    worst = max(WORKERS, key=lambda w: d[w])
    return 1e6 / d[worst], worst, d


def winner(a_name, a, b_name, b, higher):
    """The winning layout's name, or None for a tie (amendment 18, point 6) or a missing value.

    >>> winner("C", 10.0, "A", 9.0, True), winner("C", 10.0, "A", 9.0, False), winner("C", 1.0, "A", 1.0, True)
    ('C', 'A', None)
    """
    if a is None or b is None:
        return None
    if abs(a - b) <= TIE * max(abs(a), abs(b)):
        return None
    return (a_name if a > b else b_name) if higher else (a_name if a < b else b_name)


def crossings(xs, ds):
    """Every s where d changes sign, by linear interpolation between adjacent points (amendment 18, point 3).
    A d of exactly 0 at a point between opposite signs is a crossing at that point.

    >>> crossings([1.0, 1.2, 1.25, 1.3], [-2.0, -1.0, 1.0, 2.0])
    [1.225]
    >>> crossings([1.0, 1.1], [1.0, 2.0]), crossings([1.0, 1.1, 1.2], [-1.0, 0.0, 1.0])
    ([], [1.1])
    >>> crossings([1.0, 1.1, 1.2], [-1.0, 1.0, -1.0]), crossings([1.0, 1.1, 1.2], [1.0, 0.0, 1.0])
    ([1.05, 1.15], [])
    """
    out = []
    nonzero = [i for i, d in enumerate(ds) if d != 0]
    for i, j in zip(nonzero, nonzero[1:]):
        a, b = ds[i], ds[j]
        if (a < 0) == (b < 0):
            continue
        if j == i + 1:
            out.append(round(xs[i] + (xs[j] - xs[i]) * a / (a - b), 6))
        else:
            out.append(xs[i + 1])
    return out


def resemblance(profile, d_bottleneck, costs, worst, failed):
    """The failed adequacy workloads at the point's level that the point resembles, with the cost shares."""
    st = profile["statements"]
    t = profile["touches"]
    x = vector(profile, worst)
    share = lambda idx: (sum(x[i] * costs[i] for i in idx) / d_bottleneck) if d_bottleneck else 0.0  # noqa: E731
    have = {}
    if st["routed_read"] > 0:
        have["point-read"] = share([0])
    if st["routed_write"] > 0:
        have["point-write"] = share([1])
    unrouted = st["unrouted_read"] + st["unrouted_write"]
    if unrouted > 0:
        shards = round(sum(t["unrouted_read"][w] + t["unrouted_write"][w] for w in WORKERS) / unrouted)
        have[f"scan-{shards}"] = share([2, 3])
    if st["reference_read"] > 0:
        have["ref-read"] = share([4])
    if st["reference_write"] > 0:
        have["ref-write"] = share([5])
    p2pc = profile["two_phase"]
    if p2pc > 0:
        mean = sum(profile["two_phase_participation"][w] for w in WORKERS) / p2pc
        have["twopc-2" if mean < 2.5 else "twopc-3"] = share([1, 7])
    if st["routed_write"] > 1:
        have["twopc-1x2"] = share([1, 7])
        have["twopc-1x3"] = share([1, 7])
    return {w: round(v, 4) for w, v in have.items() if w in failed}


def java():
    home = os.environ.get("JAVA_HOME")
    return str(pathlib.Path(home) / "bin" / "java") if home else "java"


def run_json(jar, command, args):
    p = subprocess.run([java(), "-jar", str(jar), command, "--json", *args], cwd=EXAMPLES, capture_output=True,
                       text=True)
    if p.returncode != 0:
        raise Stop(f"{command} {' '.join(args)} failed ({p.returncode}): {p.stderr.strip()[-400:]}")
    j = json.loads(p.stdout)
    return j if isinstance(j, list) else [j]


def model(example, offset, param, value, driver, cli):
    files = BANKING if example == "banking" else TPCC
    args = ["--set", f"{param}={value}", "--rank-offset", str(offset), *files]
    profiles = run_json(driver, "touches", args)
    reports = run_json(cli, "cost", args)
    out = {}
    for p, r in zip(profiles, reports):
        if p["layout"] != r["layout"]:
            raise Stop(f"layout order differs: {p['layout']} vs {r['layout']}")
        if abs(p["two_phase"] - r["distributed"]["twoPhase"]) > 1e-6:
            raise Stop(f"2PC share differs between touches and cost for {p['layout']}")
        out[SHORT[p["layout"]]] = {"profile": p, "bottleneck": r["load"]["bottleneck"], "maxNode": r["load"]["maxNode"],
                                   "twoPhase": r["distributed"]["twoPhase"]}
    return out


def sha256(path):
    return hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()


def build(refit_path, driver=DRIVER, cli=CLI):
    refit = json.loads(pathlib.Path(refit_path).read_text())
    costs, failed = {}, {}
    for level, lv in refit["levels"].items():
        est = lv["estimates"]
        costs[level] = [None if est[k]["missing"] else est[k]["value"] for k in PARAMS]
        failed[level] = sorted(w for w, a in lv["adequacy"].items() if not a["passed"])
    rows = []
    cache = {}
    for example, offset, param, value, level in points():
        key = (example, offset, param, value)
        if key not in cache:
            cache[key] = model(example, offset, param, value, driver, cli)
        m = cache[key]
        names = ("C", "A") if example == "banking" else ("W", "S")
        row = {"example": example, "offset": offset, param: value, "level": level, "layouts": {}}
        for n in names:
            prof = m[n]["profile"]
            x, worst, d = throughput(prof, costs[level])
            lay = {"P1_X": x, "P1_bottleneck": worst, "D": d, "P0_bottleneck": m[n]["bottleneck"],
                   "P0_maxNode": m[n]["maxNode"], "twoPhase": m[n]["twoPhase"],
                   "resembles": resemblance(prof, d[worst] if worst else None, costs[level], worst, failed[level])
                   if worst else None}
            if prof.get("repartition_statements"):
                xd, wd, dd = throughput(prof, costs[level], with_repartition)
                lay["repartitionStatements"] = prof["repartition_statements"]
                lay["flag"] = "repartition join unpriced"
                lay["P1_X_repartition_diagnostic"] = xd
                lay["P1_bottleneck_repartition_diagnostic"] = wd
            row["layouts"][n] = lay
        a, b = names
        la, lb = row["layouts"][a], row["layouts"][b]
        row["P0_winner"] = winner(a, la["P0_bottleneck"], b, lb["P0_bottleneck"], higher=False)
        row["P0_p99_winner"] = winner(a, la["twoPhase"], b, lb["twoPhase"], higher=False)
        row["P1_winner"] = winner(a, la["P1_X"], b, lb["P1_X"], higher=True)
        row["P1_ratio"] = (lb["P1_X"] / la["P1_X"]) if la["P1_X"] and lb["P1_X"] else None
        if "P1_X_repartition_diagnostic" in lb or "P1_X_repartition_diagnostic" in la:
            xa = la.get("P1_X_repartition_diagnostic", la["P1_X"])
            xb = lb.get("P1_X_repartition_diagnostic", lb["P1_X"])
            row["P1_winner_repartition_diagnostic"] = winner(a, xa, b, xb, higher=True)
        row["disagree"] = row["P0_winner"] != row["P1_winner"]
        rows.append(row)
    s_star = []
    for level in ("native", "0.5", "2"):
        for k in OFFSETS:
            sel = [r for r in rows if r["example"] == "banking" and r["offset"] == k and r["level"] == level]
            if not sel:
                continue
            xs = [r["s"] for r in sel]
            p1 = crossings(xs, [r["layouts"]["A"]["P1_X"] - r["layouts"]["C"]["P1_X"] for r in sel])
            p0 = crossings(xs, [r["layouts"]["C"]["P0_bottleneck"] - r["layouts"]["A"]["P0_bottleneck"] for r in sel])
            s_star.append({"level": level, "offset": k, "grid": xs, "P1": p1, "P0": p0, "phase3": PHASE3_S_STAR[k],
                           "scoredByH3": k != 13})
    return {
        "plan": "section 4.2 item 2; amendments 1, 6, 14, 16, 17, 18",
        "refit": {"path": str(pathlib.Path(refit_path)), "sha256": sha256(refit_path)},
        "jars": {"driver": sha256(driver), "cli": sha256(cli)},
        "examples": {f: sha256(EXAMPLES / f) for f in BANKING + TPCC},
        "costs": {lv: dict(zip(PARAMS, c)) for lv, c in costs.items()},
        "failedAdequacy": failed,
        "rows": rows,
        "sStar": s_star,
        "modeA": "no P1 prediction (amendment 18, point 5); P0's winner is the 0.5 ms minimum-subset rows' P0 winner",
    }


def _x(v):
    return "missing" if v is None else f"{v:.1f}"


def _star(v):
    return ", ".join(f"{s:.3f}" for s in v) if v else "none in grid"


def text(rep):
    out = ["Predicted ranking table (P4.0c, plan section 4.2 item 2), from the frozen refit, amendment 18's points",
           f"refit {rep['refit']['path']} sha256 {rep['refit']['sha256'][:12]}",
           "P1: X = min_n 1 / D_n, tx/s (one core per node, mode (b)); P0: lower M4 bottleneck load wins; "
           "P0 p99: lower 2PC share (H2)",
           "resembles: failed adequacy workloads at the point's level, with the share of the bottleneck D_n they "
           "weigh (operational note, not scored)", ""]
    head = (f"{'example':8} {'level':6} {'off':>3} {'s/remote':>8}  {'P0 L':>15} {'P0':>3} {'P0p99':>5}  "
            f"{'P1 X':>17} {'X2/X1':>6} {'P1':>3} {'!':1}  resembles")
    out.append(head)
    for r in sorted(rows_sorted(rep["rows"])):
        r = r[-1]
        a, b = list(r["layouts"])
        la, lb = r["layouts"][a], r["layouts"][b]
        v = r.get("s", r.get("remote"))
        res = sorted(set(la["resembles"] or {}) | set(lb["resembles"] or {}))
        note = "; ".join(w + " (" + ", ".join(f"{n} {lay['resembles'][w]:.0%}" for n, lay in ((a, la), (b, lb))
                                             if w in (lay["resembles"] or {})) + ")" for w in res)
        out.append(f"{r['example']:8} {r['level']:6} {r['offset']:>3} {v:>8}  "
                   f"{la['P0_bottleneck']:7.4f}/{lb['P0_bottleneck']:7.4f} {r['P0_winner'] or '-':>3} "
                   f"{r['P0_p99_winner'] or '-':>5}  {_x(la['P1_X']):>8}/{_x(lb['P1_X']):>8} "
                   f"{(r['P1_ratio'] or 0):6.3f} {r['P1_winner'] or '-':>3} {'*' if r['disagree'] else ' '}  {note}")
        if "P1_winner_repartition_diagnostic" in r:
            out.append(f"{'':8} {'':6} {'':>3} {'':>8}  S: repartition join unpriced (flag); diagnostic X_S "
                       f"{_x(lb.get('P1_X_repartition_diagnostic'))}, winner "
                       f"{r['P1_winner_repartition_diagnostic'] or '-'} (not scored)")
    out += ["", "* = P0 and P1 name different winners", "", "s* (banking, X_A - X_C for P1, L_C - L_A for P0):"]
    for s in rep["sStar"]:
        out.append(f"  {s['level']:6} offset {s['offset']:>2}: P1 {_star(s['P1'])}; P0 {_star(s['P0'])}; "
                   f"Phase 3 {s['phase3'] if s['phase3'] is not None else 'none in [0, 1.4]'}"
                   f"{'' if s['scoredByH3'] else ' (offset 13: reported, not scored)'}; grid {s['grid'][0]}..{s['grid'][-1]}")
    out += ["", "TPC-C: H4 scores P1 only (section 4.2: P0's metrics disagree, section 0); P0's M4 winner is listed.",
            "Mode (a): " + rep["modeA"] + ".",
            "Costs per level (CPU-us per operation): "]
    for lv, c in rep["costs"].items():
        out.append(f"  {lv:6} " + ", ".join(f"{k} {_x(v)}" for k, v in c.items()))
    out.append("Failed adequacy workloads per level: " + "; ".join(f"{lv}: {', '.join(w)}"
                                                                  for lv, w in rep["failedAdequacy"].items()))
    return "\n".join(out) + "\n"


def rows_sorted(rows):
    order = {"native": 0, "0.5": 1, "2": 2}
    for i, r in enumerate(rows):
        yield (r["example"], order[r["level"]], r["offset"], r.get("s", r.get("remote")), i, r)


def main(argv):
    args = list(argv)
    driver, cli = DRIVER, CLI
    while "--driver" in args:
        i = args.index("--driver"); driver = pathlib.Path(args[i + 1]); del args[i:i + 2]  # noqa: E702
    while "--cli" in args:
        i = args.index("--cli"); cli = pathlib.Path(args[i + 1]); del args[i:i + 2]  # noqa: E702
    if len(args) != 2:
        print(__doc__.split("\n\n")[1], file=sys.stderr)
        return 2
    refit_path, out_dir = args
    try:
        rep = build(refit_path, driver, cli)
    except Stop as e:
        print(f"ranking: {e}", file=sys.stderr)
        return 1
    out = pathlib.Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "ranking.json").write_text(json.dumps(rep, indent=2) + "\n")
    t = text(rep)
    (out / "ranking.txt").write_text(t)
    print(t, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
