#!/usr/bin/env python3
"""Peak client backends per node during a measured run (called by run.sh; recorded only, no criterion).

    python3 backend_peak.py sample OUT_JSON INTERVAL_S coordinator=PID worker1=PID ...   until SIGTERM
    python3 backend_peak.py merge MANIFEST OUT_JSON

`sample` counts, every INTERVAL_S seconds, each node's client backends from the host's /proc: the children of
the node's postmaster (PID, its host PID from `docker inspect`) whose process title is a client connection
("postgres: USER DB HOST(PORT) ..." or "[local]"), the processes that take max_connections slots. It opens no
connection (so it still sees a node whose slots are all taken) and runs no `docker exec` (which would run on the
node's pinned cores). On SIGTERM it writes the peak per node, the time of the first peak and the sample count.
`merge` adds that record to the manifest as backendPeak (a missing or unreadable record becomes null).
"""
import json
import os
import re
import signal
import sys
import time

CLIENT_TITLE = re.compile(r"^postgres: \S+ \S+ (\[local\]|\S+\(\d+\))")


def is_client_backend(cmdline):
    """Whether a postgres child's process title is a client connection (it holds a max_connections slot).

    >>> is_client_backend("postgres: postgres calib 172.18.0.1(54321) idle")
    True
    >>> is_client_backend("postgres: postgres postgres [local] SELECT")
    True
    >>> is_client_backend("postgres: checkpointer ")
    False
    >>> is_client_backend("postgres: Citus Maintenance Daemon: 16384/10 ")
    False
    >>> is_client_backend("postgres: autovacuum launcher ")
    False
    """
    return bool(CLIENT_TITLE.match(cmdline))


def count_backends(postmasters, proc="/proc"):
    """{node: client backends} for {node: postmaster host PID}, from one pass over proc.

    >>> import tempfile, pathlib
    >>> d = pathlib.Path(tempfile.mkdtemp())
    >>> def mk(pid, ppid, title):
    ...     (d / str(pid)).mkdir()
    ...     _ = (d / str(pid) / "stat").write_text(f"{pid} (postgres) S {ppid} 1 1 0")
    ...     _ = (d / str(pid) / "cmdline").write_bytes(title.encode() + b"\\0")
    >>> mk(10, 1, "postgres -c max_connections=300"); mk(11, 10, "postgres: postgres calib 1.2.3.4(5) idle")
    >>> mk(12, 10, "postgres: checkpointer "); mk(13, 10, "postgres: postgres calib [local] idle")
    >>> mk(20, 1, "postgres"); mk(21, 20, "postgres: postgres calib 1.2.3.4(6) SELECT")
    >>> count_backends({"w1": 10, "w2": 20, "w3": 30}, d)
    {'w1': 2, 'w2': 1, 'w3': 0}
    """
    by_parent = {pid: node for node, pid in postmasters.items()}
    counts = dict.fromkeys(postmasters, 0)
    for entry in os.listdir(proc):
        if not entry.isdigit():
            continue
        try:
            with open(os.path.join(proc, entry, "stat")) as f:
                stat = f.read()
            ppid = int(stat[stat.rindex(")") + 2:].split()[1])
            if ppid not in by_parent:
                continue
            with open(os.path.join(proc, entry, "cmdline"), "rb") as f:
                title = f.read().replace(b"\0", b" ").decode(errors="replace")
        except (OSError, ValueError, IndexError):
            continue  # the process ended between the listing and the read
        if is_client_backend(title):
            counts[by_parent[ppid]] += 1
    return counts


class Peak:
    """The running peak per node.

    >>> p = Peak(["w1", "w2"]); p.add({"w1": 3, "w2": 5}, "t1"); p.add({"w1": 7, "w2": 5}, "t2")
    >>> r = p.record(0.5, {"w1": 10, "w2": 20}); r["peak"], r["peakAt"]["w2"], r["samples"]
    ({'w1': 7, 'w2': 5}, 't1', 2)
    """

    def __init__(self, nodes):
        self.peak = dict.fromkeys(nodes, 0)
        self.at = dict.fromkeys(nodes)
        self.samples = 0

    def add(self, counts, now):
        self.samples += 1
        for node, n in counts.items():
            if self.at[node] is None or n > self.peak[node]:
                self.peak[node], self.at[node] = n, now

    def record(self, interval, postmasters):
        return {"peak": self.peak, "peakAt": self.at, "samples": self.samples, "intervalSeconds": interval,
                "postmasterPids": postmasters,
                "rule": "client backends (connections holding a max_connections slot) per node, counted from "
                        "the host's /proc every intervalSeconds over the measured run; recorded only"}


def sample(out, interval, postmasters):
    peak = Peak(postmasters)
    stop = []
    signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
    while not stop:
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        peak.add(count_backends(postmasters), now)
        time.sleep(interval)
    with open(out, "w") as f:
        json.dump(peak.record(interval, postmasters), f)


def merge(manifest_path, peak_path):
    try:
        with open(peak_path) as f:
            peak = json.load(f)
    except (OSError, ValueError):
        peak = None
    with open(manifest_path) as f:
        manifest = json.load(f)
    manifest["backendPeak"] = peak
    with open(manifest_path, "w") as f:
        json.dump(manifest, f, indent=2)


def main(argv):
    if len(argv) >= 4 and argv[1] == "sample":
        pids = {k: int(v) for k, _, v in (a.partition("=") for a in argv[4:]) if v.isdigit()}
        sample(argv[2], float(argv[3]), pids)
    elif len(argv) == 4 and argv[1] == "merge":
        merge(argv[2], argv[3])
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv)
