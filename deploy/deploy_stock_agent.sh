#!/usr/bin/env bash
# Deploy the Stock Forecast Agent as its OWN set of Cloud Run services, fully separate
# from SupplyIQ (adk-*): its own 4 private agents, its own GCS run store and its own
# BigQuery dataset. Nothing SupplyIQ uses is changed.
#
#   stock-agent                 chat API for AskAI (/askai/...), dashboard links, UI
#   stock-agent-data-steward    private, called by stock-agent with an ID token
#   stock-agent-forecaster      private
#   stock-agent-stock-planner   private
#   stock-agent-cost            private
#
#   bash deploy/deploy_stock_agent.sh        (Git Bash on Windows, or any bash)
set -uo pipefail
cd "$(dirname "$0")/.."                       # repo root (build context)

PROJECT="${PROJECT:-qi-ai-sbx}"
REGION="${REGION:-us-central1}"
NAME="${NAME:-stock-agent}"
SA="${SA:-sop-forecast-run@${PROJECT}.iam.gserviceaccount.com}"
BUCKET="${BUCKET:-${PROJECT}-stock-agent-runs}"
BQ_DATASET="${BQ_DATASET:-${PROJECT}.stock_agent}"
MODEL="${MODEL:-gemini-2.5-flash}"
TAG="$(git rev-parse --short HEAD 2>/dev/null || date +%Y%m%d-%H%M%S)"
IMAGE="${IMAGE:-${REGION}-docker.pkg.dev/${PROJECT}/qi-ai-cloudrun/${NAME}:${TAG}}"
COMMON_ENV="GOOGLE_GENAI_USE_VERTEXAI=TRUE,GOOGLE_CLOUD_PROJECT=${PROJECT},GOOGLE_CLOUD_LOCATION=${REGION},GEMINI_PROJECT=${PROJECT},GEMINI_LOCATION=${REGION},ADK_MODEL=${MODEL},RUN_STORE=gs://${BUCKET},BQ_DATASET=${BQ_DATASET},BQ_LOCATION=${REGION}${PLANNING_MONTH:+,PLANNING_MONTH=${PLANNING_MONTH}}"   # PLANNING_MONTH: demos only; unset = the current month

retry(){ local n=$1 d=$2; shift 2; local i=1; while true; do "$@" && { echo "   [ok] $d"; return 0; }; [ $i -ge $n ] && { echo "   [FAIL] $d"; return 1; }; echo "   [retry $i/$n] $d"; sleep 6; i=$((i+1)); done; }
url(){ gcloud run services describe "$1" --region "$REGION" --project "$PROJECT" --format='value(status.url)' 2>/dev/null; }

echo ">> [0/5] sign-in, bucket and BigQuery dataset (new, separate from SupplyIQ)"
gcloud auth print-access-token >/dev/null 2>&1 || { echo "   Run: gcloud auth login   then run this again."; exit 1; }
gcloud storage buckets describe "gs://${BUCKET}" >/dev/null 2>&1 || \
  gcloud storage buckets create "gs://${BUCKET}" --project "$PROJECT" --location "$REGION" --uniform-bucket-level-access >/dev/null
retry 3 "bucket IAM -> SA" gcloud storage buckets add-iam-policy-binding "gs://${BUCKET}" \
  --member "serviceAccount:${SA}" --role roles/storage.objectAdmin >/dev/null
bq --project_id="$PROJECT" --location="$REGION" show --dataset "${BQ_DATASET/./:}" >/dev/null 2>&1 || \
  bq --project_id="$PROJECT" --location="$REGION" mk --dataset --description "Stock Forecast Agent run history" "${BQ_DATASET/./:}" >/dev/null
retry 3 "BigQuery dataset -> SA" bq add-iam-policy-binding --member="serviceAccount:${SA}" \
  --role="roles/bigquery.dataEditor" "${BQ_DATASET/./:}" >/dev/null

echo ">> [1/5] build ${IMAGE} (about 3 minutes)"
SRC="$(bash deploy/make_source.sh)"
retry 3 "cloud build" gcloud builds submit "$SRC" --config deploy/cloudbuild.yaml --substitutions "_IMAGE=${IMAGE}" \
  --project "$PROJECT" --region "$REGION" --gcs-source-staging-dir "gs://${PROJECT}_${REGION}_cloudbuild/source" >/dev/null || exit 1

COMMON=(--region "$REGION" --project "$PROJECT" --image "$IMAGE" --service-account "$SA"
        --port 8080 --memory 2Gi --cpu 2 --timeout 1800 --max-instances 3 --cpu-boost --quiet)
agent(){ retry 5 "deploy $1" gcloud run deploy "$1" "${COMMON[@]}" --invoker-iam-check --set-env-vars "$2" >/dev/null
  retry 3 "invoker on $1 -> SA" gcloud run services add-iam-policy-binding "$1" --region "$REGION" --project "$PROJECT" \
    --member "serviceAccount:${SA}" --role roles/run.invoker --quiet >/dev/null; }

echo ">> [2/5] the 4 private agents"
for r in data-steward forecaster stock-planner cost; do agent "${NAME}-${r}" "${COMMON_ENV},SERVICE_ROLE=${r}"; done
DS=$(url ${NAME}-data-steward); FC=$(url ${NAME}-forecaster); SP=$(url ${NAME}-stock-planner); CO=$(url ${NAME}-cost)

echo ">> [3/5] give each agent its own URL (A2A agent card)"
agent "${NAME}-data-steward"  "${COMMON_ENV},SERVICE_ROLE=data-steward,PUBLIC_URL=${DS}"
agent "${NAME}-forecaster"    "${COMMON_ENV},SERVICE_ROLE=forecaster,PUBLIC_URL=${FC}"
agent "${NAME}-stock-planner" "${COMMON_ENV},SERVICE_ROLE=stock-planner,PUBLIC_URL=${SP}"
agent "${NAME}-cost"          "${COMMON_ENV},SERVICE_ROLE=cost,PUBLIC_URL=${CO}"

echo ">> [4/5] ${NAME}: the AskAI agent API and dashboard links, wired to its agents"
# The key AskAI sends (ASKAI_API_KEY) and the one that signs dashboard/file links (LINK_SECRET).
# USE_SECRET_MANAGER=1 keeps them in Secret Manager (needs secretmanager.secrets.create on the
# project); otherwise they are set as plain env vars, kept the same across redeploys.
if [ "${USE_SECRET_MANAGER:-0}" = "1" ]; then
  KEY_SECRET="${NAME}-askai-api-key"; LINK_SECRET_NAME="${NAME}-link-secret"
  gcloud services enable secretmanager.googleapis.com --project "$PROJECT" >/dev/null
  secret(){ gcloud secrets describe "$1" --project "$PROJECT" >/dev/null 2>&1 || \
      python -c "import secrets; print(secrets.token_hex(32), end='')" | gcloud secrets create "$1" --data-file=- --project "$PROJECT" --quiet >/dev/null
    retry 3 "secret $1 -> SA" gcloud secrets add-iam-policy-binding "$1" --project "$PROJECT" \
      --member "serviceAccount:${SA}" --role roles/secretmanager.secretAccessor --quiet >/dev/null; }
  secret "$KEY_SECRET"; secret "$LINK_SECRET_NAME"
  KEYS=(--set-secrets "ASKAI_API_KEY=${KEY_SECRET}:latest,LINK_SECRET=${LINK_SECRET_NAME}:latest"); KEY_ENV=""
else
  cur(){ gcloud run services describe "$NAME" --region "$REGION" --project "$PROJECT" --format=json 2>/dev/null | \
    python -c "import sys,json; e=json.load(sys.stdin)['spec']['template']['spec']['containers'][0].get('env',[]); print(next((x.get('value','') for x in e if x['name']=='$1'),''))" 2>/dev/null; }
  ASKAI_API_KEY="${ASKAI_API_KEY:-$(cur ASKAI_API_KEY)}"; LINK_SECRET="${LINK_SECRET:-$(cur LINK_SECRET)}"
  [ -n "$ASKAI_API_KEY" ] || ASKAI_API_KEY=$(python -c "import secrets; print(secrets.token_hex(24))")
  [ -n "$LINK_SECRET" ] || LINK_SECRET=$(python -c "import secrets; print(secrets.token_hex(32))")
  KEYS=(); KEY_ENV=",ASKAI_API_KEY=${ASKAI_API_KEY},LINK_SECRET=${LINK_SECRET}"
fi
# CPU stays on between requests: a plan keeps building after the user closes the chat.
# CLASSIC_UI=on keeps the web app; ASKAI_DEMO=on serves the AskAI-style chat at /askai-demo.
retry 5 "deploy ${NAME}" gcloud run deploy "$NAME" "${COMMON[@]}" --no-invoker-iam-check --no-cpu-throttling "${KEYS[@]}" \
  --set-env-vars "${COMMON_ENV},SERVICE_ROLE=orchestrator,CLASSIC_UI=${CLASSIC_UI:-on},ASKAI_DEMO=${ASKAI_DEMO:-on},HOME_PAGE=${HOME_PAGE:-askai-demo}${KEY_ENV},DATA_STEWARD_URL=${DS},FORECASTER_URL=${FC},STOCK_PLANNER_URL=${SP},COST_URL=${CO}" >/dev/null
APP=$(url "$NAME")

echo ">> [5/5] done"
echo "   AskAI base URL : ${APP}/askai"
echo "   chat page      : ${APP}/askai-demo?key=<ASKAI_API_KEY>"
echo "   run store      : gs://${BUCKET}    BigQuery: ${BQ_DATASET}"
