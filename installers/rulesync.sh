#!/usr/bin/env bash
# Rulesync - https://github.com/dyoshikawa/rulesync
# Standalone CLI only. Never initialize or generate agent configuration.
rulesync_exe="$(rulesync_binary || true)"
if [[ -n "$rulesync_exe" ]]; then
    "$rulesync_exe" --version || { die 'Existing Rulesync failed verification.'; return 1; }
    log "Preserving existing Rulesync: $rulesync_exe"
else
    if binary_destination_exists "$HOME/.rulesync/bin/rulesync"; then
        die 'Refusing to overwrite an existing Rulesync path.'; return 1
    fi
    install_rulesync_release || return 1
    rulesync_exe="$HOME/.rulesync/bin/rulesync"
fi
if [[ "$rulesync_exe" == "$HOME/.rulesync/bin/rulesync" ]]; then
    configure_rulesync_path || return 1
fi
log 'Rulesync ready; run rulesync explicitly to manage agent configuration.'
