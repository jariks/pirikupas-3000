#!/usr/bin/env bash
# Only nanobot's uid is fenced; root, flipboard, tailscaled and remote tailnet clients are unaffected.
set -euo pipefail
nanobot_uid=$(id -u "${NANOBOT_USER:-user}")
if [[ "$nanobot_uid" == 0 || "$nanobot_uid" == "$(id -u flipboard)" ]]; then
  echo 'Refusing to fence root or flipboard' >&2
  exit 1
fi

reject() {
  local tool=$1
  shift
  "$tool" -w -C OUTPUT "$@" -m owner --uid-owner "$nanobot_uid" -j REJECT 2>/dev/null ||
    "$tool" -w -I OUTPUT "$@" -m owner --uid-owner "$nanobot_uid" -j REJECT
}

reject iptables -o lo -p tcp --dport 8000
reject ip6tables -o lo -p tcp --dport 8000
# Connections to our own Tailscale address travel over lo, not tailscale0. Do not match an output interface.
# Fail closed if tailscaled cannot supply its addresses; the web unit Requires this service.
# Right after boot tailscaled runs before it has an address: wait (bounded) instead of failing the board's start.
for _ in $(seq 60); do
  ip4=$(tailscale ip -4 2>/dev/null || true)
  [[ -n "$ip4" ]] && break
  sleep 2
done
[[ -n "$ip4" ]] || { echo 'tailscale has no IPv4 address; refusing to start the board unfenced' >&2; exit 1; }
reject iptables -d "$ip4" -p tcp --dport 443
ip6=$(tailscale ip -6 2>/dev/null || true)
if [[ -n "$ip6" ]]; then
  reject ip6tables -d "$ip6" -p tcp --dport 443
fi
