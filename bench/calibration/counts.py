#!/usr/bin/env python3
"""Plan-phase4 1a / P4.0b: one calibration run's counts against the model.

Inputs: the run's manifest.json, where the driver records the cluster's counters before and after the
measured window (Counters.java: the one implementation of the snapshots), its result.json, `driver touches
--json` for the same workload and layout, the .shardml (node -> host:port), the entry mode (coordinator |
workers) and the number of clients.

N = transactions the driver executed in the measured run (committed + committed after a retry + failed: a
failed transaction has touched too). With no warm-up inside the run (run.sh warms up in a separate run) the
driver counts every transaction it executes. Checked against the model, per transaction:
  - per layout node, read and write touches: the per-node load diagnostic of the plan's amendment 2,
    from pg_stat_statements: the executions of every statement on the node that names a shard of the
    model's tables, times the number of distinct such shards it names, reads (SELECT) and writes (UPDATE,
    DELETE, INSERT, MERGE) apart. It counts executions, so the planner's own index probes do not count, and
    an UPDATE counts once (as a write). Model: the touch kinds summed per node, reads and writes apart;
  - statements (citus_stat_counters, summed over the nodes: only an entry node counts): single-shard vs the
    model's routed + reference statements, multi-shard vs its unrouted ones;
  - 2PC: distinct transactions in pg_dist_transaction (gid without its last field) vs the model's two_phase,
    and per node, the distinct transactions with that node's group among their participants vs the model's
    two_phase_participation.

Allowed deviation, per check: |measured - N m| <= C k + 4 sqrt(N v), where
  - m: the model's count per transaction;
  - C k: one transaction per client at the window's edges (C clients; k: the most one transaction can add to
    this count, a maximum over the workload's templates, from the touch profile's `templates`: its touches of
    that kind (on a node: its unrouted touches there plus all its routed and reference ones), its statements,
    or 1 for 2PC), for a transaction whose counters straddle a snapshot;
  - 4 sqrt(N v): four standard deviations of the sum of N independent transactions. v = k m - m^2 (plan
    amendment 19): the largest variance a per-transaction count in [0, k] with mean m can have, so it bounds a
    template mix too. It equals amendment 3's values where those are exact: p (1 - p) for 2PC (k = 1), r m - m^2
    for a single-statement touch (k = r), and 0 for a certain count (m = k).

Not checked, listed with both numbers: entering through the workers (mode b) with Citus local execution on
(its default), a statement whose shard is on the entry worker runs there without a connection, and that
execution appears neither in pg_stat_statements nor, as a 2PC participant, in pg_dist_transaction; so the
per-node touches and the per-node 2PC participation undercount it (about one routed statement in n). The
totals (statements, 2PC transactions) are exact, and are checked. With citus.enable_local_execution = off the
per-node counts match too (amendment 2), but that changes what is measured, so it is never set for a run.

Checked even so, mode (b) with local execution on: a workload made only of standalone reference reads. Citus
runs each one on the entry worker's own copy, and that local read does appear in pg_stat_statements (plan
amendment 11, point 1), so each worker's reads are checked against the reference reads the driver sent through
it (the manifest's entry shares, mapped to nodes by --target-nodes), within C k. The model's 1/n is compared
through the entry shares (amendment 3, point 2).

Known difference, not a failure: through the coordinator (mode a) Citus runs a standalone reference read on
the coordinator's own copy (the routing check), where the model spreads it 1/n over the workers; then
reference reads are compared as a total over every node, the coordinator included.

Listed, not checked: the plan's original counters (seq_scan + idx_scan, n_tup_upd per node; amendment 1
says why they do not measure touches), and CPU-seconds per transaction of every container (cgroup
usage_usec): under amd64 emulation CPU is not a result and is never reported (amendment 1, 5).

Prints one line per check and a JSON record (--json-out). Exit 1 if a check fails."""

import argparse
import json
import math
import re
import sys


def snapshot(snap):
    """One of the manifest's counter snapshots, as the flat maps the checks use."""
    out = {"stats": {}, "touches": {}, "counters": {"single": 0, "multi": 0}, "twopc": 0, "twopc_node": {}, "cpu": {}}
    for host, node in snap["nodes"].items():
        for side, n in node.get("touches", {}).items():
            out["touches"][(host, side)] = n
        st = node.get("statements")
        if st:
            out["counters"]["single"] += st["singleShard"]
            out["counters"]["multi"] += st["multiShard"]
        if "scans" in node:
            out["stats"][("all", host)] = (node["scans"], node["tuplesUpdated"])
        if "cpuUsageMicros" in node:
            out["cpu"][host] = node["cpuUsageMicros"]
    out["twopc"] = snap["twoPhase"]["transactions"]
    out["twopc_node"] = dict(snap["twoPhase"]["byParticipant"])
    return out


def manifest_errors(manifest):
    """Every error the manifest lists: the counter snapshots, the cluster facts, the CPU sampler. Any one fails
    the run: a count that could not be read is never treated as zero."""
    counters = manifest.get("counters", {})
    errors = []
    for where, part in (("before", counters.get("before", {})), ("after", counters.get("after", {})),
                        ("cluster", manifest.get("cluster", {})), ("clusterCpu", manifest.get("clusterCpu", {}))):
        errors += ["%s: %s" % (where, e) for e in part.get("errors", [])]
    return errors


def delta(after, before):
    return {k: v - before.get(k, 0) for k, v in after.items()}


def hosts(shardml):
    text = open(shardml).read()
    return {m.group(1): "%s:%s" % (m.group(2), m.group(3))
            for m in re.finditer(r'node\s+(\w+)\s*\{\s*host:\s*"([^"]+)"\s*port:\s*(\d+)\s*\}', text)}


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--manifest", required=True)
    p.add_argument("--result", required=True)
    p.add_argument("--touches", required=True)
    p.add_argument("--model", required=True)
    p.add_argument("--entry", required=True, choices=["coordinator", "workers"])
    p.add_argument("--clients", required=True, type=int)
    p.add_argument("--local-execution", default="on", choices=["on", "off"],
                   help="citus.enable_local_execution on the workers (mode b: per-node counts are checked only when off)")
    p.add_argument("--target-nodes", default="",
                   help="target=host:port,... : the node behind each driver target (mode b), for the reference-read check")
    p.add_argument("--label", required=True)
    p.add_argument("--json-out")
    a = p.parse_args()

    manifest = json.load(open(a.manifest))
    counters = manifest.get("counters", {})
    if "before" not in counters or "after" not in counters:
        print("  FAIL  %s: the manifest has no counter snapshots" % a.label)
        return 1
    errors = manifest_errors(manifest)
    for host, node in counters.get("after", {}).get("nodes", {}).items():
        d0 = counters["before"]["nodes"].get(host, {}).get("pgStatStatementsDeallocations")
        d1 = node.get("pgStatStatementsDeallocations")
        if d0 is not None and d1 is not None and d1 != d0:
            errors.append("pg_stat_statements evicted entries on %s during the window (%d times): touch counts lost" % (host, d1 - d0))
    if errors:
        print("  FAIL  %s: the counters could not all be read: %s" % (a.label, "; ".join(errors)))
        return 1
    s0, s1 = snapshot(counters["before"]), snapshot(counters["after"])
    result = json.load(open(a.result))
    model = json.load(open(a.touches))
    node_host = hosts(a.model)
    layout_hosts = set(node_host.values())
    C = a.clients

    tp = result["throughput"]
    failed = tp["failed"]
    N = tp["committed"] + tp["committedAfterRetry"] + failed
    if N == 0:
        print("  FAIL  %s: no transaction executed" % a.label)
        return 1

    touched = delta(s1["touches"], s0["touches"])
    kinds = model["touches"]
    statements = model["statements"]
    # k (amendment 19): the most one transaction can add to a count, a maximum over the templates; a touch
    # profile without templates (written before them) is one template, which every calibration workload is
    templates = model.get("templates") or [{"touches": kinds, "statements": statements}]

    def most(count):
        return max(count(tp) for tp in templates)

    def side_kinds(side):
        return [k for k in kinds if k.endswith("_" + side)]

    def on_node(tp, side, n):
        # unrouted touches land on every node they name; a routed or reference statement's could all land on n
        return sum(tp["touches"][k][n] if k.startswith("unrouted") else sum(tp["touches"][k].values())
                   for k in side_kinds(side))

    checks = []

    def check(what, m, k, measured, note=""):
        expected = N * m
        v = k * m - m * m  # amendment 19: the bound on a count in [0, k] with mean m
        allowed = C * k + 4 * math.sqrt(N * max(v, 0.0))
        ok = abs(measured - expected) <= allowed
        checks.append({"check": what, "expected": round(expected, 3), "allowed": round(allowed, 3), "measured": measured,
                       "ok": ok, "note": note})

    def listed(what, measured, note="listed"):
        checks.append({"check": what, "expected": None, "allowed": None, "measured": measured, "ok": True, "note": note})

    # mode (b) with local execution: per-node counts listed with the model's value, not checked
    per_node_blind = a.entry == "workers" and a.local_execution == "on"
    blind_note = "not checked: local execution on the entry worker is invisible here (mode b)"

    def per_node(what, m, k, measured):
        if per_node_blind:
            checks.append({"check": what, "expected": round(N * m, 3), "allowed": None, "measured": measured, "ok": True,
                           "note": blind_note})
        else:
            check(what, m, k, measured)

    mode_a_ref = a.entry == "coordinator" and sum(kinds["reference_read"].values()) > 0
    # mode (b), local execution on, standalone reference reads only: reads per worker = reads entered through it
    only_ref_reads = statements["reference_read"] > 0 and all(
        statements[k] == 0 for k in statements if k != "reference_read") and all(
        v == 0 for k in kinds if k != "reference_read" for v in kinds[k].values())
    target_node = dict(pair.split("=", 1) for pair in a.target_nodes.split(",") if "=" in pair)
    sent = {}
    for t in manifest.get("entryShares", {}).get("targets", []):
        if t["target"] in target_node:
            sent[target_node[t["target"]]] = sent.get(target_node[t["target"]], 0) + t["statements"]
    ref_entry_check = per_node_blind and only_ref_reads and bool(sent)
    for side in ("read", "write"):
        group = side_kinds(side)
        per_txn = sum(sum(kinds[k].values()) for k in group)
        k_side = most(lambda tp: sum(sum(tp["touches"][k].values()) for k in group))
        for n, host in node_host.items():
            if side == "read" and mode_a_ref:
                continue
            m = sum(kinds[k][n] for k in group)
            if side == "read" and ref_entry_check:
                r_ref = sum(kinds["reference_read"].values()) / statements["reference_read"]
                measured = touched.get((host, side), 0)
                expected = sent.get(host, 0) * r_ref
                checks.append({"check": "%s touches on %s" % (side, n), "expected": round(expected, 3),
                               "allowed": round(C * r_ref, 3), "measured": measured,
                               "ok": abs(measured - expected) <= C * r_ref,
                               "note": "reference reads entered through %s (local execution on); model 1/n: %.1f" % (host, N * m)})
                continue
            per_node("%s touches on %s" % (side, n), m, most(lambda tp: on_node(tp, side, n)),
                     touched.get((host, side), 0))
        if side == "read" and mode_a_ref:
            total = sum(v for (h, sd), v in touched.items() if sd == "read")
            check("read touches, all nodes (coordinator included)", per_txn, k_side, total,
                  "mode (a): standalone reference reads run on the coordinator's copy")
        for (h, sd), v in sorted(touched.items()):
            if sd == side and h not in layout_hosts:
                listed("%s touches on %s (not a layout node)" % (side, h), v)

    single = sum(statements[k] for k in ("routed_read", "routed_write", "reference_read", "reference_write"))
    multi = statements["unrouted_read"] + statements["unrouted_write"]
    c = delta(s1["counters"], s0["counters"])
    if c:
        k_st = most(lambda tp: sum(tp["statements"].values()))  # a transaction's statements
        check("single-shard statements (entry nodes)", single, k_st, c["single"])
        check("multi-shard statements (entry nodes)", multi, k_st, c["multi"])
    p2 = model["two_phase"]
    check("2PC transactions", p2, 1, s1["twopc"] - s0["twopc"])
    tn = delta(s1["twopc_node"], s0["twopc_node"])
    for n, host in node_host.items():
        q = model["two_phase_participation"][n]
        per_node("2PC transactions with %s a participant" % n, q, 1, tn.get(host, 0))
    for h in sorted(set(tn) - layout_hosts):
        listed("2PC transactions with %s a participant (not a layout node)" % h, tn[h])

    # the plan's original counters, for the record (amendment 1: not touches)
    stats = {}
    for key, (sc, up) in s1["stats"].items():
        b = s0["stats"].get(key, (0, 0))
        st = stats.setdefault(key[1], [0, 0])
        st[0] += sc - b[0]
        st[1] += up - b[1]
    for h in sorted(stats):
        listed("seq_scan + idx_scan / n_tup_upd on %s" % h, stats[h][0], "listed; n_tup_upd %d" % stats[h][1])

    cpu = {k: (s1["cpu"][k] - s0["cpu"].get(k, 0)) / 1e6 / N for k in s1["cpu"]}
    shares = manifest.get("entryShares", {})
    if shares:
        listed("entry shares uniform (amendment 3, 2)", 1 if shares["uniform"] else 0,
               "listed; max deviation from 1/targets %.4f" % shares["maxShareDeviation"])

    ok = all(ch["ok"] for ch in checks)
    print("  %s  %s: %d transactions (%d failed), %d clients, entry %s%s" % ("ok  " if ok else "FAIL", a.label, N, failed, C, a.entry,
                                                                        ", emulated" if manifest.get("emulated") else ""))
    for ch in checks:
        if ch["expected"] is None:
            print("        %-52s %24s  measured %10d  (%s)" % (ch["check"], "", ch["measured"], ch["note"]))
        elif ch["allowed"] is None:
            print("        %-52s model %11.1f %9s measured %10d  (%s)" % (ch["check"], ch["expected"], "", ch["measured"], ch["note"]))
        else:
            print("        %-52s model %11.1f +- %-7.1f measured %10d  %s%s" % (
                ch["check"], ch["expected"], ch["allowed"], ch["measured"], "ok" if ch["ok"] else "DIFFERS",
                "" if not ch["note"] else "  [" + ch["note"] + "]"))
    if a.json_out:
        with open(a.json_out, "w") as out:
            json.dump({"label": a.label, "entry": a.entry, "clients": C, "executed": N, "failed": failed,
                       "committed": tp["committed"], "measuredSeconds": result["measuredSeconds"], "checks": checks,
                       "emulated": manifest.get("emulated"), "cpuSecondsPerTransaction": cpu, "model": model, "ok": ok},
                      out, indent=1)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
