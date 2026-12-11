#!/usr/bin/env bash
# The Phase 4 VM on Azure (docs/phase4-validation-plan.md 5.3, step P4.5), with the Azure CLI only.
#
#   bench/phase4/provision.sh create          resource group, VM (cloud-init.yaml), NSG: ssh from this machine's IP only
#   bench/phase4/provision.sh sync [COMMIT]   ship COMMIT (default HEAD) as a git bundle, check it out, build the jars
#   bench/phase4/provision.sh up RTT          sync nothing; on the VM: bench/phase4/cluster.py up --rtt RTT
#   bench/phase4/provision.sh ssh [CMD..]     a shell (or a command) on the VM, in ~/shardML
#   bench/phase4/provision.sh fetch           copy the VM's bench-runs/ here, under bench-runs/vm/
#   bench/phase4/provision.sh stop            deallocate (between sessions: no compute billed; the disk is kept)
#   bench/phase4/provision.sh start           start again, and re-open ssh to this machine's current IP
#   bench/phase4/provision.sh destroy         delete the resource group: everything, after a confirmation
#
# Environment: RG (default shardml-phase4), LOCATION (default westeurope), VM (default shardml-p4), VM_SIZE
# (default Standard_D32s_v5; Standard_D16s_v5 is the plan's smaller candidate), ADMIN (default shardml),
# SSH_KEY (default ~/.ssh/id_ed25519.pub, else ~/.ssh/id_rsa.pub), OPERATOR_IP (default: asked of api.ipify.org).
# The code is not cloned from GitHub: `sync` sends a bundle of the one commit, so the VM needs no credentials,
# runs exactly what is committed (uncommitted changes are not sent), and the records carry the commit hash.
# Results stay on the VM under ~/shardML/bench-runs until `fetch`; `destroy` deletes them.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
RG=${RG:-shardml-phase4}
LOCATION=${LOCATION:-westeurope}
VM=${VM:-shardml-p4}
VM_SIZE=${VM_SIZE:-Standard_D32s_v5}
ADMIN=${ADMIN:-shardml}
if [[ -z "${SSH_KEY:-}" ]]; then
	SSH_KEY=~/.ssh/id_ed25519.pub
	[[ -f $SSH_KEY ]] || SSH_KEY=~/.ssh/id_rsa.pub
fi
SSH_OPTS=(-o StrictHostKeyChecking=accept-new -o ServerAliveInterval=30)

log() { echo "provision: $*" >&2; }
die() { log "$*"; exit 1; }

operator_ip() {
	local ip=${OPERATOR_IP:-$(curl -fsS --max-time 10 https://api.ipify.org)}
	[[ $ip =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "cannot tell this machine's public IP; set OPERATOR_IP"
	echo "$ip"
}

open_ssh() {
	local ip
	ip=$(operator_ip)
	az network nsg rule create -g "$RG" --nsg-name "${VM}NSG" -n ssh-operator --priority 100 --direction Inbound \
		--access Allow --protocol Tcp --destination-port-ranges 22 --source-address-prefixes "$ip/32" -o none
	log "ssh open to $ip only"
}

vm_ip() {
	az vm show -d -g "$RG" -n "$VM" --query publicIps -o tsv
}

on_vm() { # a command on the VM, in ~/shardML when it exists
	local ip
	ip=$(vm_ip)
	[[ -n $ip ]] || die "the VM has no public IP (stopped? run start)"
	ssh "${SSH_OPTS[@]}" "$ADMIN@$ip" "cd ~/shardML 2>/dev/null || cd ~; $*"
}

cmd=${1:-}
shift || true
case $cmd in
create)
	command -v az >/dev/null || die "the Azure CLI (az) is needed"
	[[ -f $SSH_KEY ]] || die "no public key at $SSH_KEY; set SSH_KEY"
	init=$(mktemp)
	trap 'rm -f "$init"' EXIT
	sed "s/__ADMIN__/$ADMIN/g" "$HERE/cloud-init.yaml" >"$init"
	az group create -n "$RG" -l "$LOCATION" --tags project=shardml phase=4 -o none
	log "creating $VM ($VM_SIZE) in $RG/$LOCATION"
	az vm create -g "$RG" -n "$VM" --size "$VM_SIZE" --image Ubuntu2404 \
		--admin-username "$ADMIN" --ssh-key-values "$SSH_KEY" \
		--os-disk-size-gb 256 --storage-sku Premium_LRS --public-ip-sku Standard \
		--nsg-rule NONE --custom-data "$init" -o none
	open_ssh
	log "waiting for cloud-init"
	on_vm "cloud-init status --wait >/dev/null; docker --version; java -version 2>&1 | head -1; nproc; free -g | head -2"
	log "ready: $ADMIN@$(vm_ip); next: $0 sync"
	;;
sync)
	commit=$(git -C "$ROOT" rev-parse --verify "${1:-HEAD}^{commit}")
	[[ -z $(git -C "$ROOT" status --porcelain --untracked-files=no) ]] ||
		log "note: uncommitted changes are not sent; the VM runs $commit as committed"
	bundle=$(mktemp)
	trap 'rm -f "$bundle"; git -C "$ROOT" update-ref -d refs/shardml/sync 2>/dev/null || true' EXIT
	git -C "$ROOT" update-ref refs/shardml/sync "$commit"
	git -C "$ROOT" bundle create -q "$bundle" refs/shardml/sync
	ip=$(vm_ip)
	scp -q "${SSH_OPTS[@]}" "$bundle" "$ADMIN@$ip:shardml.bundle"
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
		ssh -t "${SSH_OPTS[@]}" "$ADMIN@$(vm_ip)" "cd ~/shardML 2>/dev/null; exec bash -l"
	else
		on_vm "$(printf '%q ' "$@")"
	fi
	;;
fetch)
	mkdir -p "$ROOT/bench-runs/vm"
	rsync -a -e "ssh ${SSH_OPTS[*]}" "$ADMIN@$(vm_ip):shardML/bench-runs/" "$ROOT/bench-runs/vm/"
	log "copied to bench-runs/vm/"
	;;
stop)
	az vm deallocate -g "$RG" -n "$VM" -o none
	log "deallocated (the disk, and the results on it, are kept)"
	;;
start)
	az vm start -g "$RG" -n "$VM" -o none
	open_ssh
	log "started: $ADMIN@$(vm_ip); the cluster is down after a restart: $0 up RTT"
	;;
destroy)
	log "this deletes resource group $RG: the VM, its disk and every result not fetched"
	read -r -p "type the resource group's name to confirm: " answer
	[[ $answer == "$RG" ]] || die "not confirmed"
	az group delete -n "$RG" --yes
	log "deleted $RG"
	;;
*)
	sed -n '2,19p' "$0" | sed 's/^# \{0,1\}//'
	exit 2
	;;
esac
