#!/usr/bin/env bash
# Provision the two-VM topology on an Ubuntu Operator Host (KVM/QEMU + libvirt). Run as root on the HOST.
# NOT executed in CI (needs /dev/kvm). After both VMs boot, run verify-topology.sh INSIDE the control VM: it checks the
# boundary and only then writes /etc/aiagent/isolation.json, without which production services refuse to start.
set -euo pipefail
IMG=${IMG:-/var/lib/libvirt/images}
BASE=${BASE:-$IMG/ubuntu-24.04-server-cloudimg-amd64.img}   # verify against Ubuntu SHA256SUMS before use
BASE_SHA256=${BASE_SHA256:-}
HERE=$(cd "$(dirname "$0")" && pwd)
PLAN_ONLY=0
for arg in "$@"; do
  case "$arg" in
    --plan|--dry-run) PLAN_ONLY=1 ;;
    *) echo "unknown option: $arg" >&2; exit 2 ;;
  esac
done

[ -e /dev/kvm ] || { echo "no /dev/kvm: hardware virtualisation unavailable" >&2; exit 2; }
for c in virsh qemu-img cloud-localds; do
  command -v "$c" >/dev/null || { echo "missing $c (apt install qemu-kvm libvirt-daemon-system cloud-image-utils)" >&2; exit 2; }
done
[ -f "$BASE" ] || { echo "missing base image: $BASE" >&2; exit 2; }
if [ -n "$BASE_SHA256" ]; then
  echo "$BASE_SHA256  $BASE" | sha256sum -c - >/dev/null || { echo "base image SHA256 mismatch: $BASE" >&2; exit 2; }
fi

# Never delete or overwrite existing VMs/disks by name collision (DEP-01).
for vm in control exec; do
  if virsh --connect qemu:///system dominfo "aiagent-$vm" >/dev/null 2>&1; then
    echo "refusing to overwrite existing libvirt domain aiagent-$vm" >&2
    exit 3
  fi
  if [ -e "$IMG/aiagent-$vm.qcow2" ] || [ -e "$IMG/aiagent-$vm-seed.iso" ]; then
    echo "refusing to overwrite existing VM disk/seed for aiagent-$vm in $IMG" >&2
    exit 3
  fi
done

if [ "$PLAN_ONLY" = "1" ]; then
  echo "PLAN: create aiagent-control and aiagent-exec from $BASE in $IMG (no changes made)"
  exit 0
fi

for vm in control exec; do
  qemu-img create -f qcow2 -F qcow2 -b "$BASE" "$IMG/aiagent-$vm.qcow2" 40G
  cloud-localds "$IMG/aiagent-$vm-seed.iso" "$HERE/cloud-init/$vm-user-data.yaml"
done
virsh define "$HERE/trusted-control-vm.xml"
virsh define "$HERE/untrusted-execution-vm.xml"
virsh start aiagent-exec
virsh start aiagent-control
echo "Started. Next: install the cell supervisor + keys in aiagent-exec, copy deploy/ into aiagent-control,"
echo "run deploy/kvm/verify-topology.sh there, then: docker compose -f deploy/compose/compose.yaml up -d"
