#!/usr/bin/env bash
# The validation harness (plan sections 1.2 to 1.4, 2.5, 2.6, 3; step P4.7): one banking point (s, rank offset)
# with both layouts, C (banking_by_customer) and A (banking_by_account), on the same cluster. Called by
# bench/validation/session.py, one command per call:
#
#   run.sh deploy     generate both layouts, create schema val_c and val_a, deploy each (schema, distribution and
#                     placement scripts), load each with the driver's loader at the point's s and rank offset
#                     (the loader checks rows per node against the model's data-skew rows exactly, plan 2.5, and
#                     a mismatch fails the call), then reset pg_stat_statements on every node
#   run.sh measure    one closed-loop run of one layout: a warm-up driver run (discarded), then the measured run,
#                     around which the driver snapshots the counters into manifest.json (Counters.java); then the
#                     count check against the model (bench/calibration/counts.py), as the calibration does
#   run.sh drop       drop both schemas
#
# Environment:
#   INPUTS     directory holding banking.workload, banking.msql and the two .shardml files (required)
#   S, OFFSET  the point: zipf s and rank offset (required for deploy and measure)
#   LAYOUT     C or A (measure)
#   CLIENTS, REP, WARMUP, DURATION   the run (measure; WARMUP 0 skips the warm-up run)
#   LOCAL_EXEC on (default) or off (a diagnostic run: per-node counts checked, plan amendment 11, point 7)
#   OUT        the records directory of a measure call (runs/ under it) or of a deploy call (load logs)
#   CLUSTER    phase4 (the pinned VM cluster, bench/phase4/cluster.py, already up) or local (bench/up.sh: amd64
#              emulated on Apple Silicon, counts only; nothing measured there is a result)
#   JOBS       loader connections (default 4)
#
# Every run enters through the workers (mode b, plan 2.6: client i through worker i mod 3), with local execution on
# but in diagnostic runs and unnamed statements (prepareThreshold 0), plan amendment 11. On CLUSTER=phase4 a
# measure call starts with `cluster.py verify --retune` (exit 3 when the cluster still does not verify), pins the
# driver to its cores, and records the RTT before and after the run, swap after it and the peak client backends per
# node (rttChecks, swapAfterRun, backendPeak), as bench/calibration/run.sh does.
set -uo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
BENCH="$ROOT/bench"
CAL="$BENCH/calibration"
PORT=${CITUS_PORT:-5433}
CMD=${1:-}
INPUTS=${INPUTS:-}
S=${S:-}
OFFSET=${OFFSET:-0}
LAYOUT=${LAYOUT:-}
CLIENTS=${CLIENTS:-9}
REP=${REP:-1}
WARMUP=${WARMUP:-120}
DURATION=${DURATION:-300}
LOCAL_EXEC=${LOCAL_EXEC:-on}
OUT=${OUT:-}
CLUSTER=${CLUSTER:-local}
JOBS=${JOBS:-4}
TRANSFER_MODE=${TRANSFER_MODE:-block_writes}
SERVICES=(coordinator worker1 worker2 worker3)
schema_of() { [[ $1 == C ]] && echo val_c || echo val_a; }
model_of() { [[ $1 == C ]] && echo banking-by-customer || echo banking-by-account; }

die() { echo "validation: $*" >&2; exit 2; }
[[ $CMD == deploy || $CMD == measure || $CMD == drop ]] || die "usage: run.sh deploy|measure|drop (environment: see the header)"
[[ -n $INPUTS && -f $INPUTS/banking.workload ]] || die "INPUTS must hold banking.workload"
[[ $CMD == drop || -n $S ]] || die "S is required"
[[ $OFFSET =~ ^[0-9]+$ ]] || die "OFFSET must be a whole number"
[[ $LOCAL_EXEC == on || $LOCAL_EXEC == off ]] || die "LOCAL_EXEC must be on or off"
[[ $CLUSTER == local || $CLUSTER == phase4 ]] || die "CLUSTER must be local or phase4"

shopt -s nullglob
CLI= DRIVER=
for jar in "$ROOT"/shardml.cli/target/*-cli.jar; do CLI="$jar"; done
for jar in "$ROOT"/shardml.bench/target/*-driver.jar; do DRIVER="$jar"; done
[[ -n "$CLI" && -n "$DRIVER" ]] || die "no CLI or driver jar under target/; run 'mvn install' first"

JAVA=(java)
export COMPOSE_FILE="$BENCH/docker-compose.yml"
TARGETS=127.0.0.1:${CITUS_WORKER1_PORT:-5434},127.0.0.1:${CITUS_WORKER2_PORT:-5435},127.0.0.1:${CITUS_WORKER3_PORT:-5436}
TARGET_NODES=127.0.0.1:${CITUS_WORKER1_PORT:-5434}=worker1:5432,127.0.0.1:${CITUS_WORKER2_PORT:-5435}=worker2:5432,127.0.0.1:${CITUS_WORKER3_PORT:-5436}=worker3:5432
ENV_JSON="$ROOT/bench-runs/env/current.json"
if [[ $CLUSTER == phase4 ]]; then
	if [[ $CMD == measure ]] && ! python3 -I "$BENCH/phase4/cluster.py" verify --retune; then
		echo "validation: the phase 4 cluster does not verify (after at most one netem retune)" >&2
		exit 3
	fi
	read -r DRIVER_CPUS SHARED_BUFFERS < <(python3 -I -c 'import json, sys
d = json.load(open(sys.argv[1]))
print(d["driverCpus"], d["sharedBuffers"])' "$ENV_JSON")
	export COMPOSE_FILE="$BENCH/docker-compose.yml:$ROOT/bench-runs/env/compose.phase4.yml" SHARED_BUFFERS
	if [[ $DRIVER_CPUS != - ]]; then
		command -v taskset >/dev/null || die "taskset is needed to pin the driver (util-linux)"
		JAVA=(taskset -c "$DRIVER_CPUS" java)
	fi
fi

compose() { docker compose "$@"; }
psql_in() { # schema, then psql arguments
	local schema=$1
	shift
	compose exec -T -e PGOPTIONS="-c client_min_messages=warning -c search_path=$schema" \
		coordinator psql -U postgres -v ON_ERROR_STOP=1 -qAtX "$@"
}
set_gucs() {
	local svc stmt args
	for svc in "${SERVICES[@]}"; do
		args=()
		for stmt in "$@"; do args+=(-c "$stmt"); done
		compose exec -T "$svc" psql -U postgres -v ON_ERROR_STOP=1 -qAtX "${args[@]}" -c "SELECT pg_reload_conf();" >/dev/null || return 1
	done
}
work=$(mktemp -d)
peak_pid=""
cleanup() {
	[[ -n $peak_pid ]] && kill -TERM "$peak_pid" 2>/dev/null
	if [[ $CMD == measure ]]; then
		set_gucs "ALTER SYSTEM RESET citus.enable_stat_counters" "ALTER SYSTEM RESET citus.recover_2pc_interval" \
			"ALTER SYSTEM RESET citus.enable_local_execution" 2>/dev/null
	fi
	rm -rf "$work"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

point=(--set "s=$S" --rank-offset "$OFFSET")

if [[ $CMD == drop ]]; then
	for l in C A; do psql_in public -c "DROP SCHEMA IF EXISTS $(schema_of "$l") CASCADE;" >/dev/null || exit 1; done
	echo "dropped val_c, val_a"
	exit 0
fi

if [[ $CMD == deploy ]]; then
	[[ -n $OUT ]] || die "OUT is required"
	mkdir -p "$OUT"
	compose exec -T coordinator psql -U postgres -v ON_ERROR_STOP=1 -qAtX -c "CREATE EXTENSION IF NOT EXISTS pg_stat_statements;" >/dev/null ||
		die "pg_stat_statements is not available (bench/docker-compose.yml preloads it)"
	for l in C A; do
		model="$INPUTS/$(model_of "$l").shardml"
		schema=$(schema_of "$l")
		gen="$work/gen-$l"
		"${JAVA[@]}" -jar "$CLI" generate "$model" -o "$gen" >"$work/gen.log" 2>&1 || { cat "$work/gen.log" >&2; echo "validation: generate $l failed" >&2; exit 1; }
		db=$(basename "$gen"/*-schema.sql -schema.sql)
		psql_in public -c "DROP SCHEMA IF EXISTS $schema CASCADE;" -c "CREATE SCHEMA $schema;" >/dev/null || exit 1
		start=$(date +%s)
		for step in schema distribution placement; do
			file="$gen/$db-$step.sql"
			[[ -f "$file" ]] || continue
			if [[ $step == placement ]]; then
				sed "s/shard_transfer_mode => 'force_logical'/shard_transfer_mode => '$TRANSFER_MODE'/" "$file" >"$work/placement-run.sql"
				file="$work/placement-run.sql"
			fi
			if ! psql_in "$schema" <"$file" >"$work/$step.log" 2>&1; then
				tail -5 "$work/$step.log" >&2
				echo "validation: $l $db-$step.sql failed" >&2
				exit 1
			fi
		done
		echo "$l deploy $(( $(date +%s) - start )) s"
		start=$(date +%s)
		if ! "${JAVA[@]}" -jar "$DRIVER" load --targets "127.0.0.1:$PORT" --schema "$schema" --jobs "$JOBS" "${point[@]}" \
			"$INPUTS/banking.workload" "$model" >"$OUT/load-$l.log" 2>"$work/load.err"; then
			grep -v SHML_0 "$work/load.err" | tail -3 >&2
			tail -3 "$OUT/load-$l.log" >&2
			echo "validation: load $l failed (plan 2.5: a row-count mismatch stops the session)" >&2
			exit 1
		fi
		echo "$l load $(( $(date +%s) - start )) s: $(grep '^load: ' "$OUT/load-$l.log" | tail -1)"
	done
	for svc in "${SERVICES[@]}"; do
		compose exec -T "$svc" psql -U postgres -v ON_ERROR_STOP=1 -qAtX -c "SELECT pg_stat_statements_reset();" >/dev/null ||
			{ echo "validation: pg_stat_statements_reset on $svc failed" >&2; exit 1; }
	done
	echo "deployed and loaded: s=$S offset=$OFFSET"
	exit 0
fi

# measure
[[ $LAYOUT == C || $LAYOUT == A ]] || die "LAYOUT must be C or A"
[[ -n $OUT ]] || die "OUT is required"
[[ $CLIENTS =~ ^[0-9]+$ && $REP =~ ^[0-9]+$ && $WARMUP =~ ^[0-9]+$ && $DURATION =~ ^[0-9]+$ ]] || die "CLIENTS, REP, WARMUP, DURATION must be whole numbers"
model="$INPUTS/$(model_of "$LAYOUT").shardml"
schema=$(schema_of "$LAYOUT")
wl="$INPUTS/banking.workload"
mkdir -p "$OUT"
gucs=("ALTER SYSTEM SET citus.enable_stat_counters = on" "ALTER SYSTEM SET citus.recover_2pc_interval = -1")
[[ $LOCAL_EXEC == off ]] && gucs+=("ALTER SYSTEM SET citus.enable_local_execution = off")
set_gucs "${gucs[@]}" || { echo "validation: cannot set the run's GUCs" >&2; exit 2; }
local_execution=$(compose exec -T worker1 psql -U postgres -qAtX -c "SHOW citus.enable_local_execution;" | tr -d '[:space:]')
if [[ $local_execution != "$LOCAL_EXEC" ]]; then
	echo "validation: citus.enable_local_execution is $local_execution, planned $LOCAL_EXEC (amendment 11)" >&2
	exit 2
fi
"${JAVA[@]}" -jar "$DRIVER" touches --json "${point[@]}" "$wl" "$model" >"$work/touches.json" 2>/dev/null ||
	{ echo "validation: driver touches failed" >&2; exit 1; }
start_peak() {
	rm -f "$work/peak.json"
	[[ $CLUSTER == phase4 ]] || return 0
	local svc pids="" host_cpus
	for svc in "${SERVICES[@]}"; do
		pids+="$svc=$(docker inspect -f '{{.State.Pid}}' "$(compose ps -q "$svc")" 2>/dev/null) "
	done
	host_cpus=$(python3 -I -c 'import json, sys; print(json.load(open(sys.argv[1]))["cpus"]["allocation"].get("host") or "")' "$ENV_JSON" 2>/dev/null)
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
run_options=(--mode closed --clients "$CLIENTS" --targets "$TARGETS" --entry workers --schema "$schema" --prepare-threshold 0 "${point[@]}")
label="banking $LAYOUT s=$S offset=$OFFSET clients $CLIENTS rep $REP local_exec $LOCAL_EXEC"
if (( WARMUP > 0 )); then
	"${JAVA[@]}" -jar "$DRIVER" run "${run_options[@]}" --warmup 0 --duration "$WARMUP" --rep "$REP" --out "$work/warmup" "$wl" "$model" \
		>"$work/warmup.log" 2>&1 || { tail -3 "$work/warmup.log" >&2; echo "validation: $label: warm-up run failed" >&2; exit 1; }
fi
start_peak
"${JAVA[@]}" -jar "$DRIVER" run "${run_options[@]}" --warmup 0 --duration "$DURATION" --rep "$REP" --out "$OUT/runs" "$wl" "$model" \
	>"$work/run.log" 2>"$work/run.err"
run_rc=$?
stop_peak
if (( run_rc != 0 )); then
	grep -v SHML_0 "$work/run.err" | tail -3 >&2
	echo "validation: $label: driver run failed" >&2
	exit 1
fi
dir=$(sed -n 's/.*-> //p' "$work/run.log" | head -1)
[[ -n $dir && -f $dir/manifest.json ]] || { echo "validation: $label: no run directory in the driver's output" >&2; exit 1; }
cp "$work/touches.json" "$dir/model-touches.json"
if [[ $CLUSTER == phase4 ]]; then
	after=$(python3 -I "$BENCH/phase4/cluster.py" ping 2>/dev/null | tail -1)
	swap_after=""
	for svc in "${SERVICES[@]}"; do
		swap_after+="$svc=$(compose exec -T "$svc" cat /sys/fs/cgroup/memory.swap.max 2>/dev/null | tr -d '[:space:]') "
	done
	cp "$ENV_JSON" "$OUT/environment.json"
	python3 -I "$CAL/rtt_record.py" "$dir/manifest.json" "$OUT/environment.json" "${after:-null}" "$swap_after"
	python3 -I "$CAL/backend_peak.py" merge "$dir/manifest.json" "$work/peak.json"
fi
echo "run: $dir"
python3 "$CAL/counts.py" --manifest "$dir/manifest.json" --result "$dir/result.json" --touches "$work/touches.json" \
	--model "$model" --entry workers --clients "$CLIENTS" --label "$label" --local-execution "$local_execution" \
	--target-nodes "$TARGET_NODES" --json-out "$dir/counts.json"
