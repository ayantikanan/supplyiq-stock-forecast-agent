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
#   bash deploy/deploy_stock_agent.sh                  production: the AskAI API and signed links only
#   USER_TOKEN=1 bash deploy/deploy_stock_agent.sh     also require the signed user token (shared/user_token.py);
#                                                      later deploys keep it on
#   DEMO=1 bash deploy/deploy_stock_agent.sh           a separate PUBLIC demo (stock-agent-demo) with the web app and
#                                                      the test chat, no sign-in: demo files only
#   USE_SECRET_MANAGER=1 ...                           keep the API key and secrets in Secret Manager, not as plain
#                                                      env vars: the values running now move over unchanged, and
#                                                      later deploys keep using Secret Manager
#   NEW_KEY=1 ...                                      replace the API key
# (Git Bash on Windows, or any bash.) Needs rights to create a service account and grant project roles
# the first time; or have an administrator do that part and pass SA=<account>.
set -uo pipefail
cd "$(dirname "$0")/.."                       # repo root (build context)

PROJECT="${PROJECT:-qi-ai-sbx}"
REGION="${REGION:-us-central1}"
DEMO="${DEMO:-0}"
if [ "$DEMO" = "1" ]; then
  NAME="${NAME:-stock-agent-demo}"
  [ "$NAME" != "stock-agent" ] || { echo "DEMO=1 makes everything public, so it can't be used for stock-agent. Leave NAME out."; exit 1; }
  [ "${USER_TOKEN:-0}" != "1" ] || { echo "The demo chat sends no user token: use DEMO=1 or USER_TOKEN=1, not both."; exit 1; }
  PAGES="CLASSIC_UI=on,ASKAI_DEMO=on,HOME_PAGE=askai-demo"
else
  NAME="${NAME:-stock-agent}"
  PAGES="CLASSIC_UI=off,ASKAI_DEMO=off"
fi
# each deployment has its own account, bucket and dataset, named after it
SA="${SA:-${NAME}-run@${PROJECT}.iam.gserviceaccount.com}"
BUCKET="${BUCKET:-${PROJECT}-${NAME}-runs}"
BQ_DATASET="${BQ_DATASET:-${PROJECT}.${NAME//-/_}}"
MODEL="${MODEL:-gemini-2.5-flash}"
TAG="$(git rev-parse --short HEAD 2>/dev/null || date +%Y%m%d-%H%M%S)"
IMAGE="${IMAGE:-${REGION}-docker.pkg.dev/${PROJECT}/qi-ai-cloudrun/${NAME}:${TAG}}"
COMMON_ENV="GOOGLE_GENAI_USE_VERTEXAI=TRUE,GOOGLE_CLOUD_PROJECT=${PROJECT},GOOGLE_CLOUD_LOCATION=${REGION},GEMINI_PROJECT=${PROJECT},GEMINI_LOCATION=${REGION},ADK_MODEL=${MODEL},RUN_STORE=gs://${BUCKET},BQ_DATASET=${BQ_DATASET},BQ_LOCATION=${REGION}${PLANNING_MONTH:+,PLANNING_MONTH=${PLANNING_MONTH}}"   # PLANNING_MONTH: demos only; unset = the current month

retry(){ local n=$1 d=$2; shift 2; local i=1; while true; do "$@" && { echo "   [ok] $d"; return 0; }; [ $i -ge $n ] && { echo "   [FAIL] $d"; return 1; }; echo "   [retry $i/$n] $d"; sleep 6; i=$((i+1)); done; }
url(){ gcloud run services describe "$1" --region "$REGION" --project "$PROJECT" --format='value(status.url)' 2>/dev/null; }

echo ">> [0/5] sign-in, bucket and BigQuery dataset (new, separate from SupplyIQ)"
gcloud auth print-access-token >/dev/null 2>&1 || { echo "   Run: gcloud auth login   then run this again."; exit 1; }
# What runs now. Any other error than "not there yet" stops here: guessing could drop the key or the token check.
if ! NOW="$(gcloud run services describe "$NAME" --region "$REGION" --project "$PROJECT" --format=json 2>&1)"; then
  case "$NOW" in *"Cannot find service"*) NOW="{}";; *) echo "   Can't read the service $NAME: $NOW"; exit 1;; esac
fi
# cur NAME: an env var's value now ("secret" when it comes from Secret Manager, "" when not set)
cur(){ printf '%s' "$NOW" | python -c "
import json, sys
t = sys.stdin.read()
d = json.JSONDecoder().raw_decode(t[t.index('{'):])[0]      # gcloud may print notices around it
env = d['spec']['template']['spec']['containers'][0].get('env', []) if d else []
print(next((x.get('value') or ('secret' if x.get('valueFrom') else '') for x in env if x['name'] == '$1'), ''), end='')"; }
OLD_KEY="$(cur ASKAI_API_KEY)" && OLD_LINK="$(cur LINK_SECRET)" && OLD_TOKEN="$(cur ASKAI_USER_TOKEN_SECRET)" && OLD_HOME="$(cur HOME_PAGE)" \
  || { echo "   Can't read the settings of $NAME (is python installed?)"; exit 1; }
if ! gcloud iam service-accounts describe "$SA" --project "$PROJECT" >/dev/null 2>&1; then
  gcloud iam service-accounts create "${SA%%@*}" --project "$PROJECT" --display-name "${NAME} runtime" >/dev/null \
    || { echo "   Can't create $SA. Ask an administrator to create it, or pass SA=<an account>. Nothing was deployed."; exit 1; }
  sleep 15                                     # a new account takes a moment to be usable
fi
for role in roles/aiplatform.user roles/bigquery.jobUser; do      # Gemini; BigQuery jobs (its data access is per dataset, below)
  retry 5 "$role -> SA" gcloud projects add-iam-policy-binding "$PROJECT" --member "serviceAccount:${SA}" --role "$role" \
    --condition=None >/dev/null || { echo "   Can't grant $role to $SA. Ask an administrator. Nothing was deployed."; exit 1; }
done
gcloud storage buckets describe "gs://${BUCKET}" >/dev/null 2>&1 || \
  gcloud storage buckets create "gs://${BUCKET}" --project "$PROJECT" --location "$REGION" --uniform-bucket-level-access >/dev/null
retry 3 "bucket IAM -> SA" gcloud storage buckets add-iam-policy-binding "gs://${BUCKET}" \
  --member "serviceAccount:${SA}" --role roles/storage.objectAdmin >/dev/null || exit 1
bq --project_id="$PROJECT" --location="$REGION" show --dataset "${BQ_DATASET/./:}" >/dev/null 2>&1 || \
  bq --project_id="$PROJECT" --location="$REGION" mk --dataset --description "Stock Forecast Agent run history" "${BQ_DATASET/./:}" >/dev/null
retry 3 "BigQuery dataset -> SA" bq add-iam-policy-binding --member="serviceAccount:${SA}" \
  --role="roles/bigquery.dataEditor" "${BQ_DATASET/./:}" >/dev/null || exit 1

echo ">> [1/5] build ${IMAGE} (about 3 minutes)"
SRC="$(bash deploy/make_source.sh)"
retry 3 "cloud build" gcloud builds submit "$SRC" --config deploy/cloudbuild.yaml --substitutions "_IMAGE=${IMAGE}" \
  --project "$PROJECT" --region "$REGION" --gcs-source-staging-dir "gs://${PROJECT}_${REGION}_cloudbuild/source" >/dev/null || exit 1

COMMON=(--region "$REGION" --project "$PROJECT" --image "$IMAGE" --service-account "$SA"
        --port 8080 --memory 2Gi --cpu 2 --timeout 1800 --max-instances 3 --cpu-boost --quiet)
agent(){ retry 5 "deploy $1" gcloud run deploy "$1" "${COMMON[@]}" --invoker-iam-check --set-env-vars "$2" >/dev/null || exit 1
  retry 3 "invoker on $1 -> SA" gcloud run services add-iam-policy-binding "$1" --region "$REGION" --project "$PROJECT" \
    --member "serviceAccount:${SA}" --role roles/run.invoker --quiet >/dev/null || exit 1; }

echo ">> [2/5] the 4 private agents"
for r in data-steward forecaster stock-planner cost; do agent "${NAME}-${r}" "${COMMON_ENV},SERVICE_ROLE=${r}"; done
DS=$(url ${NAME}-data-steward); FC=$(url ${NAME}-forecaster); SP=$(url ${NAME}-stock-planner); CO=$(url ${NAME}-cost)

echo ">> [3/5] give each agent its own URL (A2A agent card)"
agent "${NAME}-data-steward"  "${COMMON_ENV},SERVICE_ROLE=data-steward,PUBLIC_URL=${DS}"
agent "${NAME}-forecaster"    "${COMMON_ENV},SERVICE_ROLE=forecaster,PUBLIC_URL=${FC}"
agent "${NAME}-stock-planner" "${COMMON_ENV},SERVICE_ROLE=stock-planner,PUBLIC_URL=${SP}"
agent "${NAME}-cost"          "${COMMON_ENV},SERVICE_ROLE=cost,PUBLIC_URL=${CO}"

echo ">> [4/5] ${NAME}: the AskAI agent API and dashboard links, wired to its agents"
# ASKAI_API_KEY: the key AskAI sends. LINK_SECRET: signs dashboard and file links. ASKAI_USER_TOKEN_SECRET: signs
# user tokens (USER_TOKEN=1). Kept the same across redeploys. Plain env vars by default; USE_SECRET_MANAGER=1 keeps them
# in Secret Manager instead (the deployer needs Secret Manager Admin on the project, or the secrets made beforehand).
[ "$OLD_KEY" = "secret" ] && USE_SECRET_MANAGER=1
USER_TOKEN="${USER_TOKEN:-0}"; [ -n "$OLD_TOKEN" ] && USER_TOKEN=1
NEW_KEY="${NEW_KEY:-0}"
if [ "$DEMO" != "1" ] && [ "$OLD_HOME" = "askai-demo" ]; then
  NEW_KEY=1; echo "   the service's home page gave out the API key until now: making a new one"
fi
random(){ python -c "import secrets; print(secrets.token_hex(32), end='')"; }
plain(){ [ "$1" = "secret" ] || printf '%s' "$1"; }          # a value running now as a plain env var, else ""
[ "$NEW_KEY" = "1" ] && OLD_KEY=""
KEY="${ASKAI_API_KEY:-$(plain "$OLD_KEY")}"; LINK="${LINK_SECRET:-$(plain "$OLD_LINK")}"
TOKEN="${ASKAI_USER_TOKEN_SECRET:-$(plain "$OLD_TOKEN")}"
if [ "${USE_SECRET_MANAGER:-0}" = "1" ]; then
  gcloud services enable secretmanager.googleapis.com --project "$PROJECT" >/dev/null \
    || { echo "   Can't turn on Secret Manager. Ask an administrator. Nothing was changed on ${NAME}."; exit 1; }
  # secret NAME VALUE: VALUE becomes the secret's latest version if it isn't already, so AskAI's key, its tokens and the
  # links already given out keep working. Without VALUE a new secret gets a random one and an existing one stays as it is.
  secret(){
    if gcloud secrets describe "$1" --project "$PROJECT" >/dev/null 2>&1; then
      if [ -n "$2" ] && [ "$2" != "$(gcloud secrets versions access latest --secret "$1" --project "$PROJECT" 2>/dev/null)" ]; then
        printf '%s' "$2" | gcloud secrets versions add "$1" --data-file=- --project "$PROJECT" --quiet >/dev/null \
          || { echo "   Can't update the secret $1. Nothing was changed on ${NAME}."; exit 1; }
      fi
    else
      { if [ -n "$2" ]; then printf '%s' "$2"; else random; fi; } | gcloud secrets create "$1" --data-file=- --project "$PROJECT" \
        --labels "app=${NAME}" --quiet >/dev/null \
        || { echo "   Can't create the secret $1 (needs Secret Manager Admin). Nothing was changed on ${NAME}."; exit 1; }
    fi
    retry 3 "secret $1 -> SA" gcloud secrets add-iam-policy-binding "$1" --project "$PROJECT" \
      --member "serviceAccount:${SA}" --role roles/secretmanager.secretAccessor --quiet >/dev/null || exit 1; }
  [ "$NEW_KEY" = "1" ] && KEY="$(random)"
  secret "${NAME}-askai-api-key" "$KEY"; secret "${NAME}-link-secret" "$LINK"
  REFS="ASKAI_API_KEY=${NAME}-askai-api-key:latest,LINK_SECRET=${NAME}-link-secret:latest"
  if [ "$USER_TOKEN" = "1" ]; then secret "${NAME}-user-token-secret" "$TOKEN"; REFS="${REFS},ASKAI_USER_TOKEN_SECRET=${NAME}-user-token-secret:latest"; fi
  KEYS=(--set-secrets "$REFS"); KEY_ENV=""
else
  KEYS=(); KEY_ENV=",ASKAI_API_KEY=${KEY:-$(random)},LINK_SECRET=${LINK:-$(random)}"
  [ "$USER_TOKEN" = "1" ] && KEY_ENV="${KEY_ENV},ASKAI_USER_TOKEN_SECRET=${TOKEN:-$(random)}"
fi
# CPU stays on between requests: a plan keeps building after the user closes the chat.
retry 5 "deploy ${NAME}" gcloud run deploy "$NAME" "${COMMON[@]}" --no-invoker-iam-check --no-cpu-throttling ${KEYS[@]+"${KEYS[@]}"} \
  --set-env-vars "${COMMON_ENV},SERVICE_ROLE=orchestrator,${PAGES},SHARED_DATA=${SHARED_DATA:-off}${KEY_ENV},DATA_STEWARD_URL=${DS},FORECASTER_URL=${FC},STOCK_PLANNER_URL=${SP},COST_URL=${CO}" >/dev/null || exit 1
APP=$(url "$NAME")

echo ">> [5/5] done"
echo "   AskAI base URL : ${APP}/askai"
echo "   run store      : gs://${BUCKET}    BigQuery: ${BQ_DATASET}    runs as: ${SA}"
echo "   key and secrets: $([ "${USE_SECRET_MANAGER:-0}" = "1" ] && echo "Secret Manager: ${NAME}-askai-api-key, ${NAME}-link-secret$([ "$USER_TOKEN" = "1" ] && echo ", ${NAME}-user-token-secret")" || echo "Cloud Run console > ${NAME} > Variables")"
if [ "$DEMO" = "1" ]; then
  echo "   PUBLIC DEMO    : ${APP} opens the test chat for anyone, and every plan in it is visible. Demo files only."
else
  echo "   user token     : $([ "$USER_TOKEN" = "1" ] && echo "required on every call" || echo "NOT checked, user_id is trusted as sent (turn on with USER_TOKEN=1)")"
  OLD_SA="sop-forecast-run@${PROJECT}.iam.gserviceaccount.com"
  if [ "$SA" != "$OLD_SA" ]; then
    echo "   Earlier versions ran as SupplyIQ's account. Once this one works, take that account's access away:"
    echo "     gcloud storage buckets remove-iam-policy-binding gs://${BUCKET} --member serviceAccount:${OLD_SA} --role roles/storage.objectAdmin"
    echo "     bq remove-iam-policy-binding --member=serviceAccount:${OLD_SA} --role=roles/bigquery.dataEditor ${BQ_DATASET/./:}"
    echo "     for s in data-steward forecaster stock-planner cost; do gcloud run services remove-iam-policy-binding ${NAME}-\$s --region ${REGION} --project ${PROJECT} --member serviceAccount:${OLD_SA} --role roles/run.invoker; done"
  fi
fi
