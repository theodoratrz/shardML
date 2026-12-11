#!/usr/bin/env python3
"""Unit tests of cluster.py's pure parts (no Docker): CPU lists, topology, allocation, memory, ping parsing,
the netem delay and script, the compose override."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cluster  # noqa: E402


def topo(cores, threads=2, numa_split=None):
    """Linux numbering on Azure: CPU c and c + cores are the two threads of core c."""
    lines = []
    for t in range(threads):
        for c in range(cores):
            numa = 0 if numa_split is None or c < numa_split else 1
            lines.append(f"{c + t * cores},{c},0,{numa}")
    return "\n".join(lines)


class CpuLists(unittest.TestCase):
    def test_round_trip(self):
        self.assertEqual(cluster.parse_cpulist("0-3,8,10-11\n"), [0, 1, 2, 3, 8, 10, 11])
        self.assertEqual(cluster.format_cpulist([11, 0, 1, 2, 3, 8, 10]), "0-3,8,10-11")
        self.assertEqual(cluster.format_cpulist([0, 16]), "0,16")
        self.assertEqual(cluster.parse_cpulist(""), [])


class Allocation(unittest.TestCase):
    def test_d32_two_cores_per_node_siblings_together(self):
        cores, numa = cluster.parse_topology(topo(16))
        self.assertEqual(cores[0], [0, 16])
        alloc, cpn = cluster.allocate(cores, numa)
        self.assertEqual(cpn, 2)
        self.assertEqual(alloc["host"], [0, 16])
        self.assertEqual(alloc["coordinator"], [1, 2, 17, 18])
        self.assertEqual(alloc["worker3"], [7, 8, 23, 24])
        self.assertEqual(len(alloc["driver"]), 14)
        every = [c for v in alloc.values() for c in v]
        self.assertEqual(sorted(every), list(range(32)))  # each CPU once
        for node in cluster.NODES + ["driver", "host"]:  # never half a core
            for cpu in alloc[node]:
                self.assertIn((cpu + 16) % 32, alloc[node])

    def test_d16_one_core_per_node(self):
        cores, numa = cluster.parse_topology(topo(8))
        alloc, cpn = cluster.allocate(cores, numa)
        self.assertEqual(cpn, 1)
        self.assertEqual(alloc["coordinator"], [1, 9])
        self.assertEqual(alloc["driver"], [5, 6, 7, 13, 14, 15])

    def test_too_small(self):
        cores, numa = cluster.parse_topology(topo(6))
        with self.assertRaises(cluster.Failure):
            cluster.allocate(cores, numa)
        with self.assertRaises(cluster.Failure):
            cluster.allocate(*cluster.parse_topology(topo(8)), cores_per_node=2)

    def test_numa_span_refused(self):
        cores, numa = cluster.parse_topology(topo(16, numa_split=4))  # coordinator would take cores 1-2, worker1 3-4
        with self.assertRaises(cluster.Failure):
            cluster.allocate(cores, numa)

    def test_offline_cpus_skipped(self):
        cores, _ = cluster.parse_topology(topo(4), online={0, 1, 4, 5})
        self.assertEqual(cores, [[0, 4], [1, 5]])

    def test_split_threads_for_a_dry_run(self):
        cores, numa = cluster.parse_topology(topo(4))  # a 8-vCPU codespace: 4 cores x 2 threads
        with self.assertRaises(cluster.Failure):
            cluster.allocate(cores, numa)
        alloc, cpn = cluster.allocate(cluster.split_threads(cores), numa)
        self.assertEqual((cpn, alloc["host"], alloc["coordinator"], alloc["driver"]), (1, [0], [1], [5, 6, 7]))

    def test_four_threads_no_host_no_driver(self):
        cores, numa = cluster.parse_topology(topo(2))  # a 4-vCPU codespace: 2 cores x 2 threads
        alloc, cpn = cluster.allocate(cluster.split_threads(cores), numa, host_cores=0, driver_min=0)
        self.assertEqual((cpn, alloc["host"], alloc["worker3"], alloc["driver"]), (1, [], [3], []))

    def test_no_hyperthreads(self):
        cores, numa = cluster.parse_topology(topo(12, threads=1))
        alloc, cpn = cluster.allocate(cores, numa)
        self.assertEqual((cpn, alloc["coordinator"]), (2, [1, 2]))


class Memory(unittest.TestCase):
    def test_sizes(self):
        self.assertEqual(cluster.mem_per_node_gb(125.8), 24)
        self.assertEqual(cluster.mem_per_node_gb(62.8), 11)
        self.assertEqual(cluster.mem_per_node_gb(31.3), 5)  # t2d-standard-8 (32 GB)
        with self.assertRaises(cluster.Failure):
            cluster.mem_per_node_gb(7.7)


class Latency(unittest.TestCase):
    def test_ping_times(self):
        out = ("PING 172.18.0.3 (172.18.0.3) 56(84) bytes of data.\n"
               "64 bytes from 172.18.0.3: icmp_seq=1 ttl=64 time=0.512 ms\n"
               "64 bytes from 172.18.0.3: icmp_seq=2 ttl=64 time=0.498 ms\n\n"
               "rtt min/avg/max/mdev = 0.498/0.505/0.512/0.007 ms\n")
        self.assertEqual(cluster.ping_times(out), [0.512, 0.498])

    def test_delay(self):
        self.assertEqual(cluster.delay_each_way_us(0.5, 0.05), 225)
        self.assertEqual(cluster.delay_each_way_us(0.1, 0.04), 30)
        self.assertEqual(cluster.delay_each_way_us(2, 0.05), 975)
        self.assertEqual(cluster.delay_each_way_us(0, 0.05), 0)
        self.assertEqual(cluster.delay_each_way_us(0.03, 0.05), 0)

    def test_adjust(self):
        self.assertEqual(cluster.adjust_delay_us(214, 0.5, 0.69), 119)
        self.assertEqual(cluster.adjust_delay_us(10, 0.1, 0.4), 0)

    def test_netem_delay_shown(self):
        self.assertEqual(cluster.netem_delay_us(["qdisc prio 1: dev eth0 root",
                                                 "qdisc netem 40: dev eth0 parent 1:4 limit 100000 delay 213us"]), 213)
        self.assertEqual(cluster.netem_delay_us(["qdisc netem 40: dev eth0 parent 1:4 limit 100000 delay 1.2ms"]), 1200)
        self.assertIsNone(cluster.netem_delay_us(["qdisc noqueue 0: dev lo root refcnt 2"]))

    def test_within(self):
        self.assertTrue(cluster.within(0.105, 0.1))
        self.assertFalse(cluster.within(0.115, 0.1))

    def test_netem_script(self):
        s = cluster.netem_script("eth0", 225, ["172.18.0.3", "172.18.0.4"])
        self.assertIn("prio bands 4", s)
        self.assertIn("parent 1:4 handle 40: netem delay 225us", s)
        self.assertEqual(s.count("u32 match ip dst"), 2)
        self.assertIn("match ip dst 172.18.0.4/32 flowid 1:4", s)
        self.assertNotIn("netem", cluster.netem_script("eth0", 0, ["172.18.0.3"]))


class Override(unittest.TestCase):
    def test_yaml(self):
        alloc, _ = cluster.allocate(*cluster.parse_topology(topo(16)))
        y = cluster.override_yaml(alloc, 24)
        self.assertIn('cpuset: "1-2,17-18"', y)
        self.assertEqual(y.count("memswap_limit: 24g"), 4)
        self.assertEqual(y.count("@sha256:"), 4)


if __name__ == "__main__":
    unittest.main()
