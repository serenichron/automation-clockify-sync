#!/usr/bin/env bash
# Run from the repository root so Python resolves the canonical scripts package.
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.."
for arg in "$@"; do
    if [[ "$arg" == --dry-run || "$arg" == --help || "$arg" == -h ]]; then
        exec python3 -m scripts.timesheet_check.daily_check "$@"
    fi
done

set -a
for name in clockify-review-cycle clockify-review-cycle-override slack-timesheet-check timesheet-alert; do
    config="$HOME/.config/serenichron/$name.env"
    if [[ -r "$config" ]]; then
        source "$config"
    fi
done
set +a
exec python3 -m scripts.timesheet_check.daily_check "$@"
