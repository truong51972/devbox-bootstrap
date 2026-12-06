#!/usr/bin/env bash
set -Eeuo pipefail
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
source "$root/utils/operation-lock.sh"
devbox_acquire_lock
cd "$root"
exec "$1" -m tui.toolkit.installed_managers --uninstall "$2" "$3" "$4" "$5" "$6"
