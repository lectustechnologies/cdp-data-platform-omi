#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "$APP_DIR"

API_BASE_URL="${OMI_UAT_API_BASE_URL:-http://184.196.74.25:8000/}"
[[ "$API_BASE_URL" != */ ]] && API_BASE_URL="${API_BASE_URL}/"
TARGET_PLATFORMS="${OMI_ANDROID_TARGET_PLATFORMS:-android-arm64}"
GOOGLE_SERVICES_FILE="android/app/src/dev/google-services.json"

if [[ ! -f "$GOOGLE_SERVICES_FILE" ]]; then
  echo "ERROR: missing $GOOGLE_SERVICES_FILE (for package cdp.android.app.dev)." >&2
  exit 1
fi

FIREBASE_EXPORTS="$(python3 - "$GOOGLE_SERVICES_FILE" <<'PY'
import json
import shlex
import sys
from pathlib import Path

data = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
project_info = data.get("project_info") or {}
project_id = (project_info.get("project_id") or "").strip()
if not project_id or project_id == "demo-omi-local":
    raise SystemExit("ERROR: android/app/src/dev/google-services.json still points to demo-omi-local.")

target_pkg = "cdp.android.app.dev"
client = None
for entry in data.get("client") or []:
    pkg = ((entry.get("client_info") or {}).get("android_client_info") or {}).get("package_name")
    if pkg == target_pkg:
        client = entry
        break
if client is None:
    raise SystemExit(f"ERROR: {sys.argv[1]} does not contain an Android client for package {target_pkg}.")

oauth_types = {o.get("client_type") for o in (client.get("oauth_client") or [])}
if 1 not in oauth_types:
    print(
        "WARNING: google-services.json has no Android OAuth client (client_type=1). "
        "Add your keystore SHA-1 fingerprint in Firebase Console and re-download google-services.json for Google Sign-In.",
        file=sys.stderr,
    )

app_id = ((client.get("client_info") or {}).get("mobilesdk_app_id") or "").strip()
api_keys = client.get("api_key") or []
api_key = ((api_keys[0] if api_keys else {}).get("current_key") or "").strip()
sender_id = str(project_info.get("project_number") or "").strip()
storage_bucket = str(project_info.get("storage_bucket") or "").strip()

for name, val in (
    ("project_id", project_id),
    ("mobilesdk_app_id", app_id),
    ("current_key", api_key),
    ("project_number", sender_id),
):
    if not val:
        raise SystemExit(f"ERROR: missing {name} in {sys.argv[1]}.")

for k, v in (
    ("OMI_FIREBASE_PROJECT_ID", project_id),
    ("OMI_FIREBASE_APP_ID", app_id),
    ("OMI_FIREBASE_API_KEY", api_key),
    ("OMI_FIREBASE_MESSAGING_SENDER_ID", sender_id),
    ("OMI_FIREBASE_STORAGE_BUCKET", storage_bucket),
):
    print(f"{k}={shlex.quote(v)}")
PY
)"
eval "$FIREBASE_EXPORTS"

if [[ ! -f android/key.properties ]]; then
  echo "WARNING: android/key.properties not found; copying prebuilt debug keystore config for UAT." >&2
  cp setup/prebuilt/key.properties android/key.properties
fi

# Keep local firebase option imports compilable; uat reads OMI_FIREBASE_* dart-defines.
if [[ ! -f lib/firebase_options_dev.dart ]]; then
  cp lib/firebase_options_local.dart lib/firebase_options_dev.dart
fi
if [[ ! -f lib/firebase_options_prod.dart ]]; then
  cp lib/firebase_options_local.dart lib/firebase_options_prod.dart
fi

# Keep API_BASE_URL empty in .dev.env for hermetic tests; Env.apiBaseUrl prefers --dart-define=OMI_API_BASE_URL.
# Use native Google Sign-In (USE_WEB_AUTH=false) so raw-IP UAT backends do not need an OAuth callback domain.
{
  echo "API_BASE_URL="
  echo "USE_WEB_AUTH=false"
  echo "USE_AUTH_CUSTOM_TOKEN=false"
  echo "POSTHOG_API_KEY=${OMI_POSTHOG_API_KEY:-}"
} > .dev.env
touch .env

flutter pub get
dart run build_runner build --delete-conflicting-outputs
flutter gen-l10n

PROVENANCE_DEFINES=()
if [[ -x scripts/build_provenance_dart_defines.sh ]]; then
  while IFS= read -r line; do
    [[ -n "$line" ]] && PROVENANCE_DEFINES+=("$line")
  done < <(scripts/build_provenance_dart_defines.sh)
fi

flutter build apk \
  --release \
  --flavor dev \
  --target-platform "$TARGET_PLATFORMS" \
  "--dart-define=OMI_APP_PROFILE=uat" \
  "--dart-define=OMI_API_BASE_URL=${API_BASE_URL}" \
  "--dart-define=OMI_FIREBASE_PROJECT_ID=${OMI_FIREBASE_PROJECT_ID}" \
  "--dart-define=OMI_FIREBASE_APP_ID=${OMI_FIREBASE_APP_ID}" \
  "--dart-define=OMI_FIREBASE_API_KEY=${OMI_FIREBASE_API_KEY}" \
  "--dart-define=OMI_FIREBASE_MESSAGING_SENDER_ID=${OMI_FIREBASE_MESSAGING_SENDER_ID}" \
  "--dart-define=OMI_FIREBASE_STORAGE_BUCKET=${OMI_FIREBASE_STORAGE_BUCKET}" \
  "${PROVENANCE_DEFINES[@]}"
