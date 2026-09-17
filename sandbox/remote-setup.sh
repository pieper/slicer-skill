#!/usr/bin/env bash
# remote-setup.sh -- provision a disposable 3D Slicer coding sandbox.
#
# Runs ON the vast.ai instance, as root. launch.sh hands its raw URL to the
# vastai/linux-desktop image through PROVISIONING_SCRIPT, so it runs unattended
# at boot. It is also safe to run by hand:
#
#     sudo bash remote-setup.sh
#
# Every step checks before it acts, so re-running is cheap and harmless.
#
# Installs: 3D Slicer (latest stable), VS Code + Zoo Code, uv, slicer-skill.
# Configures: ~/workspace/.roo/{rules,mcp.json}, ~/.slicerrc.py (MCP autostart),
#             Slicer.ini WebServer defaults, desktop launchers.
#
# Tunables (environment):
#   SANDBOX_USER            desktop account to set up            (default: user)
#   SANDBOX_SKILL_MODE      slicer-skill setup.sh --mode         (default: lightweight)
#   SANDBOX_SKILL_INDEXES   slicer-skill setup.sh --indexes      (default: bm25)
#   SANDBOX_SKILL_REPO      git URL of the skill repo
#   SANDBOX_SKILL_REF       branch/tag to check out              (default: repo default)
#   SANDBOX_VSCODE_EXTENSION  agent extension id   (default: ZooCodeOrganization.zoo-code)
#   SANDBOX_MCP_PORT        port for the in-Slicer MCP server    (default: 2026)

# -E so the ERR trap below also fires inside functions.
set -Eeuo pipefail

if [ "$(id -u)" -ne 0 ]; then
    echo "remote-setup.sh: needs root, re-running under sudo..."
    exec sudo -E bash "$0" "$@"
fi

export DEBIAN_FRONTEND=noninteractive

LOG=/var/log/slicer-sandbox.log
READY_MARK=/var/log/slicer-sandbox.ready
exec > >(tee -a "$LOG") 2>&1

SB_USER=${SANDBOX_USER:-user}
SKILL_MODE=${SANDBOX_SKILL_MODE:-lightweight}
SKILL_INDEXES=${SANDBOX_SKILL_INDEXES:-bm25}
SKILL_REPO=${SANDBOX_SKILL_REPO:-https://github.com/pieper/slicer-skill}
SKILL_REF=${SANDBOX_SKILL_REF:-}
EXTENSION=${SANDBOX_VSCODE_EXTENSION:-ZooCodeOrganization.zoo-code}
MCP_PORT=${SANDBOX_MCP_PORT:-2026}
SLICER_URL='https://download.slicer.org/download?os=linux&stability=release'
SLICER_LINK=/opt/slicer

T0=$(date +%s)
step() { echo; echo "==> [$(( $(date +%s) - T0 ))s] $*"; }
info() { echo "    $*"; }
warn() { echo "    WARNING: $*"; }

WARNINGS=()
note_warning() { warn "$*"; WARNINGS+=("$*"); }

trap 'rc=$?; echo; echo "SANDBOX-FAILED (exit $rc) at line $LINENO: $BASH_COMMAND"; echo "Full log: $LOG"' ERR

rm -f "$READY_MARK"
echo "=================================================================="
echo " Slicer sandbox setup -- $(date -u +%Y-%m-%dT%H:%M:%SZ)"
echo "=================================================================="

# ─── 1. Desktop user ─────────────────────────────────────────────────
step "Desktop user: $SB_USER"
if id "$SB_USER" >/dev/null 2>&1; then
    info "exists"
else
    useradd -m -s /bin/bash "$SB_USER"
    info "created"
fi
SB_HOME=$(getent passwd "$SB_USER" | cut -d: -f6)
WS=$SB_HOME/workspace
SKILL=$WS/slicer-skill

# Run a command line as the desktop user with a login environment (HOME, PATH).
as_user() { runuser -l "$SB_USER" -c "$1"; }
# Hand a path we created as root to the desktop user.
own() { chown -R "$SB_USER:" "$@"; }
user_dir() { install -d -o "$SB_USER" -g "$(id -gn "$SB_USER")" "$@"; }

# ─── 2. System packages ──────────────────────────────────────────────
step "System packages (Slicer runtime libraries + tools)"
PKGS=(
    # tools the scripts below need
    ca-certificates curl wget git perl python3 python3-venv python3-pip
    # Slicer is an X11/GLX client: GLVND dispatch libs are required or Qt reports
    # "composeAndFlush: makeCurrent() failed" and the window never paints.
    libgl1 libglx0 libglvnd0 libopengl0 libegl1 libglu1-mesa
    # Qt xcb platform-plugin cluster (mandatory: "could not load the Qt platform plugin xcb")
    libxcb-icccm4 libxcb-image0 libxcb-keysyms1 libxcb-randr0 libxcb-render-util0
    libxcb-shape0 libxcb-sync1 libxcb-xfixes0 libxcb-xinerama0 libxcb-xkb1
    libxkbcommon-x11-0 libxcb-cursor0 libxcb-util1
    # libpcre2-16 is the Slicer *launcher's* own dependency; SQL/pulse are plugin deps
    libpcre2-16-0 libodbc2 libpq5 libpulse-mainloop-glib0
    # QtWebEngine (bundled Chromium) runtime
    libxcomposite1 libxdamage1 libxtst6 libasound2t64 libcups2t64 libhwloc15 libnspr4 libnss3
    fonts-dejavu-core
)
MISSING=()
for p in "${PKGS[@]}"; do
    dpkg -s "$p" >/dev/null 2>&1 || MISSING+=("$p")
done
if [ ${#MISSING[@]} -eq 0 ]; then
    info "all ${#PKGS[@]} packages already installed"
else
    info "installing ${#MISSING[@]} missing: ${MISSING[*]}"
    # Try the image's existing package lists first (fast); refresh only if that fails.
    if ! apt-get install -y --no-install-recommends "${MISSING[@]}" >/dev/null 2>&1; then
        info "refreshing package lists and retrying"
        apt-get update -qq
        if ! apt-get install -y --no-install-recommends "${MISSING[@]}" >/dev/null 2>&1; then
            info "batch install failed; installing one at a time"
            for p in "${MISSING[@]}"; do
                apt-get install -y --no-install-recommends "$p" >/dev/null 2>&1 \
                    || note_warning "apt package not installable: $p"
            done
        fi
    fi
fi

# ─── 3. 3D Slicer ────────────────────────────────────────────────────
step "3D Slicer (latest stable Linux release)"
if [ -x "$SLICER_LINK/Slicer" ]; then
    info "already installed: $(readlink -f "$SLICER_LINK")"
else
    tmp=$(mktemp /tmp/slicer-XXXXXX.tar.gz)
    info "downloading $SLICER_URL"
    curl -fL --retry 5 --retry-delay 3 -o "$tmp" "$SLICER_URL"
    info "extracting $(du -h "$tmp" | cut -f1) archive into /opt"
    # awk reads the whole listing: `head -1` would SIGPIPE tar and trip pipefail.
    top=$(tar -tzf "$tmp" | awk -F/ 'NR==1 {print $1}')
    [ -n "$top" ] || { echo "could not read the Slicer archive"; exit 1; }
    tar -xzf "$tmp" -C /opt
    rm -f "$tmp"
    [ -x "/opt/$top/Slicer" ] || { echo "Slicer launcher not found in /opt/$top"; exit 1; }
    ln -sfn "/opt/$top" "$SLICER_LINK"
    own "/opt/$top"
    info "installed /opt/$top"
fi

# ─── 4. Visual Studio Code ───────────────────────────────────────────
step "Visual Studio Code"
if command -v code >/dev/null 2>&1; then
    info "already installed"
else
    case "$(dpkg --print-architecture)" in
        amd64) code_os=linux-deb-x64 ;;
        arm64) code_os=linux-deb-arm64 ;;
        *) echo "unsupported architecture for VS Code: $(dpkg --print-architecture)"; exit 1 ;;
    esac
    deb=$(mktemp /tmp/vscode-XXXXXX.deb)
    curl -fL --retry 5 --retry-delay 3 -o "$deb" \
        "https://code.visualstudio.com/sha/download?build=stable&os=$code_os"
    chmod 644 "$deb"
    apt-get install -y "$deb" >/dev/null 2>&1 \
        || { apt-get update -qq && apt-get install -y "$deb" >/dev/null; }
    rm -f "$deb"
    info "installed"
fi

# ─── 5. uv ───────────────────────────────────────────────────────────
step "uv (Python package manager)"
if as_user 'command -v uv >/dev/null 2>&1 || [ -x "$HOME/.local/bin/uv" ]'; then
    info "already installed"
else
    as_user 'curl -LsSf https://astral.sh/uv/install.sh | sh' >/dev/null
    info "installed to $SB_HOME/.local/bin"
fi

# ─── 6. Coding-agent extension ───────────────────────────────────────
step "VS Code extension: $EXTENSION"
# Capture first: `grep -q` exiting early would SIGPIPE the producer and trip pipefail.
installed_exts=$(as_user "code --list-extensions" 2>/dev/null || true)
if grep -qix "$EXTENSION" <<<"$installed_exts"; then
    info "already installed"
elif as_user "code --install-extension '$EXTENSION' --force" >/dev/null 2>&1; then
    info "installed"
else
    note_warning "could not install $EXTENSION; install it from the Extensions panel in VS Code"
fi

# ─── 7. slicer-skill ─────────────────────────────────────────────────
step "slicer-skill (mode=$SKILL_MODE, indexes=$SKILL_INDEXES)"
user_dir "$WS"
if [ -d "$SKILL/.git" ]; then
    as_user "git -C '$SKILL' pull --ff-only" >/dev/null 2>&1 \
        || note_warning "slicer-skill: git pull failed (local changes?); keeping the existing checkout"
    info "updated existing clone"
else
    as_user "git clone ${SKILL_REF:+--branch '$SKILL_REF'} '$SKILL_REPO' '$SKILL'" >/dev/null 2>&1
    info "cloned $SKILL_REPO"
fi
# setup.sh has its own 24h cooldown stamp, so this is instant on re-runs.
as_user "cd '$SKILL' && ./setup.sh --mode '$SKILL_MODE' --indexes '$SKILL_INDEXES'"

# ─── 8. Workspace configuration for Zoo Code ─────────────────────────
step "Workspace agent configuration ($WS/.roo)"
user_dir "$WS/.roo" "$WS/.roo/rules"

cat > "$WS/.roo/rules/slicer-skill.md" <<EOF
# 3D Slicer programming context

For every task that touches 3D Slicer, its extensions, MRML, VTK, ITK, CTK or Qt:

1. Read \`$SKILL/SKILL.md\` first and follow its search workflow.
2. Ground answers in the local corpora under \`$SKILL/\` (Slicer source, extension
   index, Project Week pages) before relying on memory. Prefer the
   \`slicer-skill-search\` MCP tools for ranked search over plain grep.
3. A live Slicer is running on this machine. Drive it with the \`slicer\` MCP server
   (\`list_nodes\`, \`execute_python\`, \`screenshot\`, \`load_sample_data\`, file transfer).
   Verify behaviour in the running application, and take a screenshot to confirm
   anything visual, rather than assuming a script worked.
4. This is a disposable sandbox. Keep work you want to retain in \`$WS\` and push it
   to a git remote; everything else is lost when the instance is destroyed.
EOF

# Merge rather than overwrite, so servers the user adds later survive a re-run.
SKILL="$SKILL" MCP_PORT="$MCP_PORT" MCP_JSON="$WS/.roo/mcp.json" python3 - <<'EOF_PY'
import json, os
path = os.environ["MCP_JSON"]
skill = os.environ["SKILL"]
try:
    with open(path) as f:
        cfg = json.load(f)
except (OSError, ValueError):
    cfg = {}
servers = cfg.setdefault("mcpServers", {})
servers["slicer"] = {
    "type": "streamable-http",
    "url": "http://localhost:%s/mcp" % os.environ["MCP_PORT"],
    "alwaysAllow": [
        "list_nodes", "get_node_properties", "screenshot", "execute_python",
        "read_file", "write_file", "load_sample_data",
        "get_class", "get_subclasses", "get_method", "cpp_class_hierarchy",
    ],
    "disabled": False,
}
search = os.path.join(skill, "slicer-skill-search-mcp.py")
venv_python = os.path.join(skill, ".venv", "bin", "python")
if os.path.exists(search) and os.path.exists(venv_python):
    servers["slicer-skill-search"] = {
        "command": venv_python,
        "args": [search],
        "alwaysAllow": [
            "search_source", "search_discourse", "search_ctk", "search_vtkaddon",
            "search_slicerexecutionmodel", "index_status",
        ],
        "disabled": False,
    }
else:
    servers.pop("slicer-skill-search", None)
with open(path, "w") as f:
    json.dump(cfg, f, indent=2)
    f.write("\n")
print("    wrote %s (%s)" % (path, ", ".join(sorted(servers))))
EOF_PY

# Same pointer for Claude Code, in case it is used on this box later.
if [ ! -f "$WS/CLAUDE.md" ]; then
    cat > "$WS/CLAUDE.md" <<EOF
# Slicer Programming Reference

For 3D Slicer work, read and follow \`$SKILL/SKILL.md\`. A live Slicer is reachable
through the \`slicer\` MCP server at http://localhost:$MCP_PORT/mcp.
EOF
fi
own "$WS/.roo" "$WS/CLAUDE.md"

# ─── 9. Slicer auto-configuration ────────────────────────────────────
step "Slicer startup: MCP server autostart + WebServer defaults"
RC=$SB_HOME/.slicerrc.py
if [ -f "$RC" ] && grep -q 'slicer-sandbox MCP autostart' "$RC"; then
    info "$RC already has the autostart block"
else
    cat >> "$RC" <<EOF
# >>> slicer-sandbox MCP autostart >>>
# Starts slicer-skill's MCP server inside Slicer at launch, so no pasting into the
# Python console is needed. autoAllow=True skips the access-confirmation dialog:
# acceptable on a disposable sandbox, do not copy this to a workstation.
def _slicerSandboxStartMcp():
    import os, traceback
    skill = os.environ.setdefault("SLICER_SKILL_DIR", "$SKILL")
    path = os.path.join(skill, "slicer-mcp-server.py")
    try:
        ns = {"__name__": "slicer_mcp_server", "__file__": path}
        with open(path, encoding="utf-8") as f:
            exec(compile(f.read(), path, "exec"), ns)
        ns["mcpLogic"] = ns["startMcpServer"](port=$MCP_PORT, autoAllow=True)
        globals()["_slicerSandboxMcp"] = ns   # keep the server alive
    except Exception as e:
        traceback.print_exc()
        print("slicer-sandbox: MCP server did not start: %s" % e)

import qt
qt.QTimer.singleShot(1000, _slicerSandboxStartMcp)
# <<< slicer-sandbox MCP autostart <<<
EOF
    info "added autostart block to $RC"
fi
own "$RC"

# Pre-check "Slicer API" and "Slicer API exec" in the WebServer module's Advanced
# section. Only needed if the stock WebServer is started by hand (for example to use
# the PyPI mcp-slicer bridge); the autostarted MCP server above does not depend on it.
INI_DIR=$SB_HOME/.config/slicer.org
INI=$INI_DIR/Slicer.ini
user_dir "$SB_HOME/.config" "$INI_DIR"
if [ -f "$INI" ] && grep -q '^\[WebServer\]' "$INI"; then
    info "$INI already has a [WebServer] section; left unchanged"
else
    printf '\n[WebServer]\nenableSlicerHandler=true\nenableSlicerHandlerExec=true\n' >> "$INI"
    info "seeded [WebServer] defaults in $INI"
fi
own "$INI"

# ─── 10. Launchers ───────────────────────────────────────────────────
step "Desktop launchers"
# Chromium-based sandboxes (VS Code's Electron, Slicer's QtWebEngine) cannot create
# user namespaces inside an unprivileged container, so both are started without them.
cat > /usr/local/bin/sandbox-slicer <<EOF
#!/bin/sh
export QTWEBENGINE_DISABLE_SANDBOX=1
export SLICER_SKILL_DIR="$SKILL"
exec "$SLICER_LINK/Slicer" "\$@"
EOF
cat > /usr/local/bin/sandbox-code <<EOF
#!/bin/sh
[ \$# -eq 0 ] && set -- "$WS"
exec code --no-sandbox "\$@"
EOF
chmod 755 /usr/local/bin/sandbox-slicer /usr/local/bin/sandbox-code

user_dir "$SB_HOME/Desktop" "$SB_HOME/.local" "$SB_HOME/.local/share" "$SB_HOME/.local/share/applications"
write_launcher() {  # name, comment, exec, icon, file-stem
    local f
    for f in "$SB_HOME/Desktop/$5.desktop" "$SB_HOME/.local/share/applications/$5.desktop"; do
        cat > "$f" <<EOF
[Desktop Entry]
Type=Application
Name=$1
Comment=$2
Exec=$3
Icon=$4
Terminal=false
Categories=Development;Science;
EOF
        chmod 755 "$f"
        own "$f"
    done
}
write_launcher "3D Slicer" "3D Slicer with the MCP server autostarted" \
    /usr/local/bin/sandbox-slicer applications-science sandbox-slicer
write_launcher "VS Code (Slicer workspace)" "VS Code opened on $WS" \
    /usr/local/bin/sandbox-code code sandbox-code
info "sandbox-slicer and sandbox-code are on PATH and on the desktop"

# ─── Done ────────────────────────────────────────────────────────────
trap - ERR
date -u +%Y-%m-%dT%H:%M:%SZ > "$READY_MARK"
echo
echo "=================================================================="
echo " Setup finished in $(( $(date +%s) - T0 ))s"
echo "   Slicer      : sandbox-slicer   ($(readlink -f "$SLICER_LINK"))"
echo "   VS Code     : sandbox-code     (opens $WS)"
echo "   MCP server  : http://localhost:$MCP_PORT/mcp  (starts with Slicer)"
echo "   Skill       : $SKILL"
echo "   Log         : $LOG"
if [ ${#WARNINGS[@]} -gt 0 ]; then
    echo "   Warnings    :"
    for w in "${WARNINGS[@]}"; do echo "     - $w"; done
fi
echo "=================================================================="
echo "SANDBOX-READY"
