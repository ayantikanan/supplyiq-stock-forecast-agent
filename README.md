# SupplyIQ — S&OP consolidation with ADK agents, A2A and MCP

Regional forecast sheets in, one consolidated S&OP plan out — built as a fleet of
**Google ADK** agents (Gemini 2.5 Flash on Vertex AI) that talk over **A2A**. Each
agent is independent: its own Cloud Run service, with its own **MCP** tool server
inside its container. Every cost is in US dollars.

```
Browser ──► UI service (ui/ + agents/orchestrator + agents/analyst)
              │
              │  "Run consolidation": the orchestrator runs every agent by dependency
              │     Data Steward ─► Forecaster ─► ┌ Stock Planner ┐  (in parallel)
              │                                   └ Cost          ┘
              │  "Run" on one agent: the UI calls just that agent, no orchestrator
              │
              ├─A2A─► Data Steward   [ agent ─MCP (HTTP :9101)─► its own tool server ]
              ├─A2A─► Forecaster     [ agent ─MCP (HTTP :9102)─► its own tool server ]
              ├─A2A─► Stock Planner  [ agent ─MCP (HTTP :9103)─► its own tool server ]
              └─A2A─► Cost           [ agent ─MCP (HTTP :9104)─► its own tool server ]
                          all tools ──► engine/ (deterministic maths) ──► shared GCS run-store
```

### Running the agents

- **All at once.** *Run consolidation* hands the run to the orchestrator. It reads each
  agent's declared inputs (`NEEDS` in `agents/common.py`) and runs the agents in stages;
  agents in the same stage (Stock Planner and Cost) run in parallel.
- **The ones you choose.** Tick agents under *Choose agents* in the sidebar and click
  *Run selected*. One ticked agent is called directly over A2A (no orchestrator);
  several go to the orchestrator, which runs just those by dependency. The sidebar
  says what a selection still needs (e.g. "Cost needs Forecaster") before you run it.
- **One at a time.** Each agent row in the UI also has its own *Run* button. It calls only
  that agent, directly over A2A. An agent can run once the results it needs exist
  (Forecaster needs Data Steward; Stock Planner needs Forecaster; Cost needs Data
  Steward and Forecaster). When an earlier agent runs again, the agents that use its
  result are marked *out of date* until you run them; nothing re-runs by itself.
- The workbook and summary rebuild automatically once all four results are present
  and up to date. The expiry write-off (it needs both Stock Planner and Cost) is
  priced at that point.

## Folder layout

```
sop_forecast_adk/
├── agents/                         ADK agents — each folder is self-contained
│   ├── common.py                   fleet registry for the orchestrator + UI: names, ports, NEEDS/PRODUCES
│   ├── orchestrator/
│   │   ├── agent.py                builds stages from NEEDS: SequentialAgent / ParallelAgent of RemoteA2aAgent
│   │   ├── main.py                 orchestrator service = the UI/API app
│   │   └── agent_card.json         its A2A agent card (served at /.well-known/agent-card.json)
│   ├── analyst/
│   │   ├── agent.py                root_agent = planning-assistant LlmAgent
│   │   └── tools.py                its 2 function tools (plan data, demand vs supply)
│   └── remote_a2a/                 one self-contained package per remote agent
│       ├── data_steward/
│       │   ├── agent.py            the agent, spelled out: model, instructions, its MCP tool connection
│       │   ├── main.py             its A2A server (to_a2a + its agent card)
│       │   ├── agent_card.json     A2A agent card: name, skills, provider
│       │   └── tool.py             its tool intake_sheets (the work); `python -m …tool` = its own MCP server
│       ├── forecaster/             same 4 files — tool: forecast_consensus
│       ├── stock_planner/          same 4 files — tool: supply_risk
│       └── cost/                   same 4 files — tool: cost_plan
├── mcp_server/
│   └── server.py                   FastMCP "sop-tools": registers the 4 agents' tool.py — Streamable HTTP (/mcp) or stdio
├── engine/                         deterministic S&OP maths (no LLM arithmetic)
│   ├── intake.py  forecast.py  supply.py  cost.py  narrative.py
│   ├── workbook.py                 pipeline result + Excel workbook assembly
│   └── config.py  excel_writer.py  utils.py
├── shared/
│   ├── run_store.py                run data on local disk or GCS, keyed by run_id
│   └── reports.py                  summary, analyst context, demand/supply lookups, consolidated table
├── ui/
│   ├── app.py                      FastAPI: /consolidate_stream /ask_stream /summary /download /agents
│   └── static/                     index.html · app.js · styles.css · favicon.svg
├── data/                           input/ (regional sheets) · reference/ (product master) · extra/
├── deploy/
│   ├── Dockerfile                  one image; SERVICE_ROLE picks the service
│   ├── cloudbuild.yaml             Cloud Build (Dockerfile lives in deploy/)
│   ├── deploy_multi.sh             six Cloud Run services (recommended)
│   └── deploy_single.sh            everything in one service
├── scripts/                        demo-data generator, input-sheet upgrader, supply-city relabeller
├── serve.py                        container entry point (role switch / all-in-one)
├── demo.yaml                       step-by-step runbook
├── deployment.yaml                 step-by-step deployment guide (setup, CI/CD, manual, rollback)
└── .github/workflows/deployment-cicd.yaml
```

## The pieces

| Piece | What it is | Talks to |
|---|---|---|
| **Orchestrator** (`agents/orchestrator`) | Builds an ADK `SequentialAgent` of stages from the agents' dependencies; a stage with several agents is a `ParallelAgent` | the agents, over **A2A** |
| **Remote A2A agents** (`agents/remote_a2a/*`) | Gemini `LlmAgent`s, each its own Cloud Run service with a public agent card; each folder is self-contained: `agent.py` (model, instructions, tool connection), `tool.py` (the work, plus the agent's own MCP server over Streamable HTTP on its own port: 9101–9104), `main.py` (A2A server), `agent_card.json` | their own tool, over **MCP** |
| **Analyst** (`agents/analyst`) | Gemini `LlmAgent` chatbot with 2 tools (plan data, demand vs supply) | `shared/reports` (in-process tools) |
| **MCP tools server** (`mcp_server`) | FastMCP with all four tools, deployable as `adk-mcp-tools` (Streamable HTTP) for other MCP clients. The agents don't use it: each runs its own `tool.py` as its MCP server | `engine/` + GCS |
| **engine/** | Deterministic maths: consolidation, forecast, supply, cost, workbook | — |

Gemini decides *which* tool to call and writes narratives/answers; every number is
computed by `engine/`, so results are exact and repeatable.

## Services (deploy/deploy_multi.sh)

| Cloud Run service | `SERVICE_ROLE` | Code |
|---|---|---|
| `adk-orchestrator` | `orchestrator` | `agents/orchestrator/main.py` → `ui/app.py` |
| `adk-data-steward` | `data-steward` | `agents/remote_a2a/data_steward/main.py` |
| `adk-forecaster` | `forecaster` | `agents/remote_a2a/forecaster/main.py` |
| `adk-stock-planner` | `stock-planner` | `agents/remote_a2a/stock_planner/main.py` |
| `adk-cost` | `cost` | `agents/remote_a2a/cost/main.py` |
| `adk-mcp-tools` | `mcp` | `mcp_server/server.py` (`/mcp`); optional, the agents don't use it; private (Google ID token) |

## Run

```bash
# Cloud Run — six services (Gemini via the runtime service account, no API key)
bash deploy/deploy_multi.sh

# Local — everything in one process (needs: gcloud auth application-default login)
pip install -r requirements.txt
python serve.py          # agents on :8101-8104 (A2A), their MCP tool servers on :9101-9104 (HTTP), UI on :8080
```

## The AskAI chat agent

In production SupplyIQ is one agent in AskAI, the **Stock Forecasting Agent**: everything (upload, build,
dashboard, files, questions) happens in the chat. API guide for the UI team:
[docs/ASKAI_INTEGRATION.md](docs/ASKAI_INTEGRATION.md). Code: `ui/askai.py` (the agent), `ui/intents.py` (what a message
asks for), `shared/session_store.py`, `shared/links.py` (signed links), `shared/precheck.py` (upload checks).

Try it locally, with a look-alike of the AskAI chat at http://localhost:8080/askai-demo :

```powershell
$env:ASKAI_DEMO = "on"; .venv\Scripts\python.exe serve.py
```

A plan starts in the current month. For the demo figures in `data/demo_uploads` also set
`$env:PLANNING_MONTH = "2026-11"`.

Ports taken? Set `A2A_BASE_PORT=8201` and/or `PORT=8090`. Answers to questions need
`gcloud auth application-default login`; everything else works without it.

## Configuration

| Env var | Meaning |
|---|---|
| `SERVICE_ROLE` | which service this container runs (unset = all-in-one) |
| `RUN_STORE` | `gs://bucket` (multi-service) or a local path |
| `PUBLIC_URL` | an agent's own URL, advertised in its A2A agent card |
| `DATA_STEWARD_URL` … `COST_URL` | where the orchestrator finds each agent |
| `ADK_MODEL` | Gemini model (default `gemini-2.5-flash`) |
| `ASKAI_API_KEY` | key AskAI must send (unset = open on a laptop, every call refused on Cloud Run) |
| `ASKAI_USER_TOKEN_SECRET`, `ASKAI_USER_TOKEN_AUDIENCE` | when the secret is set, every call needs a signed `X-User-Token` (`shared/user_token.py`); audience default `stock-forecasting-agent` |
| `SHARED_DATA` | `on` lets plans use the newest data any user uploaded; default `off` (only the user's own files and the chat's earlier plan) |
| `LINK_SECRET`, `LINK_TTL_DAYS` | signs dashboard, file and upload links; days they work (default 7) |
| `PLANNING_MONTH` | first month of new plans, e.g. `2026-11`. Unset = the current month. Set it for demos only, and on every service |
| `CLASSIC_UI` | `off` hides the original web app and its endpoints (production); default `on` |
| `ASKAI_DEMO` | `on` serves the local reference chat at `/askai-demo` |
| `ASKAI_CORS_ORIGINS` | comma-separated origins, only if the AskAI page calls the API from the browser |
| `ASKAI_AGENT_NAME` | default `Stock Forecasting Agent` |
| `CHAT_LLM` | `off` turns off Gemini for routing and pre-plan answers |
| `A2A_BASE_PORT` | first of the four local agent ports (default 8101) |

## Notes
- Services are public for the demo (`--no-invoker-iam-check`). For production add Cloud
  Run IAM between services (ID tokens), sign-in on the UI, and Model Armor.
- BigQuery/TimesFM and the openFDA shortage feed live in the original `sop_forecast`
  project and are not wired into this build.

## Run history in BigQuery

Every run is also copied to BigQuery (dataset `qi-ai-sbx.supplyiq`, set by `BQ_DATASET`;
empty turns it off). Cloud Storage stays the working copy the agents use during a run;
BigQuery is the queryable history. Every row carries `run_id`. Re-running an agent
replaces that run's rows, and a BigQuery error never stops a run.

| Table | One row per | Written by |
|---|---|---|
| `runs` | run (files uploaded, time) | UI, on upload |
| `run_events` | agent step: running / done / error | UI, during a run |
| `product_master` | product in the uploaded master | UI, on upload |
| `demand` | region × product × month input row | Data Steward |
| `forecast`, `forecast_regional`, `forecast_fva` | consensus, regional forecast, accuracy check | Forecaster |
| `supply_projection`, `supply_risk` | month-by-month stock, risk per product | Stock Planner |
| `cost_lines`, `cost_by_sku`, `cost_totals` | cost and margin per product-month, per product, plan totals | Cost |
| `workbooks` | consolidated workbook built | UI, end of a run |
| `chat_messages` | planning-assistant message (`role` user / assistant, `content`) | UI |

`runs`, `run_events`, `workbooks` and `chat_messages` have fixed schemas with
REQUIRED/NULLABLE modes and descriptions; the result tables take their columns from
the agents' output. Code: `shared/bq_store.py`. `deploy/deploy_multi.sh` creates the
dataset and grants the runtime service account BigQuery Data Editor (dataset) and
Job User (project).

```sql
-- e.g. high-risk products across all runs
SELECT run_id, SKU, Product, Issues FROM `qi-ai-sbx.supplyiq.supply_risk`
WHERE Risk_Level = 'High' ORDER BY loaded_at DESC;
```

## Google Cloud services used

| Need | Google Cloud service | Where |
|---|---|---|
| Run the app and the 4 agents | Cloud Run (7 services, one image) | `deploy/deploy_multi.sh` |
| AI | Vertex AI, Gemini 2.5 Flash (service account, no keys) | `agents/*/agent.py`, `engine/narrative.py` |
| Working files of a run | Cloud Storage `gs://qi-ai-sbx-adk-sop-runs` | `shared/run_store.py` |
| Run history, queryable | BigQuery `qi-ai-sbx.supplyiq` (14 tables) | `shared/bq_store.py` |
| Logs | Cloud Logging (JSON with severity, `run_id`, `agent`) | `shared/cloud_log.py` |
| Build images | Cloud Build + Artifact Registry `qi-ai-cloudrun/adk-sop` | `deploy/cloudbuild.yaml` |
| CI/CD | Cloud Build pipeline (build + deploy all) | `deploy/cloudbuild-deploy.yaml` |

The app keeps no state in memory between requests: when a request names no run,
the newest run is looked up in BigQuery, so any Cloud Run instance can serve it.

Find one run's logs (Logs Explorer):
`resource.type="cloud_run_revision" jsonPayload.run_id="<RUN_ID>"`

### Deploy the AskAI agent
The Stock Forecasting Agent for AskAI runs as its own services (`stock-agent*`), with its own account, bucket and dataset:

```bash
USER_TOKEN=1 bash deploy/deploy_stock_agent.sh    # production: the AskAI API only, user token required
DEMO=1 bash deploy/deploy_stock_agent.sh          # separate public demo (stock-agent-demo): demo files only
```

The API key, the link secret and the user token secret are kept as they are on every redeploy. Add
`USE_SECRET_MANAGER=1` once to move them into Secret Manager (`stock-agent-askai-api-key`, `stock-agent-link-secret`,
`stock-agent-user-token-secret`) with the same values; later deploys keep using it. Doing so needs Secret Manager Admin
on the project.

Other teams keep secrets in the same project, so the deploy scripts only touch secrets they made themselves, which carry
the label `app=<service>` (see `deploy/secrets.sh`). If a secret with one of their names exists without that label, they
stop before deploying anything and leave it alone. They never delete a secret.

### CI/CD with Cloud Build
Deploy everything from Cloud Build (instead of GitHub Actions):
```bash
gcloud builds submit --config deploy/cloudbuild-deploy.yaml --region us-central1 .
```
To deploy on every push to `main`, connect the GitHub repo in Cloud Build
(Console → Cloud Build → Repositories) and create a trigger that uses
`deploy/cloudbuild-deploy.yaml` with `_TAG=$SHORT_SHA`. The trigger's service
account needs the roles listed at the top of that file.
