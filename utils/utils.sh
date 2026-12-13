#!/usr/bin/env bash

# Structured events for the TUI, separate from verbose installer output.
devbox_event() {
    [[ -n "${DEVBOX_EVENT_FILE:-}" ]] || return 0
    printf 'STATUS\t%s\t%s\n' "$1" "$2" >> "$DEVBOX_EVENT_FILE" || true
}

log() { printf '[devbox] %s\n' "$*"; }
warn() { printf '[devbox] WARNING: %s\n' "$*" >&2; }
die() { printf '[devbox] ERROR: %s\n' "$*" >&2; return 1; }

confirm() {
    local answer key="${2:-}" env_name=''
    if [[ "${DEVBOX_TUI_MODE:-}" == 1 ]]; then
        # TUI selections are explicit, default-no decisions. Never read from
        # /dev/tty inside the managed installer subprocess.
        case "$key" in
            change_shell) env_name=DEVBOX_CONFIRM_CHANGE_SHELL ;;
            docker_group) env_name=DEVBOX_CONFIRM_DOCKER_GROUP ;;
            ssh_key) env_name=DEVBOX_CONFIRM_SSH_KEY ;;
            kubectl_replace) env_name=DEVBOX_CONFIRM_KUBECTL_REPLACE ;;
            *) warn "Unrecognized unattended confirmation: $1"; return 1 ;;
        esac
        if [[ "${!env_name:-no}" == yes ]]; then
            log "Confirmed by Devbox TUI: $key"
            return 0
        fi
        warn "Skipped optional change: $key"
        return 1
    fi
    if [[ ! -t 0 ]]; then
        warn "Skipping optional prompt without a TTY: $1"
        return 1
    fi
    read -r -p "$1 [y/N]: " answer || return 1
    [[ "$answer" =~ ^[Yy]([Ee][Ss])?$ ]]
}

zsh_rc_file() {
    printf '%s\n' "${ZDOTDIR:-$HOME}/.zshrc"
}

shell_rc_file() {
    case "${BOOTSTRAP_TARGET_SHELL:-${SHELL##*/}}" in
        zsh) zsh_rc_file ;;
        bash) printf '%s\n' "$HOME/.bashrc" ;;
        *) die 'Only Bash and Zsh shell configuration is supported.' ;;
    esac
}

# Back up each existing rc file once per bootstrap execution before editing it.
declare -Ag __DEVBOX_BACKUPS=()
backup_shell_file() {
    local file="$1" stamp backup index
    [[ -f "$file" ]] || return 0
    [[ -n "${__DEVBOX_BACKUPS[$file]:-}" ]] && return 0
    stamp="${BOOTSTRAP_BACKUP_TIMESTAMP:-$(date +%Y%m%d-%H%M%S)}"
    backup="${file}.devbox-backup-${stamp}"
    index=1
    while [[ -e "$backup" ]]; do
        backup="${file}.devbox-backup-${stamp}-${index}"
        ((index+=1))
    done
    cp -p -- "$file" "$backup"
    __DEVBOX_BACKUPS[$file]="$backup"
    log "Backed up $file to $backup"
}

warn_legacy_shell_config() {
    local file
    for file in "$(zsh_rc_file)" "$HOME/.bashrc"; do
        [[ -f "$file" ]] || continue
        if grep -Eq '^# (Alias for uv python|Auto change to the last working directory on shell startup)$' "$file"; then
            warn "Legacy bootstrap blocks detected in $file; review old aliases or auto-cd manually."
        fi
    done
}

# Write a marked block once, without interpreting backslashes or shell expansions.
append_if_not_exists_in_script() {
    local marker="$1" content="$2" file="${3:-}"
    if [[ -z "$file" ]]; then
        file="$(shell_rc_file)" || return 1
    fi
    if [[ -f "$file" ]] && grep -Fqx -- "$marker" "$file"; then
        return 0
    fi
    # Older versions used different markers for these same integrations.
    # Preserve their contents and report them instead of duplicating shell hooks.
    if [[ -f "$file" ]]; then
        local old_marker=''
        case "$marker" in
            '# Zoxide setup') old_marker='# Zoxide setup for auto directory jumping' ;;
            '# kubectl completion and shortcut') old_marker='# For kubectl command auto-completion and alias' ;;
        esac
        if [[ -n "$old_marker" ]] && grep -Fqx -- "$old_marker" "$file"; then
            warn "Legacy shell integration detected ($old_marker). Skipping duplicate; review $file manually."
            return 0
        fi
    fi
    backup_shell_file "$file" || return 1
    touch "$file"
    printf '\n%s\n%s\n' "$marker" "$content" >> "$file"
}

# Edit the active Zsh rc (ZDOTDIR-aware) without mistaking commented plugins
# for enabled entries. Keep the original layout and create a backup first.
add_plugin_if_not_exists() {
    local plugin="$1" file status temp
    file="$(zsh_rc_file)" || return 1
    [[ "$plugin" =~ ^[a-zA-Z0-9_-]+$ ]] || { die "Invalid plugin name: $plugin"; return 1; }
    [[ -f "$file" ]] || { die "Missing $file (install Oh My Zsh first)"; return 1; }

    status=0
    awk -v target="$plugin" '
        function strip_comment(s) { sub(/#.*/, "", s); return s }
        /^[[:space:]]*plugins[[:space:]]*=\(/ && !seen { seen=1; active=1 }
        active {
            line=strip_comment($0)
            if (index(line, ")")) closed=1
            gsub(/[()]/, " ", line)
            gsub(/plugins[[:space:]]*=/, " ", line)
            count=split(line, words, /[[:space:]]+/)
            for (i=1; i<=count; i++) if (words[i]==target) present=1
            if (closed) active=0
        }
        END {
            if (!seen || !closed) exit 2
            exit present ? 0 : 1
        }
    ' "$file" || status=$?
    if (( status == 0 )); then return 0; fi
    if (( status != 1 )); then
        die "Malformed or missing plugins=(...) declaration in $file"
        return 1
    fi

    backup_shell_file "$file" || return 1
    temp="$(mktemp "${file}.XXXXXX")" || return 1
    if ! awk -v plugin="$plugin" '
        function strip_comment(s) { sub(/#.*/, "", s); return s }
        !done && /^[[:space:]]*plugins[[:space:]]*=\(/ { active=1 }
        active && index(strip_comment($0), ")") {
            if ($0 ~ /^[[:space:]]*\)/) print "  " plugin
            else sub(/\)/, " " plugin ")")
            done=1; active=0
        }
        { print }
    ' "$file" > "$temp"; then
        rm -f -- "$temp"
        return 1
    fi
    chmod --reference="$file" "$temp"
    mv -f -- "$temp" "$file"
}


# Ownership receipts identify exact verified artifacts, not arbitrary binaries
# found in /usr/local/bin. Existing unrecorded installations are not adopted.
record_managed_binary() {
    local name="$1" artifact="$2" state="$HOME/.local/state/devbox-bootstrap/managed" digest tmp
    digest="$(sha256sum -- "$artifact")" || return 1
    digest="${digest%% *}"
    [[ "$digest" =~ ^[0-9a-f]{64}$ ]] || return 1
    (umask 077; mkdir -p -- "$state") || return 1
    tmp="$(mktemp "$state/$name.sha256.XXXXXX")" || return 1
    if ! printf '%s\n' "$digest" > "$tmp" || ! mv -f -- "$tmp" "$state/$name.sha256"; then
        rm -f -- "$tmp"
        return 1
    fi
}

managed_binary_matches() {
    local name="$1" binary="$2" receipt expected actual
    receipt="$HOME/.local/state/devbox-bootstrap/managed/$name.sha256"
    [[ -f "$receipt" && ! -L "$receipt" && -f "$binary" && ! -L "$binary" && -x "$binary" ]] || return 1
    expected="$(cat -- "$receipt")" || return 1
    actual="$(sha256sum -- "$binary")" || return 1
    [[ "$expected" =~ ^[0-9a-f]{64}$ && "$expected" == "${actual%% *}" ]]
}

trusted_github_origin() {
    local origin="$1" project="$2"
    case "$origin" in
        "https://github.com/$project"|"https://github.com/$project.git"|"git@github.com:$project.git"|"ssh://git@github.com/$project.git") return 0 ;;
        *) return 1 ;;
    esac
}

# Check destination existence even if PATH does not expose the binary.
binary_destination_exists() { [[ -e "$1" || -L "$1" ]]; }

# Rulesync's official standalone installer owns the default ~/.rulesync/bin path.
rulesync_binary() {
    if command -v rulesync >/dev/null 2>&1; then
        command -v rulesync
    elif [[ -x "$HOME/.rulesync/bin/rulesync" ]]; then
        printf '%s\n' "$HOME/.rulesync/bin/rulesync"
    else
        return 1
    fi
}

install_rulesync_release() {
    local tmp binary="$HOME/.rulesync/bin/rulesync"
    command -v curl >/dev/null 2>&1 || { die 'Rulesync requires curl.'; return 1; }
    tmp="$(mktemp -d)" || return 1
    # The upstream installer downloads and verifies the published SHA-256 checksum.
    if ! curl -fsSL --retry 3 --connect-timeout 10 --max-time 60 \
        https://github.com/dyoshikawa/rulesync/releases/latest/download/install.sh -o "$tmp/install.sh" ||
        ! env -u RULESYNC_HOME -u RULESYNC_VERSION timeout 300 bash "$tmp/install.sh"; then
        rm -rf -- "$tmp"
        die 'Official Rulesync installer failed.'; return 1
    fi
    rm -rf -- "$tmp"
    [[ -f "$binary" && ! -L "$binary" && -x "$binary" ]] &&
        "$binary" --version || { die 'Rulesync verification failed.'; return 1; }
    record_managed_binary rulesync "$binary"
}

configure_rulesync_path() {
    local rc
    case ":${PATH}:" in
        *":$HOME/.rulesync/bin:"*) return 0 ;;
    esac
    if rc="$(shell_rc_file)"; then
        append_if_not_exists_in_script '# Rulesync standalone CLI' \
            'case ":$PATH:" in *":$HOME/.rulesync/bin:"*) ;; *) export PATH="$PATH:$HOME/.rulesync/bin" ;; esac' "$rc"
    else
        warn 'Add $HOME/.rulesync/bin to PATH manually.'
    fi
    export PATH="$PATH:$HOME/.rulesync/bin"
}
