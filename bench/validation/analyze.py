#!/usr/bin/env python3
"""The minimum subset's closed-loop analysis (plan sections 4.1 and 4.2, H1 and H3; section 6, P4.7; amendments 18
and 20).
Committed before any validation run.

    python3 bench/validation/analyze.py SESSION_DIR OUT_DIR [--ranking RANKING_JSON]

SESSION_DIR is a bench/validation/session.py session (its plan.json). RANKING_JSON is the predicted ranking table
committed with P4.0c (default: docs/p4.0c/ranking-20261227T233516Z/ranking.json); P0's and P1's winners and s* come
from it, never from the measurements.

Per point (s), from the measured runs (committed transactions per second over the 300 s window; superseded runs,
amendment 13, point 4, are left out; a layout that is a gap makes the point missing):
  - the difference A - C and the ratio A / C of the layouts' mean throughputs, with a 95% interval from a bootstrap
    over runs (plan 4.1: 10,000 resamples, runs the unit; each layout's runs resampled with replacement, seed 1;
    percentile interval);
  - decided when the difference's interval excludes 0; the measured winner of a decided point is the layout with the
    higher mean;
  - P0's and P1's winners (the ranking table at the session's level and offset) right or wrong at each decided point.
Across the points (plan 4.1, 4.2 H1): for each predictor, right / decided as a count and a percentage, with the
undecided points listed, and the one-sided sign test against chance. The minimum subset's reading (plan 4.1): with
all 5 points decided, 5 of 5 passes the sign test (p = 0.031); 4 of 5 is a near-miss (p = 0.19), neither success
nor failure; fewer than 5 decided is inconclusive. H1's general rule (>= 80% right and the sign test passed:
success; < 60%: failure; otherwise inconclusive) is printed beside it. The full matrix decides the claim.
Measured s*_m (plan 4.1, amendment 18, point 3): where the mean difference A - C changes sign, by linear
interpolation between adjacent points; the bootstrap gives its 95% interval over the resamples that have a
crossing, and the share of resamples with one. H3 at offset 0 (plan 4.2) is computed against P1's s* and printed
as provisional: the minimum subset's grid (1.0 to 1.4) is narrower than H3's [0.9, 1.5], so it is not scored here.
Reported beside each point, not judged (amendment 20, point 3): per layout its plateau N and probes; "plateau at
the top step" when the plateau is the highest step it ran (129, or the last below the slot cap), so throughput was
still rising; "bottleneck not saturated" when P1's predicted bottleneck (and P0's, where it differs) is not
saturated (mean CPU over the measured window above 0.85 of its cores, section 2.6) in a measured run, with its mean
CPU; and the top hot keys (citus_stat_tenants), recorded, not compared or scored (amendment 20, point 2).
Diagnostics, reported, not judged: section 2.6's saturation flag (a saturated node other than the predicted
bottleneck, P1's and P0's, or the coordinator), entry-share uniformity (amendment 3), the driver's CPU, the peak
client backends, and the diagnostic runs' count checks.

Writes OUT_DIR/analysis.json, analysis.txt and figure.svg (measured A / C with intervals, P1's predicted ratio, P1's
and P0's s*, and s*_m). Plain Python, no third-party packages.
"""
import json
import math
import pathlib
import random
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "bench" / "calibration"))
import ranking as rk  # noqa: E402  (crossings: the same interpolation as the predicted s*)

RANKING = ROOT / "docs" / "p4.0c" / "ranking-20261227T233516Z" / "ranking.json"
RESAMPLES = 10_000
SEED = 1
LEVEL = {"0": "native", "native": "native", "0.5": "0.5", "2": "2"}
H3_RANGE = (0.9, 1.5)
SATURATED = 0.85  # section 2.6, CpuSampler.THRESHOLD
WORKER = {"w1": "worker1", "w2": "worker2", "w3": "worker3"}


def mean(xs):
    return sum(xs) / len(xs)


def percentile(sorted_xs, q):
    """The q-quantile of a sorted list, by linear interpolation between order statistics.

    >>> percentile([1.0, 2.0, 3.0, 4.0], 0.5), percentile([1.0, 2.0, 3.0, 4.0], 0.0), percentile([5.0], 0.975)
    (2.5, 1.0, 5.0)
    """
    if len(sorted_xs) == 1:
        return sorted_xs[0]
    pos = q * (len(sorted_xs) - 1)
    lo = math.floor(pos)
    hi = min(lo + 1, len(sorted_xs) - 1)
    return sorted_xs[lo] + (sorted_xs[hi] - sorted_xs[lo]) * (pos - lo)


def sign_test(right, n):
    """One-sided sign test against p = 0.5: P(X >= right), X ~ Binomial(n, 0.5) (plan 4.1).

    >>> round(sign_test(5, 5), 4), round(sign_test(4, 5), 4), round(sign_test(8, 9), 4), sign_test(0, 0)
    (0.0312, 0.1875, 0.0195, 1.0)
    """
    if n == 0:
        return 1.0
    return sum(math.comb(n, i) for i in range(right, n + 1)) / 2 ** n


def resample_means(rng, runs):
    return mean([runs[rng.randrange(len(runs))] for _ in runs])


def bootstrap(points, resamples=RESAMPLES, seed=SEED):
    """Per point the bootstrap's (differences, ratios), and per resample the first crossing of A - C (or None).

    points: [(s, C runs, A runs)] in s order. One generator for the whole bootstrap, the points resampled together in
    each resample, so the crossing of a resample uses that resample's means at every point.

    >>> pts = [(1.0, [100.0, 101.0, 99.0], [90.0, 91.0, 89.0]), (1.2, [90.0, 91.0, 89.0], [100.0, 101.0, 99.0])]
    >>> diffs, ratios, cross = bootstrap(pts, resamples=200)
    >>> max(diffs[0]) < 0 < min(diffs[1]), all(c is not None and 1.0 < c < 1.2 for c in cross)
    (True, True)
    """
    rng = random.Random(seed)
    diffs = [[] for _ in points]
    ratios = [[] for _ in points]
    cross = []
    for _ in range(resamples):
        ds = []
        for i, (_, c, a) in enumerate(points):
            mc, ma = resample_means(rng, c), resample_means(rng, a)
            diffs[i].append(ma - mc)
            ratios[i].append(ma / mc if mc else math.inf)
            ds.append(ma - mc)
        found = rk.crossings([p[0] for p in points], ds)
        cross.append(found[0] if found else None)
    return diffs, ratios, cross


def h1_reading(right, decided, points):
    """The minimum subset's reading (plan 4.1) and H1's general rule (plan 4.2) for one predictor.

    >>> h1_reading(5, 5, 5)[0], h1_reading(4, 5, 5)[0], h1_reading(4, 4, 5)[0]
    ('5 of 5: passes the sign test (p = 0.031)', '4 of 5: a near-miss (p = 0.19), neither success nor failure', 'inconclusive: 4 of 5 points decided')
    >>> h1_reading(8, 9, 9)[1], h1_reading(5, 9, 9)[1], h1_reading(6, 9, 9)[1]
    ('success', 'failure', 'inconclusive')
    """
    if points == 5:
        if decided < 5:
            subset = f"inconclusive: {decided} of 5 points decided"
        elif right == 5:
            subset = "5 of 5: passes the sign test (p = 0.031)"
        elif right == 4:
            subset = "4 of 5: a near-miss (p = 0.19), neither success nor failure"
        else:
            subset = f"{right} of 5"
    else:
        subset = f"{right} of {decided} decided (not the 5-point minimum subset)"
    if decided == 0:
        general = "inconclusive"
    else:
        share = right / decided
        if share >= 0.8 and sign_test(right, decided) <= 0.05:
            general = "success"
        elif share < 0.6:
            general = "failure"
        else:
            general = "inconclusive"
    return subset, general


def h3_provisional(measured, predicted):
    """Plan 4.2's H3 rule at offset 0, applied provisionally: (verdict, |s*_m - s*_P1| or None).

    >>> h3_provisional(1.15, 1.109)[0], h3_provisional(1.45, 1.109)[0], h3_provisional(None, 1.109)[0]
    ('success', 'failure', 'failure')
    >>> h3_provisional(1.3, 1.109)[0], h3_provisional(None, None)[0]
    ('inconclusive', 'no crossover measured or predicted')
    """
    lo, hi = H3_RANGE
    if measured is None or not lo <= measured <= hi:
        if predicted is not None:
            return "failure", None
        return "no crossover measured or predicted", None
    if predicted is None:
        return "inconclusive", None
    d = abs(measured - predicted)
    if d <= 0.10:
        return "success", d
    if d > 0.25:
        return "failure", d
    return "inconclusive", d


def node(name):
    return name.split(":")[0]


def saturation_flags(run, predicted):
    """Section 2.6: the saturated nodes of a run other than the predicted bottleneck, the coordinator included.

    >>> saturation_flags({"saturatedNodes": ["worker2:5432", "coordinator:5432"]}, "worker2")
    ['coordinator']
    >>> saturation_flags({"saturatedNodes": ["worker2:5432"]}, "worker1"), saturation_flags({}, "worker1")
    (['worker2'], [])
    """
    return [node(n) for n in (run.get("saturatedNodes") or []) if node(n) != predicted]


def cpu_of(run, name):
    """A run's mean CPU (share of its cores) on the node called name, or None.

    >>> cpu_of({"nodeCpu": {"worker2:5432": 0.91}}, "worker2"), cpu_of({}, "worker2")
    (0.91, None)
    """
    return next((v for n, v in (run.get("nodeCpu") or {}).items() if node(n) == name), None)


def layout_report(L, p1, p0):
    """Amendment 20, point 3 for one layout at one point: its plateau, whether that is the top step it ran, and its
    predicted bottlenecks' CPU in the measured runs.

    >>> L = {"probes": {"9": 1.0, "18": 2.0}, "plateau": 18, "overCapStep": None,
    ...      "measured": [{"nodeCpu": {"worker1:5432": 0.97, "worker2:5432": 0.6}, "hotKeys": []}]}
    >>> r = layout_report(L, "worker1", "worker2")
    >>> r["plateauAtTop"], r["bottleneckNotSaturated"], r["bottleneckCpu"]
    (True, ['P0 worker2'], {'P1 worker1': 0.97, 'P0 worker2': 0.6})
    """
    steps = sorted(int(n) for n in (L.get("probes") or {}))
    top = steps[-1] if steps else None
    named = [("P1", p1)] + ([("P0", p0)] if p0 != p1 else [])
    cpu, unsat = {}, []
    for pred, name in named:
        vals = [cpu_of(r, name) for r in L.get("measured", [])]
        vals = [v for v in vals if v is not None]
        cpu[f"{pred} {name}"] = mean(vals) if vals else None
        if vals and any(v <= SATURATED for v in vals):
            unsat.append(f"{pred} {name}")
    busiest = {}
    for r in L.get("measured", []):
        for n, v in (r.get("nodeCpu") or {}).items():
            busiest.setdefault(node(n), []).append(v)
    hot = (L.get("measured") or [{}])[0].get("hotKeys") or []
    return {"plateau": L.get("plateau"), "probes": L.get("probes"), "topStep": top, "overCapStep": L.get("overCapStep"),
            "plateauAtTop": top is not None and L.get("plateau") == top, "bottleneckCpu": cpu,
            "bottleneckNotSaturated": unsat, "nodeCpu": {n: mean(v) for n, v in sorted(busiest.items())},
            "hotKeys": hot}


def analyse(plan, table, resamples=RESAMPLES, seed=SEED):
    level = LEVEL[str(plan["rtt"])]
    offset = plan["offset"]
    rows = {r["s"]: r for r in table["rows"]
            if r["example"] == "banking" and r["level"] == level and r["offset"] == offset}
    s_star = next((x for x in table["sStar"] if x["level"] == level and x["offset"] == offset), None)
    points, missing, diag, lays = [], [], [], {}
    for key, rec in sorted(plan["pointsDone"].items(), key=lambda kv: float(kv[0])):
        s = float(key)
        if s not in rows:
            raise ValueError(f"s={s} is not in the ranking table at level {level}, offset {offset}")
        layouts = rec.get("layouts", {})
        if set(layouts) != {"C", "A"} or any(layouts[l].get("gap") for l in layouts) \
                or any(len(layouts[l].get("measured", [])) < plan["reps"] for l in layouts):
            missing.append({"s": s, "reason": "a gap or incomplete runs (amendment 13, point 4; plan 4.3)"})
            continue
        runs = {l: [r["committedPerSecond"] for r in layouts[l]["measured"]] for l in ("C", "A")}
        points.append((s, runs["C"], runs["A"]))
        for l in ("C", "A"):
            lay = rows[s]["layouts"][l]
            p1 = WORKER[lay["P1_bottleneck"]]
            p0 = WORKER[lay["P0_maxNode"]]
            lays.setdefault(s, {})[l] = layout_report(layouts[l], p1, p0)
            for r in layouts[l]["measured"]:
                diag.append({"s": s, "layout": l, "rep": r["rep"], "clients": r["clients"],
                             "committedPerSecond": r["committedPerSecond"], "uniform": r["uniform"],
                             "maxShareDeviation": r["maxShareDeviation"], "driverCpuMean": r.get("driverCpuMean"),
                             "workerPeak": r.get("workerPeak"), "saturatedNodes": r.get("saturatedNodes"),
                             "flaggedVsP1": saturation_flags(r, p1), "flaggedVsP0": saturation_flags(r, p0)})
    diffs, ratios, cross = bootstrap(points, resamples, seed) if points else ([], [], [])
    out_points = []
    for i, (s, c, a) in enumerate(points):
        d = sorted(diffs[i])
        q = sorted(ratios[i])
        mc, ma = mean(c), mean(a)
        lo, hi = percentile(d, 0.025), percentile(d, 0.975)
        decided = lo > 0 or hi < 0
        measured = ("A" if ma > mc else "C") if decided else None
        row = rows[s]
        out_points.append({
            "s": s, "C": c, "A": a, "meanC": mc, "meanA": ma, "difference": ma - mc, "differenceCI": [lo, hi],
            "ratio": ma / mc, "ratioCI": [percentile(q, 0.025), percentile(q, 0.975)], "decided": decided,
            "measuredWinner": measured, "P0": row["P0_winner"], "P1": row["P1_winner"],
            "P1ratio": row["P1_ratio"], "P0right": (row["P0_winner"] == measured) if decided else None,
            "P1right": (row["P1_winner"] == measured) if decided else None, "layouts": lays[s]})
    decided = [p for p in out_points if p["decided"]]
    scores = {}
    for pred in ("P1", "P0"):
        right = sum(1 for p in decided if p[pred + "right"])
        subset, general = h1_reading(right, len(decided), len(plan["points"]))
        scores[pred] = {"right": right, "decided": len(decided),
                        "percent": (100 * right / len(decided)) if decided else None,
                        "signTestP": sign_test(right, len(decided)), "minimumSubset": subset, "h1Rule": general,
                        "undecided": [p["s"] for p in out_points if not p["decided"]]}
    xs = [p["s"] for p in out_points]
    found = rk.crossings(xs, [p["difference"] for p in out_points]) if out_points else []
    with_cross = sorted(c for c in cross if c is not None)
    sm = {"crossings": found, "sStar": found[0] if found else None,
          "bootstrapCI": [percentile(with_cross, 0.025), percentile(with_cross, 0.975)] if with_cross else None,
          "shareWithCrossing": (len(with_cross) / len(cross)) if cross else None, "grid": xs}
    p1_star = (s_star["P1"][0] if s_star and s_star["P1"] else None)
    p0_star = (s_star["P0"][0] if s_star and s_star["P0"] else None)
    verdict, dist = h3_provisional(sm["sStar"], p1_star)
    return {
        "plan": "sections 4.1, 4.2 (H1, H3 provisional), 6 (P4.7); amendment 18",
        "level": level, "offset": offset, "resamples": resamples, "seed": seed,
        "ranking": table.get("refit"), "points": out_points, "missing": missing, "scores": scores,
        "measuredSStar": sm,
        "predictedSStar": {"P1": p1_star, "P0": p0_star, "phase3": s_star["phase3"] if s_star else None,
                           "grid": s_star["grid"] if s_star else None},
        "h3Provisional": {"verdict": verdict, "distance": dist,
                          "note": "not scored: the minimum subset's grid is narrower than H3's [0.9, 1.5]; the full "
                                  "matrix decides (plan 4.1)"},
        "diagnostics": {"runs": diag,
                        "nonUniform": [f"s={d['s']} {d['layout']} rep {d['rep']}" for d in diag if not d["uniform"]],
                        "flaggedVsP1": [f"s={d['s']} {d['layout']} rep {d['rep']}: {d['flaggedVsP1']}" for d in diag
                                        if d["flaggedVsP1"]],
                        "flaggedVsP0": [f"s={d['s']} {d['layout']} rep {d['rep']}: {d['flaggedVsP0']}" for d in diag
                                        if d["flaggedVsP0"]],
                        "driverCpuMax": max((d["driverCpuMean"] for d in diag if d["driverCpuMean"] is not None),
                                            default=None),
                        "workerPeakMax": max((d["workerPeak"] for d in diag if d["workerPeak"] is not None),
                                             default=None)},
        "caveat": "small sample: a one-sided sign test needs, for p <= 0.05, at least 5 of 5, 6 of 6, 7 of 7, 7 of 8, "
                  "8 of 9, 9 of 10 or 10 of 12 agreements; with 4 or fewer decided points no result is significant "
                  "(plan 4.1)",
    }


def _f(v, fmt=".1f"):
    return "-" if v is None else format(v, fmt)


def text(rep):
    out = [f"Minimum subset, closed loop: banking C vs A, offset {rep['offset']}, level {rep['level']} "
           f"(bootstrap {rep['resamples']} resamples, seed {rep['seed']})", "",
           f"{'s':>5} {'mean C':>9} {'mean A':>9} {'A - C':>9} {'95% interval':>21} {'A / C':>6} {'95% interval':>15} "
           f"{'decided':>7} {'win':>3} {'P0':>3} {'P1':>3} {'P1 A/C':>6}"]
    for p in rep["points"]:
        lo, hi = p["differenceCI"]
        rlo, rhi = p["ratioCI"]
        out.append(f"{p['s']:>5} {p['meanC']:9.1f} {p['meanA']:9.1f} {p['difference']:9.1f} "
                   f"[{lo:9.1f}, {hi:9.1f}] {p['ratio']:6.3f} [{rlo:6.3f}, {rhi:6.3f}] "
                   f"{'yes' if p['decided'] else 'no':>7} {p['measuredWinner'] or '-':>3} {p['P0'] or '-':>3} "
                   f"{p['P1'] or '-':>3} {_f(p['P1ratio'], '.3f'):>6}")
    for m in rep["missing"]:
        out.append(f"{m['s']:>5} missing: {m['reason']}")
    out += ["", "Per layout (amendment 20, point 3: reported, not judged; CPU is a share of the node's cores):"]
    for p in rep["points"]:
        for l in ("C", "A"):
            r = p["layouts"][l]
            cpu = ", ".join(f"{k} {_f(v, '.2f')}" for k, v in r["bottleneckCpu"].items())
            flags = ([f"plateau at the top step ({r['topStep']}): still rising"] if r["plateauAtTop"] else []) + \
                [f"bottleneck not saturated: {x}" for x in r["bottleneckNotSaturated"]]
            hot = ", ".join(f"{h['tenant']} ({h['statements']})" for h in r["hotKeys"][:3]) or "none recorded"
            out.append(f"{p['s']:>5} {l}: plateau {r['plateau']} clients (probes {r['probes']}); bottleneck CPU {cpu}; "
                       f"{'; '.join(flags) or 'no saturation flag'}; top hot keys (statements, rep 1): {hot}")
    out.append("")
    for pred, sc in rep["scores"].items():
        pct = "" if sc["percent"] is None else f", {sc['percent']:.0f}%"
        out.append(f"{pred}: right on {sc['right']} of {sc['decided']} decided points{pct}; sign test p = "
                   f"{sc['signTestP']:.3f}; minimum subset: {sc['minimumSubset']}; H1 rule: {sc['h1Rule']}; "
                   f"undecided: {', '.join(map(str, sc['undecided'])) or 'none'}")
    sm, ps = rep["measuredSStar"], rep["predictedSStar"]
    ci = "-" if not sm["bootstrapCI"] else f"[{sm['bootstrapCI'][0]:.3f}, {sm['bootstrapCI'][1]:.3f}]"
    out += ["", f"measured s*_m: {_f(sm['sStar'], '.3f')} (all crossings {sm['crossings'] or 'none'}), 95% interval "
                f"{ci} over the {_f(100 * sm['shareWithCrossing'] if sm['shareWithCrossing'] is not None else None, '.1f')}% "
                f"of resamples with a crossing; grid {sm['grid']}",
            f"predicted s*: P1 {_f(ps['P1'], '.3f')}, P0 {_f(ps['P0'], '.3f')} (ranking table, grid {ps['grid']}); "
            f"Phase 3 {ps['phase3']}",
            f"H3 at offset {rep['offset']}, provisional: {rep['h3Provisional']['verdict']}"
            + (f" (|s*_m - s*_P1| = {rep['h3Provisional']['distance']:.3f})" if rep['h3Provisional']['distance'] is not None else "")
            + f"; {rep['h3Provisional']['note']}", "", "Diagnostics (reported, not judged):"]
    d = rep["diagnostics"]
    out += [f"  non-uniform entry shares: {', '.join(d['nonUniform']) or 'none'}",
            f"  saturated nodes other than P1's predicted bottleneck (plan 2.6): {'; '.join(d['flaggedVsP1']) or 'none'}",
            f"  saturated nodes other than P0's predicted bottleneck: {'; '.join(d['flaggedVsP0']) or 'none'}",
            f"  driver CPU, largest mean over a run: {_f(d['driverCpuMax'], '.3f')} of its cores (limit 0.5)",
            f"  peak client backends on a worker: {_f(d['workerPeakMax'], '.0f')} (cap 240)",
            "", "Caveat: " + rep["caveat"] + ". The full matrix decides the claim; the minimum subset is a first look."]
    return "\n".join(out) + "\n"


def svg(rep, table):
    """The figure of section 6 (P4.7): measured A / C vs s with 95% intervals, P1's predicted ratio, P1's and P0's
    s*, and s*_m. Plain SVG."""
    W, H, L, R, T, B = 640, 400, 60, 20, 30, 50
    level, offset = rep["level"], rep["offset"]
    pred = sorted((r["s"], r["P1_ratio"]) for r in table["rows"]
                  if r["example"] == "banking" and r["level"] == level and r["offset"] == offset and r["P1_ratio"])
    xs = [s for s, _ in pred] + [p["s"] for p in rep["points"]]
    ys = [v for _, v in pred] + [1.0] + [y for p in rep["points"] for y in p["ratioCI"]]
    x0, x1 = min(xs) - 0.02, max(xs) + 0.02
    y0, y1 = min(ys) - 0.02, max(ys) + 0.02

    def X(v):
        return L + (v - x0) / (x1 - x0) * (W - L - R)

    def Y(v):
        return H - B - (v - y0) / (y1 - y0) * (H - T - B)

    e = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" font-family="sans-serif" font-size="11">',
         f'<rect width="{W}" height="{H}" fill="white"/>',
         f'<text x="{L}" y="18" font-size="13">Banking A / C throughput, offset {offset}, level {level} (closed loop)</text>',
         f'<line x1="{L}" y1="{H - B}" x2="{W - R}" y2="{H - B}" stroke="#333"/>',
         f'<line x1="{L}" y1="{T}" x2="{L}" y2="{H - B}" stroke="#333"/>',
         f'<line x1="{L}" y1="{Y(1):.1f}" x2="{W - R}" y2="{Y(1):.1f}" stroke="#999" stroke-dasharray="3,3"/>']
    for i in range(6):
        v = y0 + (y1 - y0) * i / 5
        e.append(f'<text x="{L - 6}" y="{Y(v) + 4:.1f}" text-anchor="end">{v:.3f}</text>')
    for s, _ in pred:
        e.append(f'<text x="{X(s):.1f}" y="{H - B + 16}" text-anchor="middle">{s:g}</text>')
    e.append(f'<text x="{(L + W - R) / 2}" y="{H - 10}" text-anchor="middle">s</text>')
    if pred:
        pts = " ".join(f"{X(s):.1f},{Y(v):.1f}" for s, v in pred)
        e.append(f'<polyline points="{pts}" fill="none" stroke="#1f77b4" stroke-width="2"/>')
    for p in rep["points"]:
        lo, hi = p["ratioCI"]
        e.append(f'<line x1="{X(p["s"]):.1f}" y1="{Y(lo):.1f}" x2="{X(p["s"]):.1f}" y2="{Y(hi):.1f}" stroke="#000"/>')
        e.append(f'<circle cx="{X(p["s"]):.1f}" cy="{Y(p["ratio"]):.1f}" r="3.5" '
                 f'fill="{"#000" if p["decided"] else "white"}" stroke="#000"/>')
    marks = [("P1 s*", rep["predictedSStar"]["P1"], "#1f77b4"), ("P0 s*", rep["predictedSStar"]["P0"], "#d62728"),
             ("measured s*", rep["measuredSStar"]["sStar"], "#000")]
    for k, (name, v, colour) in enumerate(marks):
        if v is not None and x0 <= v <= x1:
            e.append(f'<line x1="{X(v):.1f}" y1="{T}" x2="{X(v):.1f}" y2="{H - B}" stroke="{colour}" stroke-dasharray="5,3"/>')
            e.append(f'<text x="{X(v) + 3:.1f}" y="{T + 12 + 12 * k}" fill="{colour}">{name} {v:.3f}</text>')
    e.append(f'<text x="{W - R}" y="{T + 12}" text-anchor="end" fill="#1f77b4">line: P1 predicted A / C</text>')
    e.append(f'<text x="{W - R}" y="{T + 24}" text-anchor="end">points: measured, 95% interval (filled: decided)</text>')
    e.append("</svg>")
    return "\n".join(e) + "\n"


def main(argv):
    args = list(argv)
    ranking = RANKING
    if "--ranking" in args:
        i = args.index("--ranking")
        ranking = pathlib.Path(args[i + 1])
        del args[i:i + 2]
    if len(args) != 2:
        print(__doc__.split("\n\n")[1], file=sys.stderr)
        return 2
    session, out = pathlib.Path(args[0]), pathlib.Path(args[1])
    plan = json.loads((session / "plan.json").read_text())
    table = json.loads(ranking.read_text())
    try:
        rep = analyse(plan, table)
    except ValueError as e:
        print(f"analyze: {e}", file=sys.stderr)
        return 1
    rep["session"] = str(session)
    rep["rankingPath"] = str(ranking)
    out.mkdir(parents=True, exist_ok=True)
    (out / "analysis.json").write_text(json.dumps(rep, indent=2) + "\n")
    t = text(rep)
    (out / "analysis.txt").write_text(t)
    (out / "figure.svg").write_text(svg(rep, table))
    print(t, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
