#!/usr/bin/env python3
"""The Phase 4 cluster on the VM (docs/phase4-validation-plan.md, 5.1 and 5.2; step P4.5): one command to a
verified cluster, one to tear it down.

  bench/phase4/cluster.py up --rtt 0.5     pin, limit, start, register, netem, verify (a fresh, empty cluster)
  bench/phase4/cluster.py rtt 2            change the inter-node RTT of the running cluster (data kept), verify
  bench/phase4/cluster.py verify           verify again (before every session)
  bench/phase4/cluster.py down             stop the cluster and discard its data
  bench/phase4/cluster.py plan             print the CPU and memory allocation, change nothing
  bench/phase4/cluster.py probe            the measured RTT at a range of netem delays (a diagnostic; leaves no netem)

Pinning (5.1): the host's CPUs are grouped into physical cores (sysfs topology: the hyperthreads of a core
always go together). The host keeps the first core (interrupts, docker, the collectors), each Citus node gets
--cores-per-node whole cores (default 2, or 1 when the VM has fewer than 11 physical cores), and the driver gets
every core left, at least two. No container shares a core with another, nor with the driver. Each node's memory
is limited, with no swap (memswap_limit = mem_limit), and the host must have no swap at all.

Latency (5.2): netem on each Citus container's egress towards the other three Citus containers only (a prio
qdisc whose fourth band is netem, u32 filters on the peers' addresses), applied from a helper container in the
container's network namespace, so the Citus image needs no tools and no NET_ADMIN, and the driver's path
(published ports, through the bridge's gateway) stays undelayed. The delay each way is (RTT - baseline) / 2,
the baseline being the bridge's own median round trip measured without netem, so that the measured RTT is the
target (at 0.1 ms the bridge's own ~0.05 ms would otherwise be half of it).

Verification, every `up`, `rtt` and `verify`; any failure exits 1: each container's effective cpuset and
memory limits are the allocated ones; no swap; the nodes are not emulated; netem is in place with the planned
delay; `ping -c 100` between every pair of Citus containers has a median within 10% of the target RTT (when
the target is not 0); a coordinator -> worker `SELECT 1` through run_command_on_workers takes at least 90% of
the RTT (recorded); every worker has its metadata synced. The result is an environment record,
bench-runs/env/<time>-rtt<RTT>.json, also copied to bench-runs/env/current.json: CLUSTER=phase4
bench/calibration/run.sh verifies again, pins the driver to its cores from it and keeps it with the session. --local relaxes the checks that
a laptop cannot meet (emulated nodes, swap) to warnings, for trying the script; nothing from such a cluster is
ever a result (amendment 1, 5).
"""

import argparse
import datetime
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BENCH = ROOT / "bench"
STATE_DIR = ROOT / "bench-runs" / "env"
STATE = STATE_DIR / "cluster.json"
OVERRIDE = STATE_DIR / "compose.phase4.yml"

NODES = ["coordinator", "worker1", "worker2", "worker3"]
# citusdata/citus:14.2.0-pg17 by digest (5.3); the tag is kept for the reader, the digest decides
CITUS_IMAGE = "citusdata/citus:14.2.0-pg17@sha256:a8e720198e83d9f8bd3884a0aeb32aa1e2b426393fba96882587c9fe607d1417"
HELPER_IMAGE = "shardml-nettools:1"
HELPER_DOCKERFILE = """FROM debian:bookworm-slim@sha256:e67eeead736ff7bbe258ef088bff683635c561b1fcfefad0806c1df4ab49ce0e
RUN apt-get update && apt-get install -y --no-install-recommends iproute2 iputils-ping \\
 && rm -rf /var/lib/apt/lists/*
"""

PING_COUNT = 100
PING_TOLERANCE = 0.10
TUNE_TOLERANCE = 0.05  # the delay is tuned to half the verification's tolerance
TUNE_ROUNDS = 4
MAX_CONNECTIONS = 300  # bench/docker-compose.yml; plan amendment 10
LOCAL_EXECUTION = "on"  # Citus's default, not set by bench/docker-compose.yml; plan amendment 11
SELECT1_SAMPLES = 21  # the first (connection setup) is dropped
HOST_RESERVED_GB = 16  # at most; a quarter of the RAM on smaller machines (8 GB of 32)
MAX_MEM_PER_NODE_GB = 24


class Failure(Exception):
    pass


# --- pure parts (test_cluster.py) ---

def parse_cpulist(s):
    """'0-3,8,10-11' -> [0, 1, 2, 3, 8, 10, 11]"""
    out = []
    for part in s.strip().split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-")
            out.extend(range(int(a), int(b) + 1))
        else:
            out.append(int(part))
    return sorted(set(out))


def format_cpulist(cpus):
    """[0, 1, 2, 3, 8, 10, 11] -> '0-3,8,10-11'"""
    cpus = sorted(set(cpus))
    parts, i = [], 0
    while i < len(cpus):
        j = i
        while j + 1 < len(cpus) and cpus[j + 1] == cpus[j] + 1:
            j += 1
        parts.append(str(cpus[i]) if i == j else f"{cpus[i]}-{cpus[j]}")
        i = j + 1
    return ",".join(parts)


def parse_topology(text, online=None):
    """Lines 'cpu,core,package,numa' -> physical cores, each a sorted list of its CPUs (hyperthread siblings),
    ordered by their lowest CPU; only online CPUs when `online` is given."""
    cores = {}
    for line in text.strip().splitlines():
        cpu, core, package, numa = (int(x) for x in line.strip().split(","))
        if online is not None and cpu not in online:
            continue
        cores.setdefault((numa, package, core), []).append(cpu)
    return sorted((sorted(c) for c in cores.values()), key=lambda c: c[0]), \
        {cpu: numa for (numa, _, _), cpus in cores.items() for cpu in cpus}


def allocate(cores, numa_of, cores_per_node=None, host_cores=1, driver_min=2, nodes=NODES):
    """Whole physical cores: the host first, then each node, then the driver (all the rest). A node never spans
    two NUMA nodes."""
    n = len(cores)
    if cores_per_node is None:
        cores_per_node = min(2, (n - host_cores - driver_min) // len(nodes))
    if cores_per_node < 1 or n < host_cores + cores_per_node * len(nodes) + driver_min:
        raise Failure(f"{n} physical cores cannot hold the host ({host_cores}), {len(nodes)} nodes x "
                      f"{max(cores_per_node, 1)} and the driver (at least {driver_min})")
    out, i = {}, 0
    out["host"] = sorted(c for core in cores[i:i + host_cores] for c in core)
    i += host_cores
    for node in nodes:
        mine = cores[i:i + cores_per_node]
        if len({numa_of[core[0]] for core in mine}) > 1:
            raise Failure(f"{node} would span NUMA nodes: {mine}")
        out[node] = sorted(c for core in mine for c in core)
        i += cores_per_node
    out["driver"] = sorted(c for core in cores[i:] for c in core)
    return out, cores_per_node


def split_threads(cores):
    """Every hardware thread as a core of its own: only for a dry run on a machine with too few physical cores
    (a codespace). Two nodes may then share a physical core, so CPU from such a run is never a result."""
    return sorted(([cpu] for core in cores for cpu in core), key=lambda c: c[0])


def mem_per_node_gb(total_gb, nodes=len(NODES)):
    reserved = min(HOST_RESERVED_GB, total_gb / 4)  # the host and the driver's JVM
    gb = min(MAX_MEM_PER_NODE_GB, int((total_gb - reserved) // nodes))
    if gb < 2:
        raise Failure(f"{total_gb:.1f} GB of memory leaves {gb} GB per node; give --mem-per-node")
    return gb


def ping_times(output):
    """Per-reply round trips in ms from ping's output."""
    return [float(m) for m in re.findall(r"time=([0-9.]+) ms", output)]


def delay_each_way_us(rtt_ms, baseline_ms):
    """netem delay per direction so that baseline + 2 x delay is the target RTT."""
    if rtt_ms <= 0:
        return 0
    return max(0, round((rtt_ms - baseline_ms) * 1000 / 2))


def within(measured, target, tolerance=PING_TOLERANCE):
    return abs(measured - target) <= tolerance * target


def adjust_delay_us(delay_us, target_ms, measured_ms):
    """One correction step: netem's timer adds its own overhead, so the delay moves by half the round-trip error
    (half of it per direction)."""
    return max(0, round(delay_us + (target_ms - measured_ms) * 1000 / 2))


def netem_delay_us(qdisc_lines):
    """The netem delay in us from `tc qdisc show` (the kernel may print 213us for 214, or 1.2ms), or None."""
    for line in qdisc_lines:
        m = re.search(r"netem .*\bdelay ([0-9.]+)(us|ms|s)\b", line)
        if m:
            return float(m.group(1)) * {"us": 1, "ms": 1000, "s": 1_000_000}[m.group(2)]
    return None


def override_yaml(alloc, mem_gb):
    lines = ["# Generated by bench/phase4/cluster.py: pins, memory limits and the image by digest.", "services:"]
    for node in NODES:
        lines += [f"  {node}:",
                  f"    image: {CITUS_IMAGE}",
                  f"    cpuset: \"{format_cpulist(alloc[node])}\"",
                  f"    mem_limit: {mem_gb}g",
                  f"    memswap_limit: {mem_gb}g"]
    return "\n".join(lines) + "\n"


def netem_script(dev, delay_us, peers):
    cmds = [f"tc qdisc del dev {dev} root 2>/dev/null || true"]
    if delay_us > 0:
        cmds += [f"tc qdisc add dev {dev} root handle 1: prio bands 4 priomap 1 2 2 2 1 2 0 0 1 1 1 1 1 1 1 1",
                 f"tc qdisc add dev {dev} parent 1:4 handle 40: netem delay {delay_us}us limit 100000"]
        cmds += [f"tc filter add dev {dev} parent 1:0 protocol ip prio 1 u32 match ip dst {ip}/32 flowid 1:4"
                 for ip in peers]
    return " && ".join(cmds)


# --- docker ---

def sh(cmd, env=None, check=True):
    p = subprocess.run(cmd, capture_output=True, text=True, env=env)
    if check and p.returncode != 0:
        raise Failure(f"{' '.join(cmd)}: {p.stderr.strip() or p.stdout.strip()}")
    return p.stdout


def helper(args, network=None, caps=()):
    cmd = ["docker", "run", "--rm"]
    if network:
        cmd += ["--network", f"container:{network}"]
    for c in caps:
        cmd += ["--cap-add", c]
    return sh(cmd + [HELPER_IMAGE, "sh", "-c", args])


def ensure_helper():
    if subprocess.run(["docker", "image", "inspect", HELPER_IMAGE], capture_output=True).returncode != 0:
        p = subprocess.run(["docker", "build", "-q", "-t", HELPER_IMAGE, "-"], input=HELPER_DOCKERFILE, text=True,
                           capture_output=True)
        if p.returncode != 0:
            raise Failure("cannot build the helper image: " + p.stderr.strip())


def compose_env(shared_buffers=None):
    env = dict(os.environ)
    env["COMPOSE_FILE"] = f"{BENCH / 'docker-compose.yml'}:{OVERRIDE}"
    if shared_buffers:
        env["SHARED_BUFFERS"] = shared_buffers
    return env


def containers():
    out = {}
    for node in NODES:
        cid = sh(["docker", "compose", "ps", "-q", node], env=compose_env()).strip()
        if not cid:
            raise Failure(f"{node} is not running; run `up` first")
        out[node] = cid
    return out


def ip_of(cid):
    return sh(["docker", "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", cid]).strip()


def psql(cid, sql):
    p = subprocess.run(["docker", "exec", cid, "psql", "-U", "postgres", "-v", "ON_ERROR_STOP=1", "-qAtX", "-c", sql],
                       capture_output=True, text=True)
    if p.returncode != 0:
        raise Failure(f"psql: {p.stderr.strip()}")
    return p.stdout.strip(), p.stderr.strip()


def topology():
    text = helper("for d in /sys/devices/system/cpu/cpu[0-9]*; do n=${d##*cpu}; "
                  "m=$(ls -d $d/node[0-9]* 2>/dev/null | head -1); m=${m##*node}; "
                  "echo \"$n,$(cat $d/topology/core_id),$(cat $d/topology/physical_package_id),${m:-0}\"; done")
    online = parse_cpulist(helper("cat /sys/devices/system/cpu/online"))
    return parse_topology(text, set(online))


def mem_total_gb():
    m = re.search(r"MemTotal:\s+(\d+) kB", helper("cat /proc/meminfo"))
    return int(m.group(1)) / 1024 / 1024


def ping_pairs(ids, ips):
    out = {}
    for i, a in enumerate(NODES):
        for b in NODES[i + 1:]:
            times = ping_times(helper(f"ping -n -i 0.01 -c {PING_COUNT} {ips[b]}", network=ids[a], caps=("NET_RAW",)))
            if not times:
                raise Failure(f"no ping replies from {a} to {b}")
            q = statistics.quantiles(times, n=10) if len(times) > 1 else [times[0]] * 9
            out[f"{a}-{b}"] = {"medianMs": round(statistics.median(times), 4), "p10Ms": round(q[0], 4),
                               "p90Ms": round(q[-1], 4), "replies": len(times)}
    return out


def apply_netem(ids, ips, delay_us):
    for node in NODES:
        peers = [ips[p] for p in NODES if p != node]
        dev = re.search(r"\bdev (\S+)", helper(f"ip -o route get {peers[0]}", network=ids[node])).group(1)
        helper(netem_script(dev, delay_us, peers), network=ids[node], caps=("NET_ADMIN",))


# --- the environment record ---

def git_commit():
    head = sh(["git", "-C", str(ROOT), "rev-parse", "HEAD"], check=False).strip()
    dirty = bool(sh(["git", "-C", str(ROOT), "status", "--porcelain", "--untracked-files=no"], check=False).strip())
    return {"commit": head, "dirty": dirty}


def cloud_instance():
    """The machine type and zone from the cloud's metadata server: GCE, else Azure; neither on a laptop."""
    errors = []
    try:
        base = "http://metadata.google.internal/computeMetadata/v1/instance/"
        out = {"cloud": "gce"}
        for key in ("machine-type", "zone", "cpu-platform"):
            req = urllib.request.Request(base + key, headers={"Metadata-Flavor": "Google"})
            with urllib.request.urlopen(req, timeout=2) as r:
                out[key] = r.read().decode().rsplit("/", 1)[-1]
        return out
    except Exception as e:
        errors.append(f"gce: {e}")
    try:
        req = urllib.request.Request("http://169.254.169.254/metadata/instance/compute?api-version=2021-02-01",
                                     headers={"Metadata": "true"})
        with urllib.request.urlopen(req, timeout=2) as r:
            c = json.load(r)
        return {"cloud": "azure", **{k: c.get(k) for k in ("vmSize", "location", "zone", "offer", "sku", "version")}}
    except Exception as e:
        errors.append(f"azure: {e}")
    return {"unavailable": errors}


def host_facts():
    facts = {"kernel": helper("uname -r").strip(), "arch": helper("uname -m").strip(),
             "dockerVersion": sh(["docker", "version", "--format", "{{.Server.Version}}"]).strip(),
             "memTotalGb": round(mem_total_gb(), 1), "swaps": helper("cat /proc/swaps").strip().splitlines()[1:]}
    if shutil.which("lscpu"):
        facts["lscpu"] = sh(["lscpu"]).strip().splitlines()
        facts["lscpuE"] = sh(["lscpu", "-e"]).strip().splitlines()
    facts["cloud"] = cloud_instance()
    return facts


def verify(state, local, retune=None):
    checks = []

    def check(name, ok, detail, relaxable=False):
        if not ok and relaxable and local:
            checks.append({"name": name, "ok": True, "warning": True, "detail": detail})
        else:
            checks.append({"name": name, "ok": bool(ok), "detail": detail})

    ids = containers()
    ips = {n: ip_of(ids[n]) for n in NODES}
    host = host_facts()
    nodes = {}
    for node in NODES:
        f = {"container": ids[node][:12], "ip": ips[node]}
        f["image"] = sh(["docker", "inspect", "-f", "{{.Config.Image}} {{.Image}}", ids[node]]).strip()
        f["cpusetAllocated"] = format_cpulist(state["alloc"][node])
        f["cpusetEffective"] = sh(["docker", "exec", ids[node], "cat", "/sys/fs/cgroup/cpuset.cpus.effective"]).strip()
        f["memoryMax"] = sh(["docker", "exec", ids[node], "cat", "/sys/fs/cgroup/memory.max"]).strip()
        swap = subprocess.run(["docker", "exec", ids[node], "cat", "/sys/fs/cgroup/memory.swap.max"],
                              capture_output=True, text=True)
        f["memorySwapMax"] = swap.stdout.strip() if swap.returncode == 0 else "absent"
        f["qdisc"] = helper("tc qdisc show; tc filter show dev eth0 2>/dev/null", network=ids[node]).strip().splitlines()
        f["version"] = psql(ids[node], "SELECT version()")[0]
        f["sharedBuffers"] = psql(ids[node], "SHOW shared_buffers")[0]
        f["maxConnections"] = psql(ids[node], "SHOW max_connections")[0]
        f["localExecution"] = psql(ids[node], "SHOW citus.enable_local_execution")[0]
        nodes[node] = f
        check(f"{node} max_connections", f["maxConnections"] == str(MAX_CONNECTIONS),
              f"{f['maxConnections']}, planned {MAX_CONNECTIONS} (amendment 10)")
        check(f"{node} local execution", f["localExecution"] == LOCAL_EXECUTION,
              f"citus.enable_local_execution = {f['localExecution']}, planned {LOCAL_EXECUTION} (amendment 11)")
        check(f"{node} cpuset", parse_cpulist(f["cpusetEffective"]) == state["alloc"][node],
              f"effective {f['cpusetEffective']}, allocated {f['cpusetAllocated']}")
        check(f"{node} memory", f["memoryMax"] == str(state["memGb"] * 1024 ** 3),
              f"memory.max {f['memoryMax']}, planned {state['memGb']} GB")
        check(f"{node} no swap", f["memorySwapMax"] in ("0", "absent"), f"memory.swap.max {f['memorySwapMax']}")
        on = f["version"].find(" on ")
        arch = f["version"][on + 4:].split("-")[0] if on >= 0 else "unknown"
        check(f"{node} not emulated", arch == host["arch"], f"node {arch}, host {host['arch']}", relaxable=True)
        shown = netem_delay_us(f["qdisc"])
        delay_ok = shown is None if state["delayUs"] == 0 else shown is not None and abs(shown - state["delayUs"]) <= 2
        check(f"{node} netem", delay_ok, f"planned {state['delayUs']} us each way, tc shows "
              + ("no netem" if shown is None else f"{shown:g} us"))
    check("host swap off", not host["swaps"], f"/proc/swaps: {host['swaps'] or 'empty'}", relaxable=True)
    overlap = set()
    for a in list(NODES) + ["driver", "host"]:
        for b in list(NODES) + ["driver", "host"]:
            if a < b:
                overlap |= set(state["alloc"][a]) & set(state["alloc"][b])
    check("disjoint cpusets", not overlap, f"shared CPUs: {sorted(overlap) or 'none'}")
    if state.get("splitThreads") and state["threadsPerCore"] > 1:
        checks.append({"name": "whole physical cores", "ok": True, "warning": True,
                       "detail": "--split-threads: a dry run; nodes may share a physical core, CPU is not a result"})

    pings = ping_pairs(ids, ips)
    rtt = state["rtt"]
    for pair, p in pings.items():
        if rtt > 0:
            check(f"ping {pair}", within(p["medianMs"], rtt), f"median {p['medianMs']} ms, target {rtt} ms +-10%")

    out, notices = psql(ids["coordinator"], f"""DO $$
DECLARE t0 timestamptz; d float8[] := '{{}}';
BEGIN
  FOR i IN 1..{SELECT1_SAMPLES} LOOP
    t0 := clock_timestamp();
    PERFORM run_command_on_workers('SELECT 1');
    d := d || extract(epoch FROM clock_timestamp() - t0)::float8 * 1000;
  END LOOP;
  RAISE NOTICE 'select1 %', array_to_string(d, ',');
END $$;""")
    samples = [float(x) for x in re.search(r"select1 ([0-9.,e-]+)", notices).group(1).split(",")][1:]
    select1 = {"medianMs": round(statistics.median(samples), 4), "samplesMs": [round(s, 4) for s in samples]}
    if rtt > 0:
        check("SELECT 1 coordinator -> workers", select1["medianMs"] >= 0.9 * rtt,
              f"median {select1['medianMs']} ms, at least {0.9 * rtt:.3f} ms expected")

    sync, _ = psql(ids["coordinator"], "SELECT count(*) || ',' || count(*) FILTER (WHERE hasmetadata AND metadatasynced)"
                   " || ',' || current_setting('citus.enable_metadata_sync') FROM pg_dist_node"
                   " WHERE noderole = 'primary' AND groupid <> 0 AND isactive")
    workers, synced, setting = sync.split(",")
    check("metadata synced", workers == "3" and synced == "3" and setting == "on",
          f"{synced} of {workers} active workers synced, citus.enable_metadata_sync = {setting}")

    env = {
        "createdAt": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "local": local,
        "shardml": git_commit(),
        "rttMs": rtt,
        "netem": {"baselineMedianMs": state["baselineMs"], "delayUsEachWay": state["delayUs"],
                  "tuning": state.get("tuning", []),
                  "rule": "on each Citus container's egress towards the other Citus containers only (the driver's "
                          "path is not delayed); delay each way first (RTT - baseline) / 2, then corrected by half "
                          "the measured error until the median ping of all pairs is within 5% of the RTT"},
        "ping": pings,
        "select1CoordinatorToWorkers": select1,
        "cpus": {"coresPerNode": state["coresPerNode"], "physicalCores": state["physicalCores"],
                 "threadsPerCore": state["threadsPerCore"], "splitThreads": state.get("splitThreads", False),
                 "allocation": {k: format_cpulist(v) for k, v in state["alloc"].items()}},
        "driverCpus": format_cpulist(state["alloc"]["driver"]) or "-",  # "-": the driver is not pinned
        "memGbPerNode": state["memGb"],
        "sharedBuffers": state["sharedBuffers"],
        "citusImage": CITUS_IMAGE,
        "nodes": nodes,
        "host": host,
        "checks": checks,
        "ok": all(c["ok"] for c in checks),
        # the one netem retune before this verification, when the first one failed only on its pings: the
        # ping medians before it and after it (operational, bench/README.md; null when there was none)
        "retune": None if retune is None else {**retune,
                                              "afterMedianMs": {k: p["medianMs"] for k, p in pings.items()},
                                              "tuning": state.get("tuning", [])},
    }
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = STATE_DIR / f"{stamp}-rtt{rtt:g}.json"
    path.write_text(json.dumps(env, indent=2) + "\n")
    shutil.copyfile(path, STATE_DIR / "current.json")
    for c in checks:
        mark = "warn" if c.get("warning") else ("ok  " if c["ok"] else "FAIL")
        print(f"  {mark} {c['name']}: {c['detail']}")
    print(f"environment: {path}")
    if not env["ok"]:
        print("verification FAILED", file=sys.stderr)
        return 1
    print(f"verified: RTT {rtt} ms; driver CPUs {env['driverCpus']}")
    print("  CLUSTER=phase4 ENTRY=workers CLIENTS=... bench/calibration/run.sh")
    return 0


def verify_or_retune(state):
    """verify; when only the ping checks fail (the RTT drifted after tuning, as right after a VM start),
    tune once more and verify again. Any other failure stands."""
    if verify(state, state["local"]) == 0:
        return 0
    failed = [c["name"] for c in json.loads((STATE_DIR / "current.json").read_text())["checks"] if not c["ok"]]
    if not failed or not all(n.startswith("ping ") for n in failed):
        return 1
    first = json.loads((STATE_DIR / "current.json").read_text())
    retune = {"at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
              "failedChecks": failed, "beforeMedianMs": {k: p["medianMs"] for k, p in first["ping"].items()},
              "beforeDelayUsEachWay": state["delayUs"]}
    print("netem: only the RTT is off; tuning once more", flush=True)
    set_rtt(state, state["rtt"])
    return verify(state, state["local"], retune)


def ping_record():
    """The ping medians between every pair now, recorded only (no criterion): the RTT after a run."""
    ids = containers()
    ips = {n: ip_of(ids[n]) for n in NODES}
    pings = ping_pairs(ids, ips)
    return {"at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
            "medianMs": {k: p["medianMs"] for k, p in pings.items()},
            "overallMedianMs": round(statistics.median(p["medianMs"] for p in pings.values()), 4)}


def set_rtt(state, rtt):
    ids = containers()
    ips = {n: ip_of(ids[n]) for n in NODES}
    apply_netem(ids, ips, 0)
    pings = ping_pairs(ids, ips)
    baseline = statistics.median(p["medianMs"] for p in pings.values())
    delay = delay_each_way_us(rtt, baseline)
    state.update(rtt=rtt, baselineMs=round(baseline, 4), delayUs=delay, tuning=[])
    if rtt > 0 and delay == 0:
        raise Failure(f"the bridge's own RTT ({baseline:.3f} ms) already exceeds the target {rtt} ms")
    print(f"netem: baseline {baseline:.4f} ms")
    for _ in range(TUNE_ROUNDS if rtt > 0 else 0):
        apply_netem(ids, ips, delay)
        measured = statistics.median(p["medianMs"] for p in ping_pairs(ids, ips).values())
        state["tuning"].append({"delayUs": delay, "medianMs": round(measured, 4)})
        print(f"netem: {delay} us each way -> median {measured:.4f} ms (target {rtt} ms)")
        state["delayUs"] = delay
        if within(measured, rtt, TUNE_TOLERANCE):
            break
        delay = adjust_delay_us(delay, rtt, measured)
        if delay == 0:  # even the smallest delay overshoots: netem's floor on this machine (amendment 7)
            apply_netem(ids, ips, 0)
            state.update(delayUs=0, rtt=0)
            STATE.write_text(json.dumps(state, indent=2) + "\n")
            raise Failure(f"{rtt} ms is below netem's floor here: {state['tuning'][-1]['delayUs']} us each way already "
                          f"measures {measured:.3f} ms. Use `rtt 0` (native, no netem) or a larger RTT; "
                          "`cluster.py probe` shows the floor. netem is now off.")
    else:
        if rtt > 0:
            apply_netem(ids, ips, delay)  # the last correction; verification decides
            state["delayUs"] = delay
    STATE.write_text(json.dumps(state, indent=2) + "\n")


PROBE_DELAYS_US = (0, 1, 5, 10, 20, 30, 50, 75, 100, 150, 250)


def probe():
    """The median ping over all pairs at each netem delay: where netem's floor lies on this machine."""
    ids = containers()
    ips = {n: ip_of(ids[n]) for n in NODES}
    rows = []
    try:
        for d in PROBE_DELAYS_US:
            apply_netem(ids, ips, d)
            median = statistics.median(p["medianMs"] for p in ping_pairs(ids, ips).values())
            rows.append({"delayUsEachWay": d, "medianMs": round(median, 4)})
            print(f"{d:5d} us each way -> median {median:.4f} ms", flush=True)
    finally:
        apply_netem(ids, ips, 0)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = STATE_DIR / f"{stamp}-probe.json"
    path.write_text(json.dumps({"host": host_facts(), "probe": rows}, indent=2) + "\n")
    print(f"probe: {path}; netem removed (cluster.py rtt R to set one)")


def load_state():
    if not STATE.exists():
        raise Failure("no cluster state; run `up` first")
    return json.loads(STATE.read_text())


def plan(args):
    ensure_helper()
    cores, numa_of = topology()
    threads = max(len(c) for c in cores)
    physical = len(cores)
    if args.split_threads:
        cores = split_threads(cores)
    alloc, cpn = allocate(cores, numa_of, args.cores_per_node, host_cores=args.host_cores, driver_min=args.driver_cores)
    mem = args.mem_per_node or mem_per_node_gb(mem_total_gb())
    shared = args.shared_buffers or f"{mem * 1024 // 4}MB"
    return {"alloc": alloc, "coresPerNode": cpn, "physicalCores": physical, "threadsPerCore": threads,
            "splitThreads": args.split_threads, "memGb": mem, "sharedBuffers": shared, "local": args.local}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("up", "plan"):
        p = sub.add_parser(name)
        if name == "up":
            p.add_argument("--rtt", type=float, required=True, help="inter-node round trip in ms (0: no netem)")
        p.add_argument("--cores-per-node", type=int)
        p.add_argument("--mem-per-node", type=int, help="GB")
        p.add_argument("--shared-buffers", help="e.g. 6GB (default: a quarter of the node's memory)")
        p.add_argument("--local", action="store_true", help="a laptop: emulation and swap are warnings")
        p.add_argument("--split-threads", action="store_true",
                       help="a dry run only: each hardware thread counts as a core (nodes may share a physical core)")
        p.add_argument("--host-cores", type=int, default=1, help="cores kept for the host (0: a dry run)")
        p.add_argument("--driver-cores", type=int, default=2,
                       help="the driver's minimum (it gets every core left; 0: a dry run, the driver unpinned)")
    p = sub.add_parser("rtt")
    p.add_argument("rtt", type=float)
    p = sub.add_parser("verify")
    p.add_argument("--retune", action="store_true",
                   help="when only the ping checks fail, retune netem once and verify again (before each run)")
    sub.add_parser("ping", help="print the ping medians between the nodes as JSON (recorded only)")
    sub.add_parser("probe")
    sub.add_parser("down")
    args = ap.parse_args()
    os.chdir(BENCH)
    try:
        if args.cmd == "plan":
            s = plan(args)
            print(json.dumps({**{k: v for k, v in s.items() if k != "alloc"},
                              "allocation": {k: format_cpulist(v) for k, v in s["alloc"].items()}}, indent=2))
            return 0
        if args.cmd == "up":
            s = plan(args)
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            OVERRIDE.write_text(override_yaml(s["alloc"], s["memGb"]))
            if subprocess.run(["docker", "image", "inspect", CITUS_IMAGE], capture_output=True).returncode != 0:
                pull = subprocess.run(["docker", "pull", "-q", "--platform", "linux/amd64", CITUS_IMAGE])
                if pull.returncode != 0:
                    raise Failure("cannot pull the Citus image (Docker Hub unreachable?); try again")
            if subprocess.run([str(BENCH / "up.sh")], env=compose_env(s["sharedBuffers"])).returncode != 0:
                raise Failure("bench/up.sh failed")
            STATE.write_text(json.dumps(s, indent=2) + "\n")
            set_rtt(s, args.rtt)
            return verify_or_retune(s)
        if args.cmd == "rtt":
            ensure_helper()
            s = load_state()
            set_rtt(s, args.rtt)
            return verify_or_retune(s)
        if args.cmd == "probe":
            ensure_helper()
            probe()
            return 0
        if args.cmd == "verify":
            ensure_helper()
            s = load_state()
            return verify_or_retune(s) if args.retune else verify(s, s["local"])
        if args.cmd == "ping":
            ensure_helper()
            print(json.dumps(ping_record()))
            return 0
        if args.cmd == "down":
            env = compose_env() if OVERRIDE.exists() else dict(os.environ)
            rc = subprocess.run([str(BENCH / "down.sh")], env=env).returncode
            STATE.unlink(missing_ok=True)
            (STATE_DIR / "current.json").unlink(missing_ok=True)
            return rc
    except Failure as e:
        print(f"cluster: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
