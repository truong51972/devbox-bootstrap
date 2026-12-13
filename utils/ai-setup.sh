#!/usr/bin/env bash
# Explicit user-local AI setup. Keep the lock across the ordered batch.
set -Eeuo pipefail
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
[[ "${1:-}" == --yes ]] || { echo 'Use devbox agent setup to preview first.' >&2; exit 2; }
shift
(( $# )) || { echo 'Choose at least one setup item.' >&2; exit 2; }
(( EUID != 0 )) || { echo 'Run AI setup as a regular user.' >&2; exit 2; }
declare -A selected=()
for key in "$@"; do
    case "$key" in
        codex|claude|copilot|opencode|gemini|agy|graphify|rtk|skills-cli|rulesync|ponytail) ;;
        *) echo "Unsupported AI setup item: $key" >&2; exit 2 ;;
    esac
    [[ -z "${selected[$key]:-}" ]] || { echo "Duplicate item: $key" >&2; exit 2; }
    selected[$key]=1
done
if [[ -n "${selected[rtk]:-}${selected[ponytail]:-}" ]]; then selected[codex]=1; fi
export PATH="$PATH:$HOME/.local/bin"
# shellcheck source=utils/operation-lock.sh
source "$root/utils/operation-lock.sh"
devbox_acquire_lock
cd "$HOME"
# Check prerequisites for the full plan before changing anything.
needs_npm=0
if [[ -n "${selected[graphify]:-}" ]] && ! command -v graphify >/dev/null; then
    command -v uv >/dev/null || { echo 'Graphify requires uv; install uv in Development Tools first.' >&2; exit 1; }
fi
if [[ -n "${selected[agy]:-}" ]] && ! command -v agy >/dev/null; then
    command -v curl >/dev/null || { echo 'Antigravity installation requires curl.' >&2; exit 1; }
    [[ ! -e "$HOME/.local/bin/agy" && ! -L "$HOME/.local/bin/agy" ]] || { echo 'Refusing to overwrite existing agy path.' >&2; exit 1; }
fi
for cli in codex claude copilot opencode gemini; do
    if [[ -n "${selected[$cli]:-}" ]] && ! command -v "$cli" >/dev/null 2>&1; then needs_npm=1; fi
done
if [[ -n "${selected[skills-cli]:-}" ]]; then
    needs_npm=1
    command -v node >/dev/null || { echo 'Skills CLI requires Node.js >=22.20.' >&2; exit 1; }
    version="$(node -p 'process.versions.node')"
    major="${version%%.*}"; minor="${version#*.}"; minor="${minor%%.*}"
    if (( major < 22 || (major == 22 && minor < 20) )); then echo 'Skills CLI requires Node.js >=22.20.' >&2; exit 1; fi
fi
if (( needs_npm )); then
    command -v npm >/dev/null && command -v node >/dev/null || { echo 'Install Node.js and npm first.' >&2; exit 1; }
fi
install_cli() {
    local cli="$1" package="$2"
    [[ -n "${selected[$cli]:-}" ]] || return 0
    if command -v "$cli" >/dev/null 2>&1; then
        echo "Preserving existing $cli: $(command -v "$cli")"
    else
        if [[ -e "$HOME/.local/bin/$cli" || -L "$HOME/.local/bin/$cli" ]]; then
            echo "Refusing to overwrite existing $cli path." >&2; return 1
        fi
        timeout 300 npm install --global --prefix "$HOME/.local" --no-audit --no-fund "$package"
        hash -r
    fi
    timeout 15 "$cli" --version
}
install_cli codex @openai/codex
install_cli claude @anthropic-ai/claude-code
install_cli copilot @github/copilot
install_cli opencode @opencode/cli
install_cli gemini @google/gemini-cli
if [[ -n "${selected[skills-cli]:-}" ]]; then bash "$root/setup-ubuntu.sh" --only skills-cli; fi
if [[ -n "${selected[rulesync]:-}" ]]; then bash "$root/setup-ubuntu.sh" --only rulesync; fi
if [[ -n "${selected[rtk]:-}" ]]; then bash "$root/setup-ubuntu.sh" --only rtk --agents codex; fi
if [[ -n "${selected[ponytail]:-}" ]]; then bash "$root/setup-ubuntu.sh" --only ponytail --agents codex; fi
if [[ -n "${selected[graphify]:-}" ]]; then
    if ! command -v graphify >/dev/null; then timeout 300 uv tool install graphifyy; fi
    timeout 15 graphify --version
fi
if [[ -n "${selected[agy]:-}" ]]; then
    if ! command -v agy >/dev/null; then
        tmp="$(mktemp)"
        trap 'rm -f -- "$tmp"' EXIT
        curl -fsSL --max-time 60 https://antigravity.google/cli/install.sh -o "$tmp"
        timeout 300 bash "$tmp"
        if [[ -f "$HOME/.local/bin/agy" && ! -L "$HOME/.local/bin/agy" ]]; then
            mkdir -p "$HOME/.local/state/devbox-bootstrap/managed"
            sha256sum "$HOME/.local/bin/agy" | awk '{print $1}' > "$HOME/.local/state/devbox-bootstrap/managed/agy.sha256"
            chmod 600 "$HOME/.local/state/devbox-bootstrap/managed/agy.sha256"
        fi
        rm -f -- "$tmp"
        trap - EXIT
    fi
    timeout 15 agy --version
fi
echo 'AI setup commands completed. Restart the agent and inspect integration inventory. Login and runtime hook trust are not verified.'
