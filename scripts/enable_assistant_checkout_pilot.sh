#!/usr/bin/env bash
# One-time, fail-closed activation on the existing production flight-bot host.
set -euo pipefail

app=/opt/flight_bot
cd "$app"
test "$(id -u)" = 0
test -n "${PILOT_MANIFEST_B64:-}"
printf '%s' "$PILOT_MANIFEST_B64" | base64 --decode | sha256sum --check --strict --status
bot_unit=flight-bot.service

mapfile -t active < <(
    while IFS= read -r unit; do
        if systemctl show "$unit" -p ExecStart --value | grep -q 'bot\.passenger_web'; then
            printf '%s\n' "$unit"
        fi
    done < <(systemctl list-units --type=service --state=running --no-legend --plain | awk '{print $1}')
)
test "${#active[@]}" -eq 1
profile_unit=${active[0]}
[[ "$profile_unit" =~ ^[A-Za-z0-9._@-]+\.service$ && "$profile_unit" != "$bot_unit" ]]
systemctl is-active --quiet "$bot_unit"
systemctl is-active --quiet "$profile_unit"
curl -fsS --noproxy '*' --max-time 5 http://127.0.0.1:8790/health >/dev/null

# Query the same bot identity, without echoing the bot token or API exception/URL.
username=$(venv/bin/python - 2>/dev/null <<'PY'
import json
import urllib.request
from bot.config import BOT_TOKEN

try:
    with urllib.request.urlopen(f"https://api.telegram.org/bot{BOT_TOKEN}/getMe", timeout=10) as response:
        body = json.load(response)
    name = body["result"]["username"]
    if body.get("ok") is not True or name.casefold() != "a_ticketbot":
        raise ValueError()
    print(name)
except Exception:
    raise SystemExit(1) from None
PY
) || { echo "Bot identity could not be verified; nothing changed."; exit 1; }
[[ "$username" =~ ^[A-Za-z][A-Za-z0-9_]{4,31}$ ]]

paths=()
added=()
for unit in "$bot_unit" "$profile_unit"; do
    dest="/etc/systemd/system/$unit.d/60-assistant-checkout-pilot.conf"
    paths+=("$dest")
    if [ -e "$dest" ]; then
        printf '[Service]\nEnvironment="ASSISTANT_PAIR_BOT_USERNAME=%s"\n' "$username" | cmp -s - "$dest" ||
            { echo "Existing pilot override differs; nothing changed."; exit 1; }
    fi
done

staging=""
rollback() {
    local rc=$?
    trap - EXIT
    if [ -n "$staging" ]; then rm -f -- "$staging"; fi
    if [ "$rc" -ne 0 ] && [ "${#added[@]}" -gt 0 ]; then
        echo "Verification failed; rolling back newly added pilot overrides."
        rm -f -- "${added[@]}"
        systemctl daemon-reload || true
        systemctl restart "$profile_unit" "$bot_unit" || true
    fi
    exit "$rc"
}
trap rollback EXIT

for dest in "${paths[@]}"; do
    if [ ! -e "$dest" ]; then
        mkdir -p -- "$(dirname "$dest")"
        staging=$(mktemp "$(dirname "$dest")/.assistant-checkout-pilot.XXXXXX")
        printf '[Service]\nEnvironment="ASSISTANT_PAIR_BOT_USERNAME=%s"\n' "$username" > "$staging"
        chmod 0644 "$staging"
        mv -- "$staging" "$dest"
        staging=""
        added+=("$dest")
    fi
done
if [ "${#added[@]}" -gt 0 ]; then
    systemctl daemon-reload
    systemctl restart "$profile_unit" "$bot_unit"
fi

for _ in {1..20}; do
    if systemctl is-active --quiet "$profile_unit" && systemctl is-active --quiet "$bot_unit" &&
       curl -fsS --noproxy '*' --max-time 3 http://127.0.0.1:8790/health >/dev/null &&
       curl -fsS --noproxy '*' --max-time 4 http://127.0.0.1:8790/assistant | cmp -s - bot/templates/assistant_pairing.html; then
        echo "Admin-only assistant checkout page and legacy health are active."
        exit 0
    fi
    sleep 2
done
exit 1
