#!/usr/bin/env bash
# Deploy SupplyIQ as Cloud Run services from one image:
#   4 independent remote A2A agents · adk-orchestrator (UI) · adk-mcp-tools (optional)
# Each agent runs its own MCP tool server inside its own container, so no agent
# depends on another service. The orchestrator runs them by dependency
# (Data Steward -> Forecaster -> [Stock Planner || Cost]). They share a GCS
# run-store. Run from anywhere:   bash deploy/deploy_multi.sh
set -uo pipefail
cd "$(dirname "$0")/.."                       # repo root (build context)

PROJECT="${PROJECT:-qi-ai-sbx}"
REGION="${REGION:-us-central1}"
REPO="${REGION}-docker.pkg.dev/${PROJECT}/qi-ai-cloudrun"
IMAGE="${IMAGE:-${REPO}/adk-sop:latest}"   # the Cloud Build pipeline passes its own tag
SA="${SA:-sop-forecast-run@${PROJECT}.iam.gserviceaccount.com}"
BUCKET="${BUCKET:-${PROJECT}-adk-sop-runs}"
MODEL="${MODEL:-gemini-2.5-flash}"
BQ_DATASET="${BQ_DATASET:-${PROJECT}.supplyiq}"   # BigQuery copy of every run ("" turns it off)
COMMON_ENV="GOOGLE_GENAI_USE_VERTEXAI=TRUE,GOOGLE_CLOUD_PROJECT=${PROJECT},GOOGLE_CLOUD_LOCATION=${REGION},GEMINI_PROJECT=${PROJECT},GEMINI_LOCATION=${REGION},ADK_MODEL=${MODEL},RUN_STORE=gs://${BUCKET},BQ_DATASET=${BQ_DATASET},BQ_LOCATION=${REGION}${PLANNING_MONTH:+,PLANNING_MONTH=${PLANNING_MONTH}}"   # PLANNING_MONTH: demos only; unset = the current month

retry(){ local n=$1 d=$2; shift 2; local i=1; while true; do "$@" && { echo "   [ok] $d"; return 0; }; [ $i -ge $n ] && { echo "   [FAIL] $d"; return 1; }; echo "   [retry $i/$n] $d"; sleep 6; i=$((i+1)); done; }
url(){ gcloud run services describe "$1" --region "$REGION" --project "$PROJECT" --format='value(status.url)' 2>/dev/null; }

echo ">> [0/6] project, APIs, Artifact Registry repo, GCS bucket"
. deploy/secrets.sh                            # only ever touches secrets labelled app=adk-orchestrator
OWNER=adk-orchestrator
check_secrets "$OWNER" "${OWNER}-askai-api-key" "${OWNER}-link-secret" "${OWNER}-user-token-secret" \
  || { echo "   Nothing was deployed."; exit 1; }
gcloud config set project "$PROJECT" >/dev/null
gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com aiplatform.googleapis.com storage.googleapis.com >/dev/null
gcloud artifacts repositories describe qi-ai-cloudrun --location "$REGION" >/dev/null 2>&1 || \
  gcloud artifacts repositories create qi-ai-cloudrun --repository-format=docker --location "$REGION" --quiet >/dev/null 2>&1 || true
gcloud storage buckets describe "gs://${BUCKET}" >/dev/null 2>&1 || \
  gcloud storage buckets create "gs://${BUCKET}" --location "$REGION" --uniform-bucket-level-access >/dev/null
retry 3 "bucket IAM -> SA" gcloud storage buckets add-iam-policy-binding "gs://${BUCKET}" \
  --member "serviceAccount:${SA}" --role roles/storage.objectAdmin >/dev/null
if [ -n "$BQ_DATASET" ]; then
  # BigQuery dataset for the run history; the services write to it as ${SA}
  gcloud services enable bigquery.googleapis.com >/dev/null
  bq --location="$REGION" show --dataset "${BQ_DATASET/./:}" >/dev/null 2>&1 ||     bq --location="$REGION" mk --dataset --description "SupplyIQ run history (one row per record, keyed by run_id)" "${BQ_DATASET/./:}" >/dev/null
  retry 3 "BigQuery dataset -> SA (dataEditor)" bq add-iam-policy-binding     --member="serviceAccount:${SA}" --role="roles/bigquery.dataEditor" "${BQ_DATASET/./:}" >/dev/null
  retry 3 "BigQuery jobs -> SA (jobUser)" gcloud projects add-iam-policy-binding "$PROJECT"     --member "serviceAccount:${SA}" --role roles/bigquery.jobUser --condition=None >/dev/null
fi

if [ "${SKIP_BUILD:-0}" = "1" ]; then
  echo ">> [1/6] image already built by the Cloud Build pipeline: ${IMAGE}"
else
  echo ">> [1/6] build the image once (deploy/Dockerfile)"
  # we pack the upload ourselves (deploy/make_source.sh): gcloud's own packing crashes on
  # Windows when antivirus locks its temporary archive
  SRC="$(bash deploy/make_source.sh)"
  retry 3 "cloud build" gcloud builds submit "$SRC" --config deploy/cloudbuild.yaml --substitutions "_IMAGE=${IMAGE}" \
    --project "$PROJECT" --region "$REGION" --gcs-source-staging-dir "gs://${PROJECT}_${REGION}_cloudbuild/source" || exit 1
fi

COMMON=(--region "$REGION" --project "$PROJECT" --image "$IMAGE" --service-account "$SA"
        --port 8080 --memory 2Gi --cpu 2 --timeout 1800 --max-instances 3 --cpu-boost)
# PRIVATE_AGENTS=1: the 4 agents and the MCP tools server need a Google ID token (Cloud Run IAM); only ${SA}, which the
# orchestrator runs as, may call them (shared/auth.py adds the token). Default 1; PRIVATE_AGENTS=0 = public.
PRIVATE_AGENTS="${PRIVATE_AGENTS:-1}"
deploy(){ local svc=$1 env=$2 access=${3:---no-invoker-iam-check}
  retry 5 "deploy $svc" gcloud run deploy "$svc" "${COMMON[@]}" "$access" --set-env-vars "$env" --quiet >/dev/null; }
AGENT_ACCESS="--no-invoker-iam-check"; [ "$PRIVATE_AGENTS" = "1" ] && AGENT_ACCESS="--invoker-iam-check"
agent(){ deploy "$1" "$2" "$AGENT_ACCESS"
  if [ "$PRIVATE_AGENTS" = "1" ]; then
    retry 3 "invoker on $1 -> SA" gcloud run services add-iam-policy-binding "$1" --region "$REGION" --project "$PROJECT" \
      --member "serviceAccount:${SA}" --role roles/run.invoker --quiet >/dev/null
  fi; }

echo ">> [2/6] MCP tools server (optional: all four tools at /mcp for other MCP clients;"
echo "         the agents do not use it, each runs its own tool server)"
agent adk-mcp-tools "${COMMON_ENV},SERVICE_ROLE=mcp"      # private like the agents: its tools read and write any run
MCP=$(url adk-mcp-tools)

echo ">> [3/6] the 4 remote A2A agents (each with its own MCP tool server inside)"
agent  adk-data-steward  "${COMMON_ENV},SERVICE_ROLE=data-steward"
agent  adk-forecaster    "${COMMON_ENV},SERVICE_ROLE=forecaster"
agent  adk-stock-planner "${COMMON_ENV},SERVICE_ROLE=stock-planner"
agent  adk-cost          "${COMMON_ENV},SERVICE_ROLE=cost"
DS=$(url adk-data-steward); FC=$(url adk-forecaster); SP=$(url adk-stock-planner); CO=$(url adk-cost)

echo ">> [4/6] re-deploy each agent with its PUBLIC_URL (correct A2A agent card)"
agent  adk-data-steward  "${COMMON_ENV},SERVICE_ROLE=data-steward,PUBLIC_URL=${DS}"
agent  adk-forecaster    "${COMMON_ENV},SERVICE_ROLE=forecaster,PUBLIC_URL=${FC}"
agent  adk-stock-planner "${COMMON_ENV},SERVICE_ROLE=stock-planner,PUBLIC_URL=${SP}"
agent  adk-cost          "${COMMON_ENV},SERVICE_ROLE=cost,PUBLIC_URL=${CO}"

echo ">> [5/6] orchestrator: the AskAI agent API (and the web app when CLASSIC_UI=on), wired to the agents"
# Two secrets, created with random values the first time: the key AskAI sends, and the one that signs links. Named and
# labelled after this deployment (app=adk-orchestrator); deploy/secrets.sh never touches another team's secret.
gcloud services enable secretmanager.googleapis.com >/dev/null
put_secret "$OWNER" "${OWNER}-askai-api-key" "" "$SA" && put_secret "$OWNER" "${OWNER}-link-secret" "" "$SA" \
  || { echo "   adk-orchestrator was not deployed; the 4 agents were."; exit 1; }
SECRETS="ASKAI_API_KEY=${OWNER}-askai-api-key:latest,LINK_SECRET=${OWNER}-link-secret:latest"
# USER_TOKEN=1: also require a signed user token on every call (shared/user_token.py). Turn it on when the AskAI
# backend sends it. Once the secret exists, every later deploy keeps the check on, with or without USER_TOKEN=1.
TOKEN_STATE="OFF: user_id is trusted as sent (USER_TOKEN=1 turns the check on)"
if [ "${USER_TOKEN:-0}" = "1" ] || secret_is_mine "$OWNER" "${OWNER}-user-token-secret"; then
  put_secret "$OWNER" "${OWNER}-user-token-secret" "" "$SA" || { echo "   adk-orchestrator was not deployed; the 4 agents were."; exit 1; }
  SECRETS="${SECRETS},ASKAI_USER_TOKEN_SECRET=${OWNER}-user-token-secret:latest"
  TOKEN_STATE="required (secret: gcloud secrets versions access latest --secret ${OWNER}-user-token-secret --project $PROJECT)"
fi
# CPU stays on between requests: a plan keeps building after the user closes the chat
ORCH_EXTRA=(--set-secrets "$SECRETS" --no-cpu-throttling)
retry 5 "deploy adk-orchestrator" gcloud run deploy adk-orchestrator "${COMMON[@]}" --no-invoker-iam-check "${ORCH_EXTRA[@]}" \
  --set-env-vars "${COMMON_ENV},SERVICE_ROLE=orchestrator,CLASSIC_UI=${CLASSIC_UI:-off},SHARED_DATA=${SHARED_DATA:-off},DATA_STEWARD_URL=${DS},FORECASTER_URL=${FC},STOCK_PLANNER_URL=${SP},COST_URL=${CO}" --quiet >/dev/null
ORCH=$(url adk-orchestrator)

echo ">> [6/6] done"
echo "   mcp tools    : $MCP/mcp   (optional, for other MCP clients)"
echo "   data-steward : $DS"
echo "   forecaster   : $FC"
echo "   stock-planner: $SP"
echo "   cost         : $CO"
echo "   AskAI agent  : $ORCH/askai   (key: gcloud secrets versions access latest --secret ${OWNER}-askai-api-key --project $PROJECT)"
echo "   user token   : $TOKEN_STATE"
echo "   shared data  : ${SHARED_DATA:-off}   (on = plans may use the newest data any user uploaded)"
echo "   agents       : $([ "$PRIVATE_AGENTS" = "1" ] && echo "private (ID token from ${SA} required)" || echo "public")"
