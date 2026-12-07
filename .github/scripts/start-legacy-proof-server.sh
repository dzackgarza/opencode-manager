#!/usr/bin/env bash
set -euo pipefail
: "${OPENCODE_AUTH_JSON:?Missing required secret OPENCODE_AUTH_JSON for live OpenCode proofs}"
loopback_bypass=${no_proxy:-${NO_PROXY:-}}
loopback_bypass=${loopback_bypass:+$loopback_bypass,}127.0.0.1,localhost,::1
export NO_PROXY="$loopback_bypass" no_proxy="$loopback_bypass"
if [[ -n ${GITHUB_ENV:-} ]]; then
  printf 'NO_PROXY=%s\nno_proxy=%s\n' "$NO_PROXY" "$no_proxy" >> "$GITHUB_ENV"
fi
umask 077
proof_root=$(mktemp -d "$RUNNER_TEMP/opencode-proof.XXXXXXXX")
export OPENCODE_DB="$proof_root/proof.db"
export XDG_CONFIG_HOME="$proof_root/config"
export XDG_STATE_HOME="$proof_root/state"
export XDG_CACHE_HOME="$proof_root/cache"
export XDG_DATA_HOME="$proof_root/data"
export OPENCODE_DISABLE_AUTOUPDATE=true
mkdir -p "$XDG_CONFIG_HOME" "$XDG_STATE_HOME" "$XDG_CACHE_HOME" "$XDG_DATA_HOME/opencode"
mv "$RUNNER_TEMP/opencode-legacy-config" "$XDG_CONFIG_HOME/opencode"
printf '%s' "$OPENCODE_AUTH_JSON" > "$XDG_DATA_HOME/opencode/auth.json"
unset OPENCODE_AUTH_JSON
nohup "$RUNNER_TEMP/opencode-legacy/opencode" serve --hostname 127.0.0.1 --port 4097 > "$RUNNER_TEMP/opencode-serve.log" 2>&1 < /dev/null &
echo "$!" > "$RUNNER_TEMP/opencode-serve.pid"
deadline=$((SECONDS + 120))
while (( SECONDS < deadline )); do
  if curl -fsS --connect-timeout 2 --max-time 5 "$OPENCODE_BASE_URL/global/health" 2>/dev/null | jq -e '.healthy == true and .version == "1.18.18"' >/dev/null &&
     curl -fsS --connect-timeout 2 --max-time 5 -H 'Accept: application/json' "$OPENCODE_BASE_URL/session" 2>/dev/null | jq -e 'type == "array"' >/dev/null; then
    echo "OpenCode 1.18.18 health and session API are ready."
    exit 0
  fi
  sleep 1
done
echo "Timed out waiting for OpenCode 1.18.18 health and session API readiness." >&2
exit 1
