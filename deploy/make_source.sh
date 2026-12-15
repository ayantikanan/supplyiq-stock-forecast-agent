#!/usr/bin/env bash
# Pack exactly what the image needs into one .tgz and print its path, for
#   gcloud builds submit "$(bash deploy/make_source.sh)" --config deploy/cloudbuild.yaml ...
#
# Why: when gcloud packs the folder itself it writes a temporary archive and opens
# it again; on Windows, antivirus scanning that archive (it contains the demo
# .xlsx sheets) locks it and gcloud crashes with "WinError 32 ... file.tgz".
# Packing it ourselves avoids that, and also keeps the upload small.
#
# The demo sheets (data/input) are copied to a staging folder first. A sheet that is
# open in Excel may not be readable; set $DEMO_INPUT to a folder of the same
# sheets) when set, otherwise left out with a warning — the app's demo reads
# BigQuery first, the bundled sheets are only its fallback.
set -euo pipefail
cd "$(dirname "$0")/.."

out_dir="$(mktemp -d)"
out="$out_dir/source.tgz"
stage="$out_dir/stage/data/input"
mkdir -p "$stage"
for f in data/input/*.xlsx; do
  name="$(basename "$f")"
  if [ -n "${DEMO_INPUT:-}" ] && [ -f "$DEMO_INPUT/$name" ]; then
    cp "$DEMO_INPUT/$name" "$stage/$name"; echo "note: $name taken from $DEMO_INPUT" >&2
  elif ! cp "$f" "$stage/$name" 2>/dev/null; then
    echo "warning: $name is locked (open in Excel?) and was left out" >&2
  fi
done
tar --exclude='__pycache__' --exclude='*.pyc' -czf "$out" \
    requirements.txt serve.py agents engine mcp_server shared ui deploy data/reference \
    -C "$out_dir/stage" data/input

# gcloud on Windows needs a Windows path; elsewhere (Cloud Shell, Linux, Mac) use it as is
if command -v cygpath >/dev/null 2>&1; then cygpath -w "$out"; else echo "$out"; fi
