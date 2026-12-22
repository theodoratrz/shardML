#!/usr/bin/env bash
# The calibration harness (Plan-phase4 1a, P4.0b): the five microbenchmarks, each a ShardML model and
# workload in this directory, deployed, loaded and run with the validation driver, with the counters the
# fitting needs snapshotted around every measured run.
#
#   benchmark                  model                     workloads
#   1 point read / write       point.shardml             point-read, point-write
#   2 scan vs shard count      scan-{4,8,16,32,64}       scan (k < 0 on every shard)
#   3 distributed write txn    twopc.shardml (pinned)    twopc-1x2, twopc-2 (2PC), twopc-1x3, twopc-3 (2PC)
#   4 reference read / write   reference.shardml         ref-read, ref-write, ref-join
#   5 entry-node CPU           from 1 to 4               (the entry node's container CPU and statement counts)
#
# Per (model, workload, repetition): a warm-up driver run (discarded), then the measured run with no warm-up,
# around which the driver itself snapshots the cluster's counters into manifest.json (P4.3, Counters.java:
# the one implementation; with no warm-up its before snapshot precedes every transaction); counts.py compares the counts per executed transaction with the model (`driver touches`):
# read and write touches per node (pg_stat_statements executions per shard relation, the plan's amendment 2),
# single- and multi-shard statements on the entry nodes (citus_stat_counters), 2PC transactions and, per node,
# those it took part in (pg_dist_transaction), within one transaction per client plus four standard deviations;
# and records every container's CPU (cgroup usage). Under amd64 emulation CPU is not a result and is never
# reported (amendment 1); the fit (P4.0c) runs on the VM with the same script and the plan's sizes.
#
# Needs pg_stat_statements preloaded (bench/docker-compose.yml). For the runs it sets, on every node,
# citus.enable_stat_counters = on and citus.recover_2pc_interval = -1 (2PC records stay countable), and with
# LOCAL_EXEC=off citus.enable_local_execution = off, with ALTER SYSTEM; all are reset on exit, an abort included.
# Plan amendment 11: local execution is on (Citus's default) in every run but the diagnostic ones (LOCAL_EXEC=off),
# and the driver sends unnamed statements (PREPARE_THRESHOLD=0, pgjdbc prepareThreshold): Citus 14.2 leaks backend
# memory under local execution with server-side prepared statements (amendment 10). The setting read back from
# worker1 must match LOCAL_EXEC or the session stops. Entering through the workers (ENTRY=workers): with it off,
# per-node touches and 2PC participation are checked; with it on they are listed and the totals checked, except
# a workload of standalone reference reads, whose reads per worker are checked against what entered through it.
#
#   bench/calibration/run.sh                        the plan's sizes: 1M keys, 120 s warm-up, 300 s measured
#   KEYS=30000 WARMUP=5 DURATION=20 CLIENTS=4 bench/calibration/run.sh     a local counts-only pass
#
# Environment: KEYS (kv rows; ref gets KEYS/10), WARMUP, DURATION, CLIENTS, MODE (closed|open), RATE (open),
# REPS, RTT (a label for the record on the local cluster), CLUSTER (local|phase4, below), ENTRY (coordinator|workers) and TARGETS (host:port,..;
# default the coordinator, or for ENTRY=workers the published workers 127.0.0.1:5434..5436: mode (b), where
# CLIENTS should be a multiple of 3 so each worker enters the same share), ONLY (a regex over "model/workload"), TRANSFER_MODE (default block_writes),
# JOBS (loader connections), OUT (default bench-runs/calibration).
#
# CLUSTER=phase4: the pinned cluster of bench/phase4/cluster.py (the VM, P4.5), already up. The session starts
# with `cluster.py verify --retune` (pins, netem, RTT, metadata sync; when only the pings fail, netem is retuned
# once and verified again; a cluster that still fails refuses the run with exit 3), takes RTT from the resulting
# environment record and keeps the record as environment.json, records the RTT before and after each run in its
# manifest (rttChecks; the after-run figure is recorded only) with each node's memory.swap.max after the run
# (swapAfterRun, recorded only) and, at the native level, the sanity flag of amendment 12 (rttChecks.nativeSanity,
# a flag only; rtt_record.py) and the peak client backends per node over the run (backendPeak, recorded only;
# backend_peak.py), runs the driver pinned to the driver's cores
# (taskset), and never calls bench/up.sh (which, without the phase 4 compose override, would recreate the nodes
# unpinned).
set -uo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
BENCH="$ROOT/bench"
CAL="$BENCH/calibration"
SCHEMA=calib
PORT=${CITUS_PORT:-5433}
KEYS=${KEYS:-1000000}
WARMUP=${WARMUP:-120}
DURATION=${DURATION:-300}
CLIENTS=${CLIENTS:-8}
MODE=${MODE:-closed}
RATE=${RATE:-}
REPS=${REPS:-1}
RTT=${RTT:-none}
ENTRY=${ENTRY:-coordinator}
if [[ $ENTRY == workers ]]; then
	TARGETS=${TARGETS:-127.0.0.1:${CITUS_WORKER1_PORT:-5434},127.0.0.1:${CITUS_WORKER2_PORT:-5435},127.0.0.1:${CITUS_WORKER3_PORT:-5436}}
else
	TARGETS=${TARGETS:-127.0.0.1:$PORT}
fi
ONLY=${ONLY:-}
LOCAL_EXEC=${LOCAL_EXEC:-on}
PREPARE_THRESHOLD=${PREPARE_THRESHOLD:-0}
# WARMUP_IN=run (default): the warm-up is a separate driver run; WARMUP_IN=driver: the measured run's own
# warm-up phase (its clients stop before the before snapshot; Plan-phase4 amendment 4)
WARMUP_IN=${WARMUP_IN:-run}
if [[ $WARMUP_IN != run && $WARMUP_IN != driver ]]; then
	echo "calibration: WARMUP_IN must be run or driver" >&2
	exit 2
fi
if [[ $LOCAL_EXEC != on && $LOCAL_EXEC != off ]]; then
	echo "calibration: LOCAL_EXEC must be on or off" >&2
	exit 2
fi
if ! [[ $PREPARE_THRESHOLD =~ ^[0-9]+$ ]]; then
	echo "calibration: PREPARE_THRESHOLD must be a whole number (0: unnamed statements, plan amendment 11)" >&2
	exit 2
fi
TRANSFER_MODE=${TRANSFER_MODE:-block_writes}
JOBS=${JOBS:-4}
OUT=${OUT:-$ROOT/bench-runs/calibration}
CLUSTER=${CLUSTER:-local}
JAVA=(java)
export COMPOSE_FILE="$BENCH/docker-compose.yml"
if [[ $CLUSTER == phase4 ]]; then
	ENV_JSON="$ROOT/bench-runs/env/current.json"
	# when only the ping checks fail, cluster.py retunes netem once and verifies again; a cluster that still
	# does not verify refuses the run with exit 3, and session.py then aborts the session (bench/README.md)
	if ! python3 -I "$BENCH/phase4/cluster.py" verify --retune; then
		echo "calibration: the phase 4 cluster does not verify (after at most one netem retune)" >&2
		exit 3
	fi
	read -r env_rtt DRIVER_CPUS SHARED_BUFFERS env_local < <(python3 -I -c 'import json, sys
d = json.load(open(sys.argv[1]))
print(format(d["rttMs"], "g"), d["driverCpus"], d["sharedBuffers"], str(d["local"]).lower())' "$ENV_JSON")
	if [[ $RTT != none && $RTT != "$env_rtt" ]]; then
		echo "calibration: RTT=$RTT but the cluster is at $env_rtt ms (bench/phase4/cluster.py rtt $RTT)" >&2
		exit 2
	fi
	RTT=$env_rtt
	export COMPOSE_FILE="$BENCH/docker-compose.yml:$ROOT/bench-runs/env/compose.phase4.yml" SHARED_BUFFERS
	if [[ $DRIVER_CPUS == - ]]; then
		echo "calibration: the driver has no cores of its own (a dry run); it runs unpinned" >&2
	elif command -v taskset >/dev/null; then
		JAVA=(taskset -c "$DRIVER_CPUS" java)
	elif [[ $env_local != true ]]; then
		echo "calibration: taskset is needed to pin the driver (util-linux)" >&2
		exit 2
	fi # a laptop (cluster.py --local): the driver is not pinned, and nothing measured there is a result
elif [[ $CLUSTER != local ]]; then
	echo "calibration: CLUSTER must be local or phase4" >&2
	exit 2
fi

# model|workloads
BENCHMARKS=(
	"point|point-read point-write"
	"scan-4|scan"
	"scan-8|scan"
	"scan-16|scan"
	"scan-32|scan"
	"scan-64|scan"
	"twopc|twopc-1x2 twopc-2 twopc-1x3 twopc-3"
	"reference|ref-read ref-write ref-join"
)

shopt -s nullglob
CLI= DRIVER=
for jar in "$ROOT"/shardml.cli/target/*-cli.jar; do CLI="$jar"; done
for jar in "$ROOT"/shardml.bench/target/*-driver.jar; do DRIVER="$jar"; done
if [[ -z "$CLI" || -z "$DRIVER" ]]; then
	echo "calibration: no CLI or driver jar under target/; run 'mvn install' first" >&2
	exit 2
fi
if (( KEYS < 10 )); then
	echo "calibration: KEYS must be at least 10" >&2
	exit 2
fi
# counts.py must fail a run whose manifest lists a counter error; check that first
if ! python3 -I "$CAL/test_counts.py"; then
	echo "calibration: counts.py self-test failed" >&2
	exit 2
fi
if [[ $CLUSTER == local ]] && ! up_log=$("$BENCH/up.sh" 2>&1); then
	echo "$up_log" >&2
	echo "calibration: bench/up.sh failed" >&2
	exit 2
fi

compose() { docker compose "$@"; } # COMPOSE_FILE above
psql_db() {
	compose exec -T -e PGOPTIONS="-c client_min_messages=warning -c search_path=$SCHEMA" \
		coordinator psql -U postgres -v ON_ERROR_STOP=1 -qAtX "$@"
}
SERVICES=(coordinator worker1 worker2 worker3)

# GUCs for the run, on every node; reset on exit
set_gucs() { # one ALTER SYSTEM per argument (each must run outside a transaction block)
	local svc stmt args
	for svc in "${SERVICES[@]}"; do
		args=()
		for stmt in "$@"; do args+=(-c "$stmt"); done
		compose exec -T "$svc" psql -U postgres -v ON_ERROR_STOP=1 -qAtX "${args[@]}" -c "SELECT pg_reload_conf();" >/dev/null || return 1
	done
}
work=$(mktemp -d)
cleanup() {
	[[ -n ${peak_pid:-} ]] && kill -TERM "$peak_pid" 2>/dev/null
	set_gucs "ALTER SYSTEM RESET citus.enable_stat_counters" "ALTER SYSTEM RESET citus.recover_2pc_interval" \
		"ALTER SYSTEM RESET citus.enable_local_execution" 2>/dev/null
	psql_db -c "DROP SCHEMA IF EXISTS $SCHEMA CASCADE;" </dev/null >/dev/null 2>&1
	rm -rf "$work"
}
trap cleanup EXIT
# an interrupt or kill exits through the EXIT trap too, so the settings are always reset
trap 'exit 130' INT
trap 'exit 143' TERM
if ! compose exec -T coordinator psql -U postgres -v ON_ERROR_STOP=1 -qAtX -c "CREATE EXTENSION IF NOT EXISTS pg_stat_statements;" >/dev/null; then
	echo "calibration: pg_stat_statements is not available (bench/docker-compose.yml preloads it; recreate the cluster)" >&2
	exit 2
fi
gucs=("ALTER SYSTEM SET citus.enable_stat_counters = on" "ALTER SYSTEM SET citus.recover_2pc_interval = -1")
[[ $LOCAL_EXEC == off ]] && gucs+=("ALTER SYSTEM SET citus.enable_local_execution = off")
if ! set_gucs "${gucs[@]}"; then
	echo "calibration: cannot set citus.enable_stat_counters / citus.recover_2pc_interval" >&2
	exit 2
fi

# the models and workloads at KEYS keys (ref: KEYS / 10)
mkdir -p "$work/in"
cp "$CAL"/*.msql "$CAL"/*.shardml "$work/in/"
for f in "$CAL"/*.workload; do
	sed -E "s/size: 1000000 \}/size: $KEYS }/; s/size: 100000 \}/size: $((KEYS / 10)) }/" "$f" >"$work/in/$(basename "$f")"
done

session="$OUT/$(date -u +%Y%m%dT%H%M%SZ)-keys$KEYS-rtt$RTT"
mkdir -p "$session"
{
	echo "keys=$KEYS warmup=$WARMUP duration=$DURATION clients=$CLIENTS mode=$MODE rate=$RATE reps=$REPS rtt=$RTT entry=$ENTRY targets=$TARGETS cluster=$CLUSTER local_exec=$LOCAL_EXEC prepare_threshold=$PREPARE_THRESHOLD java=${JAVA[*]}"
	echo "commit=$(git -C "$ROOT" rev-parse HEAD 2>/dev/null)"
	compose exec -T coordinator psql -U postgres -qAtX -c "SELECT citus_version();"
} >"$session/session.txt"
[[ $CLUSTER == phase4 ]] && cp "$ENV_JSON" "$session/environment.json"

# mode (b): Citus local execution hides the entry worker's own executions from the per-node counters
local_execution=$(compose exec -T worker1 psql -U postgres -qAtX -c "SHOW citus.enable_local_execution;" | tr -d '[:space:]')
if [[ $local_execution != "$LOCAL_EXEC" ]]; then
	echo "calibration: citus.enable_local_execution is $local_execution on the cluster, LOCAL_EXEC=$LOCAL_EXEC (amendment 11)" >&2
	exit 2
fi
# peak client backends per node over each measured run (backendPeak, recorded only; backend_peak.py): counted
# from the host's /proc on the host's cores, so it needs no connection slot and runs nothing on a node's cores
peak_pid=""
start_peak() {
	rm -f "$work/peak.json"
	[[ $CLUSTER == phase4 ]] || return 0
	local svc pids="" host_cpus
	for svc in "${SERVICES[@]}"; do
		pids+="$svc=$(docker inspect -f '{{.State.Pid}}' "$(compose ps -q "$svc")" 2>/dev/null) "
	done
	host_cpus=$(python3 -I -c 'import json, sys; print(json.load(open(sys.argv[1]))["cpus"]["allocation"].get("host") or "")' "$session/environment.json" 2>/dev/null)
	# shellcheck disable=SC2086 # one argument per node
	if [[ -n $host_cpus ]] && command -v taskset >/dev/null; then
		taskset -c "$host_cpus" python3 -I "$CAL/backend_peak.py" sample "$work/peak.json" 0.5 $pids &
	else
		python3 -I "$CAL/backend_peak.py" sample "$work/peak.json" 0.5 $pids &
	fi
	peak_pid=$!
}
stop_peak() {
	[[ -n $peak_pid ]] || return 0
	kill -TERM "$peak_pid" 2>/dev/null
	wait "$peak_pid" 2>/dev/null
	peak_pid=""
}
run_options=(--mode "$MODE" --clients "$CLIENTS" --targets "$TARGETS" --entry "$ENTRY" --schema "$SCHEMA" --prepare-threshold "$PREPARE_THRESHOLD")
# the node behind each target (mode b: the published worker ports, in order), for counts.py's reference-read check
target_nodes=""
if [[ $ENTRY == workers ]]; then
	IFS=',' read -r -a target_list <<<"$TARGETS"
	for i in "${!target_list[@]}"; do target_nodes+="${target_nodes:+,}${target_list[$i]}=worker$((i + 1)):5432"; done
fi
[[ -n "$RATE" ]] && run_options+=(--rate "$RATE")
failures=0
for entry in "${BENCHMARKS[@]}"; do
	IFS='|' read -r model workloads <<<"$entry"
	selected=()
	for w in $workloads; do
		[[ -z "$ONLY" || "$model/$w" =~ $ONLY ]] && selected+=("$w")
	done
	[[ ${#selected[@]} -gt 0 ]] || continue
	echo "== $model"
	m="$work/in/$model.shardml"
	gen="$work/gen-$model"
	if ! "${JAVA[@]}" -jar "$CLI" generate "$m" -o "$gen" >"$work/gen.log" 2>&1; then
		echo "  FAIL  shardml generate $model"; failures=$((failures + 1)); continue
	fi
	db=$(basename "$gen"/*-schema.sql -schema.sql)
	psql_db -c "DROP SCHEMA IF EXISTS $SCHEMA CASCADE;" -c "CREATE SCHEMA $SCHEMA;" </dev/null >/dev/null
	start=$(date +%s)
	deployed=1
	for step in schema distribution placement; do
		file="$gen/$db-$step.sql"
		[[ -f "$file" ]] || continue
		if [[ $step == placement ]]; then
			sed "s/shard_transfer_mode => 'force_logical'/shard_transfer_mode => '$TRANSFER_MODE'/" "$file" >"$work/placement-run.sql"
			file="$work/placement-run.sql"
		fi
		if ! psql_db <"$file" >"$work/$step.log" 2>&1; then
			echo "  FAIL  $db-$step.sql"; tail -5 "$work/$step.log"; failures=$((failures + 1)); deployed=0
		fi
	done
	[[ $deployed -eq 1 ]] || continue
	echo "  deploy $(( $(date +%s) - start )) s"
	# load with the first workload: every workload of a model declares the same tables and rows
	start=$(date +%s)
	if ! "${JAVA[@]}" -jar "$DRIVER" load --targets "127.0.0.1:$PORT" --schema "$SCHEMA" --jobs "$JOBS" "$work/in/${selected[0]}.workload" "$m" \
		>"$session/$model-load.log" 2>"$work/load.err"; then
		echo "  FAIL  driver load"; grep -v SHML_0 "$work/load.err" | tail -3; failures=$((failures + 1)); continue
	fi
	echo "  load   $(( $(date +%s) - start )) s: $(grep '^load: [0-9]' "$session/$model-load.log")"
	# pg_stat_statements from a clean slate: the statements of a shard move can leave an entry whose text
	# holds a NUL byte, and then reading the view fails ("invalid byte sequence for encoding UTF8: 0x00");
	# nothing moves during the runs, and the touches are deltas, so a reset here loses nothing
	for svc in "${SERVICES[@]}"; do
		compose exec -T "$svc" psql -U postgres -v ON_ERROR_STOP=1 -qAtX -c "SELECT pg_stat_statements_reset();" >/dev/null ||
			{ echo "  FAIL  pg_stat_statements_reset on $svc"; failures=$((failures + 1)); }
	done
	for w in "${selected[@]}"; do
		wl="$work/in/$w.workload"
		"${JAVA[@]}" -jar "$DRIVER" touches --json "$wl" "$m" >"$work/touches.json" 2>/dev/null
		for rep in $(seq 1 "$REPS"); do
			label="$model/$w rep $rep"
			measured_warmup=0
			[[ $WARMUP_IN == driver ]] && measured_warmup=$WARMUP
			if [[ $WARMUP_IN == run ]] && (( WARMUP > 0 )); then
				"${JAVA[@]}" -jar "$DRIVER" run "${run_options[@]}" --warmup 0 --duration "$WARMUP" --rep "$rep" --out "$work/warmup" "$wl" "$m" \
					>"$work/warmup.log" 2>&1 || { echo "  FAIL  $label: warm-up run"; tail -3 "$work/warmup.log"; failures=$((failures + 1)); continue; }
			fi
			start_peak
			"${JAVA[@]}" -jar "$DRIVER" run "${run_options[@]}" --warmup "$measured_warmup" --duration "$DURATION" --rep "$rep" --out "$session/runs" "$wl" "$m" \
				>"$work/run.log" 2>"$work/run.err"
			run_rc=$?
			stop_peak
			if (( run_rc != 0 )); then
				echo "  FAIL  $label: driver run"; grep -v SHML_0 "$work/run.err" | tail -3; failures=$((failures + 1)); continue
			fi
			# the driver snapshots the counters around the measured window into manifest.json (Counters.java)
			dir=$(sed -n 's/.*-> //p' "$work/run.log" | head -1)
			cp "$work/touches.json" "$dir/model-touches.json"
			if [[ $CLUSTER == phase4 ]]; then
				# the RTT before the run (this harness call's verification, with its retune if any) and after
				# it, into the manifest; recorded only, nothing is judged on the after-run figure
				after=$(python3 -I "$BENCH/phase4/cluster.py" ping 2>/dev/null | tail -1)
				# each node's memory.swap.max after the run (recorded only; the pre-run check requires 0)
				swap_after=""
				for svc in "${SERVICES[@]}"; do
					swap_after+="$svc=$(compose exec -T "$svc" cat /sys/fs/cgroup/memory.swap.max 2>/dev/null | tr -d '[:space:]') "
				done
				python3 -I "$CAL/rtt_record.py" "$dir/manifest.json" "$session/environment.json" "${after:-null}" "$swap_after"
				python3 -I "$CAL/backend_peak.py" merge "$dir/manifest.json" "$work/peak.json"
			fi
			if ! python3 "$CAL/counts.py" --manifest "$dir/manifest.json" --result "$dir/result.json" \
				--touches "$work/touches.json" --model "$m" --entry "$ENTRY" --clients "$CLIENTS" --label "$label" \
				--local-execution "$local_execution" ${target_nodes:+--target-nodes "$target_nodes"} \
				--json-out "$dir/counts.json"; then
				failures=$((failures + 1))
			fi
		done
	done
done

echo
echo "records: $session"
if [[ $failures -gt 0 ]]; then
	echo "FAILED: $failures"
	exit 1
fi
echo "OK: every microbenchmark ran and its counts per transaction agree with the model"
