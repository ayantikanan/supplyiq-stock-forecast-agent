#!/usr/bin/env bash
# Redeploy the SupplyIQ UI (Cloud Run service adk-orchestrator) from your laptop.
# Use it after changing the UI or orchestrator code (ui/, agents/orchestrator/, agents/analyst/, shared/).
# The four A2A agents and the MCP tools server are left as they are; to redeploy
# everything, run deploy/deploy_multi.sh instead.
#
#   bash deploy/deploy_ui.sh          (Git Bash on Windows, or any bash)
#
# Needs: gcloud signed in (gcloud auth login) with deploy rights on the project.
set -euo pipefail
cd "$(dirname "$0")/.."                       # repo root (build context)

PROJECT="${PROJECT:-qi-ai-sbx}"
REGION="${REGION:-us-central1}"
SERVICE="${SERVICE:-adk-orchestrator}"
# Tag each build with the commit (plus "-dirty" for uncommitted changes) so every
# deploy is a distinct, traceable image; fall back to a timestamp outside git.
TAG="$(git rev-parse --short HEAD 2>/dev/null || date +%Y%m%d-%H%M%S)"
if git rev-parse --git-dir >/dev/null 2>&1 && [ -n "$(git status --porcelain 2>/dev/null)" ]; then
  TAG="${TAG}-dirty-$(date +%H%M%S)"
fi
IMAGE="${REGION}-docker.pkg.dev/${PROJECT}/qi-ai-cloudrun/adk-sop:${TAG}"

echo ">> [1/3] checking your gcloud sign-in"
if ! gcloud auth print-access-token >/dev/null 2>&1; then
  echo "   Not signed in, or the sign-in has expired. Run:  gcloud auth login   then run this script again."
  exit 1
fi
echo "   signed in as: $(gcloud config get-value account 2>/dev/null)"

echo ">> [2/3] building ${IMAGE} with Cloud Build (about 2-3 minutes)"
# we pack the upload ourselves (deploy/make_source.sh): gcloud's own packing crashes on
# Windows when antivirus locks its temporary archive
gcloud builds submit "$(bash deploy/make_source.sh)" --config deploy/cloudbuild.yaml --substitutions "_IMAGE=${IMAGE}" \
  --project "$PROJECT" --region "$REGION" --gcs-source-staging-dir "gs://${PROJECT}_${REGION}_cloudbuild/source" \
  | tail -1

echo ">> [3/3] deploying ${SERVICE} (keeps its existing settings and env vars)"
gcloud run deploy "$SERVICE" --image "$IMAGE" --region "$REGION" --project "$PROJECT" --quiet 2>&1 | tail -2

URL="$(gcloud run services describe "$SERVICE" --region "$REGION" --project "$PROJECT" --format='value(status.url)')"
echo ">> done. Open ${URL}  (Ctrl+F5 to skip the browser cache)"
echo "   Roll back: gcloud run revisions list --service ${SERVICE} --region ${REGION} --project ${PROJECT}"
echo "              gcloud run services update-traffic ${SERVICE} --to-revisions <REVISION>=100 --region ${REGION} --project ${PROJECT}"
