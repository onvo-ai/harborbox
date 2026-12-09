#!/usr/bin/env bash
# Firewall the sandbox bridge on a Harborbox host.
#
# OpenSandbox starts every sandbox on Docker's default bridge (docker0,
# `[docker] network_mode = "bridge"`). Out of the box that bridge lets a
# sandbox reach:
#
#   - every other container on docker0, other sandboxes' execd included;
#   - the cloud metadata service (169.254.169.254);
#   - the private network (10.0.0.0/8) and every other Docker network
#     (172.16.0.0/12) on the host, through routing or published-port NAT;
#   - every port the host itself listens on (node_exporter, the otel
#     collector, Traefik, the API proxy on 10.0.0.4:8000, other sandboxes'
#     published execd ports on 172.17.0.1).
#
# This script closes all of that and leaves public internet egress open.
# Onvo's widgets need no network at all (the worker uploads the data as
# files), but docker0 is shared with Coolify's sentinel, which pushes
# metrics out, so cutting public egress here would take it down too. That
# needs sandboxes on their own network first.
#
# Replies to connections that start elsewhere still flow: the Harborbox API
# reaches each sandbox's execd through 172.17.0.1:<published port>, and those
# replies come back in through docker0.
#
# Usage, as root:
#   sandbox-firewall.sh apply     load the rules now (idempotent)
#   sandbox-firewall.sh remove    take them out again
#   sandbox-firewall.sh install   copy this script to /usr/local/sbin and
#                                 install a systemd unit that re-applies it
#                                 before Docker at boot and whenever
#                                 Docker restarts
set -euo pipefail

BRIDGE="${SANDBOX_BRIDGE:-docker0}"
FWD=HB-SANDBOX-FWD
IN=HB-SANDBOX-IN
BLOCKED_V4=(169.254.0.0/16 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 100.64.0.0/10)
REJECT=(-j REJECT --reject-with icmp-admin-prohibited)

if [[ $EUID -ne 0 ]]; then
  echo "run as root" >&2
  exit 1
fi

ensure_jump() { # table-cmd chain match... -- target
  local cmd=$1 chain=$2; shift 2
  "$cmd" -C "$chain" "$@" 2>/dev/null || "$cmd" -I "$chain" 1 "$@"
}

drop_jump() {
  local cmd=$1 chain=$2; shift 2
  while "$cmd" -C "$chain" "$@" 2>/dev/null; do "$cmd" -D "$chain" "$@"; done
}

fresh_chain() {
  local cmd=$1 chain=$2
  "$cmd" -N "$chain" 2>/dev/null || "$cmd" -F "$chain"
}

apply() {
  # Traffic between two containers on the same bridge never reaches
  # iptables unless br_netfilter is loaded. Without it the `-o $BRIDGE`
  # rule below is a no-op and one sandbox can still talk to another.
  [[ -d /proc/sys/net/bridge ]] || modprobe br_netfilter
  sysctl -q -w net.bridge.bridge-nf-call-iptables=1
  sysctl -q -w net.bridge.bridge-nf-call-ip6tables=1

  # Docker creates DOCKER-USER when it starts; we only ever add to it.
  iptables -N DOCKER-USER 2>/dev/null || true

  fresh_chain iptables "$FWD"
  iptables -A "$FWD" -m conntrack --ctstate RELATED,ESTABLISHED -j RETURN
  iptables -A "$FWD" -o "$BRIDGE" "${REJECT[@]}"
  for net in "${BLOCKED_V4[@]}"; do
    iptables -A "$FWD" -d "$net" "${REJECT[@]}"
  done
  iptables -A "$FWD" -j RETURN
  ensure_jump iptables DOCKER-USER -i "$BRIDGE" -j "$FWD"

  # Anything addressed to the host itself (any of its addresses) is INPUT,
  # not FORWARD, so DOCKER-USER never sees it.
  fresh_chain iptables "$IN"
  iptables -A "$IN" -m conntrack --ctstate RELATED,ESTABLISHED -j RETURN
  iptables -A "$IN" "${REJECT[@]}"
  ensure_jump iptables INPUT -i "$BRIDGE" -j "$IN"

  # docker0 carries no IPv6, but a container could still try link-local.
  ip6tables -N DOCKER-USER 2>/dev/null || true
  ensure_jump ip6tables DOCKER-USER -i "$BRIDGE" -j DROP
  ensure_jump ip6tables INPUT -i "$BRIDGE" -j DROP

  echo "sandbox firewall applied on $BRIDGE"
}

remove() {
  drop_jump iptables DOCKER-USER -i "$BRIDGE" -j "$FWD"
  drop_jump iptables INPUT -i "$BRIDGE" -j "$IN"
  drop_jump ip6tables DOCKER-USER -i "$BRIDGE" -j DROP
  drop_jump ip6tables INPUT -i "$BRIDGE" -j DROP
  for chain in "$FWD" "$IN"; do
    iptables -F "$chain" 2>/dev/null || true
    iptables -X "$chain" 2>/dev/null || true
  done
  # br_netfilter stays loaded: unloading it under running containers is
  # riskier than leaving it.
  echo "sandbox firewall removed from $BRIDGE"
}

install_unit() {
  install -m 0755 "$0" /usr/local/sbin/sandbox-firewall.sh
  echo br_netfilter > /etc/modules-load.d/harborbox-sandbox-firewall.conf
  cat > /etc/systemd/system/harborbox-sandbox-firewall.service <<'UNIT'
[Unit]
Description=Firewall the Harborbox sandbox bridge (docker0)
# Before Docker, so no sandbox ever starts unfirewalled at boot. Docker
# leaves DOCKER-USER's contents and our INPUT jump alone when it starts or
# restarts; PartOf re-applies anyway whenever Docker is restarted.
Before=docker.service
PartOf=docker.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/sbin/sandbox-firewall.sh apply
# No ExecStop: stopping Docker must not open the bridge. Take the rules out
# by hand with `sandbox-firewall.sh remove`.

[Install]
WantedBy=docker.service
UNIT
  systemctl daemon-reload
  systemctl enable --now harborbox-sandbox-firewall.service
  systemctl restart harborbox-sandbox-firewall.service
}

case "${1:-}" in
  apply) apply ;;
  remove) remove ;;
  install) install_unit ;;
  *) echo "usage: $0 apply|remove|install" >&2; exit 2 ;;
esac
