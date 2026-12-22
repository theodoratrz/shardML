#!/usr/bin/env bash
# The Phase 4 VM on Google Cloud's free trial (docs/phase4-validation-plan.md 5.3 and amendment 6, step P4.5),
# with the gcloud CLI only.
#
#   bench/phase4/provision.sh create          network, ssh from this machine's IP only, the VM (cloud-init.yaml)
#   bench/phase4/provision.sh sync [COMMIT]   ship COMMIT (default HEAD) as a git bundle, check it out, build the jars
#   bench/phase4/provision.sh up RTT          on the VM: bench/phase4/cluster.py up --rtt RTT
#   bench/phase4/provision.sh ssh [CMD..]     a shell (or a command) on the VM, in ~/shardML
#   bench/phase4/provision.sh fetch           copy the VM's bench-runs/ here, under bench-runs/vm/
#   bench/phase4/provision.sh quiet           hold snap refreshes and keep the apt timers off (idempotent), then show both
#   bench/phase4/provision.sh stop            stop the VM between sessions (only its disk uses credit)
#   bench/phase4/provision.sh start           start it again, and re-open ssh to this machine's current IP
#   bench/phase4/provision.sh destroy         delete the VM, its disk, the firewall rule and the network
#
# Environment: PROJECT (default: gcloud's configured project), ZONE (default us-central1-a), VM (default
# shardml-p4), MACHINE (default t2d-standard-8: 8 physical cores, SMT off, 32 GB), OPERATOR_IP (default: asked
# of api.ipify.org).
# Free: the free trial's billing account is never charged unless its owner activates a full account, which
# this script never does; the trial allows 8 vCPUs at once, exactly one t2d-standard-8. The trial's credit
# and its 90 days are the budget (amendment 6).
# The code is not cloned from GitHub: `sync` sends a bundle of the one commit, so the VM needs no credentials,
# runs exactly what is committed (uncommitted changes are not sent), and the records carry the commit hash.
# Results stay on the VM under ~/shardML/bench-runs until `fetch`; `destroy` deletes them.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
PROJECT=${PROJECT:-$(gcloud config get-value project 2>/dev/null || true)}
ZONE=${ZONE:-us-central1-a}
REGION=${ZONE%-*}
VM=${VM:-shardml-p4}
MACHINE=${MACHINE:-t2d-standard-8}
NETWORK=shardml
G=(--project "$PROJECT" --quiet)

log() { echo "provision: $*" >&2; }
die() { log "$*"; exit 1; }

command -v gcloud >/dev/null || die "the gcloud CLI is needed (brew install --cask google-cloud-sdk; gcloud init)"
[[ -n $PROJECT ]] || die "no project: set PROJECT or run gcloud init"

operator_ip() {
	local ip=${OPERATOR_IP:-$(curl -fsS --max-time 10 https://api.ipify.org)}
	[[ $ip =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "cannot tell this machine's public IP; set OPERATOR_IP"
	echo "$ip"
}

open_ssh() {
	local ip
	ip=$(operator_ip)
	if gcloud compute firewall-rules describe shardml-ssh "${G[@]}" >/dev/null 2>&1; then
		gcloud compute firewall-rules update shardml-ssh "${G[@]}" --source-ranges "$ip/32"
	else
		gcloud compute firewall-rules create shardml-ssh "${G[@]}" --network "$NETWORK" --direction INGRESS \
			--action ALLOW --rules tcp:22 --source-ranges "$ip/32"
	fi
	log "ssh open to $ip only"
}

on_vm() { # a command on the VM, in ~/shardML when it exists
	gcloud compute ssh "$VM" "${G[@]}" --zone "$ZONE" --command "cd ~/shardML 2>/dev/null || cd ~; $*"
}

# no automatic update during a session: a snap refresh runs `systemctl daemon-reload`, which resets the
# containers' memory.swap.max from 0 to max (the systemd cgroup driver; the aborted 0.1 ms rerun of 2026-12-20);
# apt's timers can reload too. The hold has no end date; `snap refresh --unhold` lifts it.
QUIET='set -e
sudo snap refresh --hold >/dev/null
sudo systemctl disable --now unattended-upgrades.service apt-daily.timer apt-daily-upgrade.timer 2>/dev/null || true
echo "snap: $(snap refresh --time | grep -E "^hold:" || echo "hold: none")"
for u in unattended-upgrades.service apt-daily.timer apt-daily-upgrade.timer; do
	echo "$u: $(systemctl is-enabled $u 2>/dev/null || true), $(systemctl is-active $u 2>/dev/null || true)"
done'

quota() { # the region's limit for a metric, or 0
	gcloud compute regions describe "$REGION" "${G[@]}" --format=json |
		python3 -c 'import json, sys
q = {x["metric"]: x["limit"] for x in json.load(sys.stdin)["quotas"]}
print(int(q.get(sys.argv[1], 0)))' "$1"
}

cmd=${1:-}
shift || true
case $cmd in
create)
	gcloud services enable compute.googleapis.com "${G[@]}"
	cpus=${MACHINE##*-}
	for metric in CPUS T2D_CPUS; do
		limit=$(quota "$metric")
		(( limit >= cpus )) || die "$REGION allows $limit $metric; $MACHINE needs $cpus (try another ZONE)"
	done
	if ! gcloud compute networks describe "$NETWORK" "${G[@]}" >/dev/null 2>&1; then
		gcloud compute networks create "$NETWORK" "${G[@]}" --subnet-mode auto
	fi
	open_ssh
	log "creating $VM ($MACHINE) in $PROJECT/$ZONE"
	gcloud compute instances create "$VM" "${G[@]}" --zone "$ZONE" --machine-type "$MACHINE" \
		--network "$NETWORK" --image-family ubuntu-2404-lts-amd64 --image-project ubuntu-os-cloud \
		--boot-disk-size 100GB --boot-disk-type pd-balanced \
		--metadata-from-file user-data="$HERE/cloud-init.yaml" --labels project=shardml,phase=4
	log "waiting for ssh and cloud-init"
	for _ in $(seq 30); do on_vm true 2>/dev/null && break; sleep 10; done
	on_vm 'cloud-init status --wait >/dev/null; sudo usermod -aG docker "$USER"; docker --version; java -version 2>&1 | head -1; nproc; free -g | head -2'
	on_vm "$QUIET"
	log "ready; next: $0 sync"
	;;
sync)
	commit=$(git -C "$ROOT" rev-parse --verify "${1:-HEAD}^{commit}")
	[[ -z $(git -C "$ROOT" status --porcelain --untracked-files=no) ]] ||
		log "note: uncommitted changes are not sent; the VM runs $commit as committed"
	bundle=$(mktemp -d)/shardml.bundle
	trap 'rm -rf "$(dirname "$bundle")"; git -C "$ROOT" update-ref -d refs/shardml/sync 2>/dev/null || true' EXIT
	git -C "$ROOT" update-ref refs/shardml/sync "$commit"
	git -C "$ROOT" bundle create -q "$bundle" refs/shardml/sync
	gcloud compute scp "$bundle" "$VM:shardml.bundle" "${G[@]}" --zone "$ZONE"
	# a fetch into the existing clone keeps bench-runs/ (ignored by git), the results
	on_vm "set -e; cd ~
		[ -d shardML/.git ] || git clone -q --no-checkout shardml.bundle shardML
		cd shardML && git fetch -q ~/shardml.bundle refs/shardml/sync && git checkout -q --detach FETCH_HEAD
		echo checked out \$(git rev-parse --short HEAD)
		mvn -B -q install -DskipTests"
	log "built $commit on the VM"
	;;
up)
	[[ $# -ge 1 ]] || die "usage: $0 up RTT_MS"
	on_vm "python3 bench/phase4/cluster.py up --rtt $(printf %q "$1")"
	;;
ssh)
	if [[ $# -eq 0 ]]; then
		gcloud compute ssh "$VM" "${G[@]}" --zone "$ZONE" -- -t "cd ~/shardML 2>/dev/null; exec bash -l"
	else
		on_vm "$(printf '%q ' "$@")"
	fi
	;;
fetch)
	mkdir -p "$ROOT/bench-runs/vm"
	gcloud compute scp --recurse "$VM:shardML/bench-runs/*" "$ROOT/bench-runs/vm/" "${G[@]}" --zone "$ZONE"
	log "copied to bench-runs/vm/"
	;;
quiet)
	on_vm "$QUIET"
	;;
stop)
	gcloud compute instances stop "$VM" "${G[@]}" --zone "$ZONE"
	log "stopped (the disk, and the results on it, are kept)"
	;;
start)
	gcloud compute instances start "$VM" "${G[@]}" --zone "$ZONE"
	open_ssh
	log "started; the cluster is down after a restart: $0 up RTT"
	;;
destroy)
	log "this deletes $VM, its disk (every result not fetched), the firewall rule and the network"
	read -r -p "type the VM's name to confirm: " answer
	[[ $answer == "$VM" ]] || die "not confirmed"
	gcloud compute instances delete "$VM" "${G[@]}" --zone "$ZONE" --delete-disks all || true
	gcloud compute firewall-rules delete shardml-ssh "${G[@]}" || true
	gcloud compute networks delete "$NETWORK" "${G[@]}" || true
	log "deleted"
	;;
*)
	sed -n '2,25p' "$0" | sed 's/^# \{0,1\}//'
	exit 2
	;;
esac
