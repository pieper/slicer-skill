#!/usr/bin/env bash
# launch.sh -- rent and manage a disposable 3D Slicer coding sandbox on vast.ai.
#
# Runs on YOUR machine. Needs the `vastai` CLI (logged in) and python3.
#
#   ./launch.sh offers            show the cheapest matching offers (free, rents nothing)
#   ./launch.sh up                rent the cheapest offer, wait until the desktop is ready
#   ./launch.sh status            state, address and ports of the sandbox
#   ./launch.sh logs [N]          last N lines of instance log (default 80)
#   ./launch.sh wait              block until remote setup prints SANDBOX-READY
#   ./launch.sh ssh [cmd...]      open a shell (or run a command) on the box
#   ./launch.sh stop | start      pause / resume billing for the GPU, keeping the disk
#   ./launch.sh destroy [-y]      delete the instance and everything on it
#
# `up` is the only command that spends money. It asks before renting unless -y is given.
#
# Tunables (environment):
#   SANDBOX_QUERY          full `vastai search offers` query (replaces the default)
#   SANDBOX_GEO            geolocation clause           (default: geolocation in [US])
#   SANDBOX_MAX_PRICE      max $/hour                   (default: 0.60)
#   SANDBOX_DISK           container disk in GB         (default: 40)
#   SANDBOX_IMAGE          docker image                 (default: vastai/linux-desktop:<pinned tag>)
#   SANDBOX_PROVISION_URL  raw URL of remote-setup.sh   (default: main branch on GitHub)
#   SANDBOX_SKILL_MODE     lightweight | full | web     (passed through to remote-setup.sh)
#   SANDBOX_HTTPS          1 = serve the portal/desktop over HTTPS with the image's
#                          self-signed certificate     (default: 0, plain HTTP like vast's template)
#   SANDBOX_SSH_KEY        private key for `ssh`        (default: ssh's own defaults)
#   VASTAI                 path to the vastai CLI

set -euo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ID_FILE=$HERE/.instance-id

GPUS='[RTX_3070,RTX_3070_Ti,RTX_3080,RTX_3080_Ti,RTX_3090,RTX_3090_Ti,RTX_4070,RTX_4070_Ti,RTX_4070S,RTX_4070S_Ti,RTX_4080,RTX_4080S,RTX_4090,RTX_5070,RTX_5070_Ti,RTX_5080,RTX_5090,RTX_A4000,RTX_A5000,RTX_A6000,RTX_4000Ada,RTX_5000Ada,RTX_6000Ada,L4,L40,L40S,A10,A40]'
GEO=${SANDBOX_GEO:-geolocation in [US]}
MAX_PRICE=${SANDBOX_MAX_PRICE:-0.60}
DISK=${SANDBOX_DISK:-40}
IMAGE=${SANDBOX_IMAGE:-vastai/linux-desktop:cuda-12.9-ubuntu24.04-2026-06-16}
PROVISION_URL=${SANDBOX_PROVISION_URL:-https://raw.githubusercontent.com/pieper/slicer-skill/main/sandbox/remote-setup.sh}
QUERY=${SANDBOX_QUERY:-gpu_name in $GPUS num_gpus=1 gpu_ram>=8 cuda_max_good>=12.9 rentable=true verified=true reliability>0.98 disk_space>=$DISK inet_down>=200 dph_total<=$MAX_PRICE $GEO}

# Ports and portal layout copied from vast's official "Linux Desktop Container" template
# (vastai search templates 'image=vastai/linux-desktop'), minus the Jupyter entries,
# which only exist in vast's jupyter launch mode.
PORTAL='localhost:1111:11111:/:Instance Portal|localhost:6100:16100:/:Selkies Low Latency Desktop|localhost:6200:16200:/guacamole:Apache Guacamole Desktop (VNC)|localhost:8384:18384:/:Syncthing'
ENV_OPTS="-p 1111:1111 -p 6100:6100 -p 73478:73478 -p 8384:8384 -p 72299:72299 -p 6200:6200 -p 5900:5900"
ENV_OPTS+=" -e OPEN_BUTTON_TOKEN=1 -e OPEN_BUTTON_PORT=1111 -e DATA_DIRECTORY=/workspace/"
ENV_OPTS+=" -e PORTAL_CONFIG=\"$PORTAL\" -e SELKIES_ENCODER=x264enc"
# Without "all", the NVIDIA runtime exposes compute only: no OpenGL for Slicer's 3D views.
ENV_OPTS+=" -e NVIDIA_DRIVER_CAPABILITIES=all"
ENV_OPTS+=" -e PROVISIONING_SCRIPT=$PROVISION_URL"
[ "${SANDBOX_HTTPS:-0}" = 1 ] && ENV_OPTS+=" -e ENABLE_HTTPS=true"
[ -n "${SANDBOX_SKILL_MODE:-}" ] && ENV_OPTS+=" -e SANDBOX_SKILL_MODE=$SANDBOX_SKILL_MODE"

say()  { echo "==> $*"; }
info() { echo "    $*"; }
die()  { echo "launch.sh: $*" >&2; exit 1; }

# ─── vastai CLI discovery ────────────────────────────────────────────
VAST=()
find_vast() {
    if [ -n "${VASTAI:-}" ]; then VAST=("$VASTAI")
    elif command -v vastai >/dev/null 2>&1; then VAST=(vastai)
    elif command -v uvx >/dev/null 2>&1; then VAST=(uvx --quiet vastai)
    else die "vastai CLI not found. Install it with 'uv tool install vastai' or 'pip install vastai', or set VASTAI=/path/to/vastai."
    fi
    command -v python3 >/dev/null 2>&1 || die "python3 is required"
    [ -f "$HOME/.config/vastai/vast_api_key" ] || [ -n "${VAST_API_KEY:-}" ] \
        || die "no vast.ai API key. Run: ${VAST[*]} set api-key <key>   (key from https://cloud.vast.ai/manage-keys/)"
}
vast() { "${VAST[@]}" "$@"; }

instance_id() {
    [ -s "$ID_FILE" ] || die "no sandbox recorded in $ID_FILE. Run './launch.sh up' first, or write an instance id into that file."
    cat "$ID_FILE"
}

# Print one summary of `vastai show instance --raw` JSON read from stdin.
summarize() {
    python3 -c '
import json, sys
try:
    d = json.load(sys.stdin)
except ValueError:
    print("    (no instance data; it may have been destroyed)"); sys.exit(3)
ports = d.get("ports") or {}
def hp(key):
    m = ports.get(key) or []
    return m[0].get("HostPort") if m else None
ip = d.get("public_ipaddr") or "?"
# The image serves plain HTTP unless it was launched with ENABLE_HTTPS=true.
env = json.dumps(d.get("extra_env") or "")
scheme = "https" if "ENABLE_HTTPS" in env and "true" in env.split("ENABLE_HTTPS", 1)[1][:12].lower() else "http"
print("    id       : %s   (%s, %s, $%.3f/h)" % (d.get("id"), d.get("gpu_name"), d.get("geolocation"), d.get("dph_total") or 0))
print("    status   : %s  %s" % (d.get("actual_status"), (d.get("status_msg") or "").strip()[:100]))
portal = hp("1111/tcp")
if portal:
    tok = d.get("jupyter_token")
    print("    portal   : %s://%s:%s/%s" % (scheme, ip, portal, ("?token=" + tok) if tok else ""))
    print("               (or press Open on https://cloud.vast.ai/instances/ , which logs you in)")
    print("    desktop  : Selkies -> %s://%s:%s/   Guacamole/VNC -> %s://%s:%s/guacamole" % (scheme, ip, hp("6100/tcp"), scheme, ip, hp("6200/tcp")))
    print("    raw VNC  : %s:%s" % (ip, hp("5900/tcp")))
else:
    print("    ports    : not mapped yet")
'
}

# ─── commands ────────────────────────────────────────────────────────
cmd_offers() {
    find_vast
    say "Offers matching: $QUERY"
    vast search offers "$QUERY" -o dph_total --raw | python3 -c '
import json, sys
offers = json.load(sys.stdin)
if not offers:
    print("    none. Loosen SANDBOX_MAX_PRICE / SANDBOX_GEO / SANDBOX_QUERY."); sys.exit(0)
print("    %-10s %-14s %5s %8s %7s %9s  %s" % ("offer", "gpu", "vram", "$/hour", "reliab", "down Mbps", "location"))
for o in offers[:8]:
    print("    %-10s %-14s %4.0fG %8.3f %7.3f %9.0f  %s" % (
        o["id"], o.get("gpu_name"), (o.get("gpu_ram") or 0) / 1024.0, o.get("dph_total") or 0,
        o.get("reliability2") or o.get("reliability") or 0, o.get("inet_down") or 0, o.get("geolocation")))
print("    (%d total; `up` takes the first row)" % len(offers))
'
}

cmd_up() {
    local yes=${1:-}
    find_vast
    if [ -s "$ID_FILE" ]; then
        die "a sandbox is already recorded (instance $(cat "$ID_FILE")). Use './launch.sh status', or './launch.sh destroy' first."
    fi
    say "Searching offers"
    local pick offer desc
    pick=$(vast search offers "$QUERY" -o dph_total --raw | python3 -c '
import json, sys
offers = json.load(sys.stdin)
if not offers: sys.exit(4)
o = offers[0]
print("%s\t%s %.0fGB in %s at $%.3f/hour (reliability %.3f)" % (
    o["id"], o.get("gpu_name"), (o.get("gpu_ram") or 0) / 1024.0, o.get("geolocation"),
    o.get("dph_total") or 0, o.get("reliability2") or o.get("reliability") or 0))
') || die "no offers match. Try './launch.sh offers' with a higher SANDBOX_MAX_PRICE or a wider SANDBOX_GEO."
    offer=${pick%%$'\t'*}
    desc=${pick#*$'\t'}
    info "cheapest: offer $offer -- $desc"
    info "image   : $IMAGE, ${DISK}GB disk"
    info "setup   : $PROVISION_URL"
    if [ "$yes" != "-y" ]; then
        read -r -p "    Rent this machine? Billing starts immediately. [y/N] " ans
        case "$ans" in y|Y|yes) ;; *) die "cancelled; nothing was rented" ;; esac
    fi

    say "Creating instance"
    local out id
    out=$(vast create instance "$offer" --image "$IMAGE" --env "$ENV_OPTS" --disk "$DISK" \
            --onstart-cmd 'entrypoint.sh' --ssh --direct --raw 2>&1) || die "create failed: $out"
    id=$(python3 -c 'import re,sys; m=re.search(r"new_contract\W+(\d+)", sys.stdin.read()); print(m.group(1) if m else "")' <<<"$out")
    [ -n "$id" ] || die "could not read the new instance id from: $out"
    echo "$id" > "$ID_FILE"
    info "instance $id created (recorded in $ID_FILE)"

    say "Waiting for the container to start (the ~5GB image pull dominates on a cold host)"
    local status="" last="" i
    for i in $(seq 1 240); do
        status=$(vast show instance "$id" --raw 2>/dev/null | python3 -c '
import json, sys
try: d = json.load(sys.stdin)
except ValueError: print("unknown"); sys.exit(0)
print("%s|%s" % (d.get("actual_status") or "scheduling", (d.get("status_msg") or "").strip().splitlines()[-1][:90] if d.get("status_msg") else ""))' || echo unknown)
        [ "$status" != "$last" ] && info "[$(( i * 5 ))s] ${status/|/  }" && last=$status
        case "$status" in running\|*) break ;; esac
        sleep 5
    done
    case "$status" in running\|*) ;; *)
        die "instance $id did not reach 'running' in 20 min. Inspect with './launch.sh logs', or './launch.sh destroy' and try again (hosts vary)." ;;
    esac

    cmd_status
    cmd_wait || true
}

cmd_status() {
    find_vast
    local id; id=$(instance_id)
    say "Sandbox instance $id"
    vast show instance "$id" --raw 2>/dev/null | summarize || true
}

cmd_logs() {
    find_vast
    vast logs "$(instance_id)" --tail "${1:-80}"
}

cmd_wait() {
    find_vast
    local id log i; id=$(instance_id)
    say "Waiting for remote setup (Slicer, VS Code, Zoo Code, slicer-skill): typically 4-8 min"
    local seen=""
    for i in $(seq 1 120); do
        log=$(vast logs "$id" --tail 400 2>/dev/null || true)
        # Echo each new "==> step" line once.
        while IFS= read -r line; do
            case "$seen" in *"$line"*) ;; *) info "$line"; seen+="$line"$'\n' ;; esac
        done < <(grep -E '^==> \[|^    WARNING: ' <<<"$log" || true)
        if grep -q 'SANDBOX-READY' <<<"$log"; then
            say "Sandbox is ready. Open the desktop and follow sandbox/README.md from step 3."
            return 0
        fi
        if grep -q 'SANDBOX-FAILED' <<<"$log"; then
            grep 'SANDBOX-FAILED' <<<"$log" | tail -1
            die "remote setup failed. See './launch.sh logs 200', or './launch.sh ssh' and read /var/log/slicer-sandbox.log"
        fi
        sleep 10
    done
    echo "launch.sh: no SANDBOX-READY in the instance log after 20 min." >&2
    echo "  Setup may still be fine: check './launch.sh ssh tail -5 /var/log/slicer-sandbox.log'" >&2
    echo "  or the Logs tab of the Instance Portal." >&2
    return 1
}

cmd_ssh() {
    find_vast
    local url hostport host port
    url=$(vast ssh-url "$(instance_id)") || die "could not get the ssh address"
    hostport=${url#ssh://}; host=${hostport%%:*}; port=${hostport##*:}
    local opts=(-o StrictHostKeyChecking=accept-new -o ServerAliveInterval=15 -p "$port")
    [ -n "${SANDBOX_SSH_KEY:-}" ] && opts+=(-i "$SANDBOX_SSH_KEY" -o IdentitiesOnly=yes)
    exec ssh "${opts[@]}" "$host" "$@"
}

cmd_stop()  { find_vast; vast stop instance "$(instance_id)";  info "stopped: GPU billing paused, disk storage still billed"; }
cmd_start() { find_vast; vast start instance "$(instance_id)"; info "starting: './launch.sh status' for the (possibly new) ports"; }

cmd_destroy() {
    find_vast
    local id; id=$(instance_id)
    vast show instance "$id" --raw 2>/dev/null | summarize || true
    if [ "${1:-}" != "-y" ]; then
        read -r -p "    Destroy instance $id and ALL data on it? [y/N] " ans
        case "$ans" in y|Y|yes) ;; *) die "cancelled; the instance is still running and billing" ;; esac
    fi
    vast destroy instance "$id" <<<"y"
    rm -f "$ID_FILE"
    say "Destroyed instance $id. Confirm nothing is left with: ${VAST[*]} show instances"
}

usage() { sed -n '2,/^$/s/^# \{0,1\}//p' "${BASH_SOURCE[0]}"; }

case "${1:-}" in
    offers|--dry-run) cmd_offers ;;
    up)       shift; cmd_up "${1:-}" ;;
    status)   cmd_status ;;
    logs)     shift; cmd_logs "${1:-}" ;;
    wait)     cmd_wait ;;
    ssh)      shift; cmd_ssh "$@" ;;
    stop)     cmd_stop ;;
    start)    cmd_start ;;
    destroy|down) shift; cmd_destroy "${1:-}" ;;
    ""|-h|--help|help) usage ;;
    *) usage; die "unknown command: $1" ;;
esac
