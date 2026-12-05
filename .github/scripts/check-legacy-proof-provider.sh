#!/usr/bin/env bash
set -euo pipefail
config=${1:-opencode.json}
if ! model_ref=$(jq -er '.default_agent as $agent | .agent[$agent].model | select(type == "string" and test("^[^/]+/.+$"))' "$config" 2>/dev/null); then
  echo "Legacy proof configuration has no explicit agent provider/model." >&2
  exit 1
fi
provider=${model_ref%%/*}
model=${model_ref#*/}
if ! state=$(curl -fs --connect-timeout 2 --max-time 60 --get --data-urlencode "directory=$PWD" "$OPENCODE_BASE_URL/provider" | jq -er --arg provider "$provider" --arg model "$model" '
  if (.connected | type) != "array" or (.all | type) != "array" then error("invalid provider catalog")
  elif (.connected | index($provider)) == null then "provider-not-connected"
  elif any(.all[]; .id == $provider and (.models | type) == "object" and (.models | has($model))) then "available"
  else "model-not-available" end
' 2>/dev/null); then
  echo "Legacy proof server provider catalog unavailable or invalid." >&2
  exit 1
fi
case "$state" in
  available) printf 'Legacy proof model %s is available on a connected provider.\n' "$model_ref" ;;
  provider-not-connected) printf 'Legacy proof provider %s is not connected.\n' "$provider" >&2; exit 1 ;;
  model-not-available) printf 'Legacy proof model %s is unavailable on the connected provider.\n' "$model_ref" >&2; exit 1 ;;
  *) echo 'Unexpected legacy proof provider state.' >&2; exit 1 ;;
esac
