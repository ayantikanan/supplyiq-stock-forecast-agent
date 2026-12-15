# SupplyIQ demo runbook

A 25-minute live demo of SupplyIQ: a monthly S&OP plan across regions, built by four AI agents on
Google Cloud, with statistical forecasts, reorder maths, freight choices and a planning assistant.

**App:** https://adk-orchestrator-hmgzme2hma-uc.a.run.app (project `qi-ai-sbx`, region `us-central1`)

---

## 1. Agenda (25 min)

| Min | Part | What the audience sees |
|---|---|---|
| 0–3 | The problem | Six regions send their plans in six formats; finance, supply and logistics each rework them by hand |
| 3–8 | One click, full plan | Run all agents: 4 agents, about 1 minute, **0 AI calls in the pipeline** |
| 8–13 | Dashboard | KPIs, TimesFM forecast range, reorder plan, freight "arrives in time?" |
| 13–17 | What-if | Sliders: +20% demand, 99% service level, +14 days lead time, answered in under a second |
| 17–21 | New data arrives | Upload a scenario: Recent runs shows the version and what changed |
| 21–25 | Assistant + Q&A | Ask in plain English; every number comes from the agents' tools |

## 2. Checklist (the day before, and 15 minutes before)

- [ ] `gcloud auth login --update-adc` works on the demo laptop (tokens expire).
- [ ] Warm the services 15 minutes before. Open the app, then the **Agents** page: **5/5 agents online**.
      Cold starts take 10–20 s each. For a big audience, set min instances to 1:
      `gcloud run services update adk-orchestrator --min-instances 1 --region us-central1` (repeat for
      `adk-data-steward`, `adk-forecaster`, `adk-stock-planner`, `adk-cost`; set back to 0 afterwards).
- [ ] Reset the data: upload all of `data/demo_uploads/A_all_regions_mixed_formats/` and run. Expected:
      6 regions, 11 products, 177,049 units, $5,046,997 revenue.
- [ ] All figures in this runbook need `PLANNING_MONTH=2026-11` on every service (deploy with
      `PLANNING_MONTH=2026-11 bash deploy/deploy_multi.sh`). Without it a plan starts in the current month.
- [ ] Run once more with **Run all agents** (this warms the TimesFM cache: the second run's forecast takes about 1 s instead of about 30 s).
- [ ] Have the demo files ready in a file explorer window: sets B, C, D, E under `data/demo_uploads/`.
- [ ] Browser zoom at 90%, notifications off, a second tab on the Dashboard as a fallback.

## 3. The demo, step by step

### Step 1: "Six regions, six formats" (Plan page)
Drop all 7 files from **A_all_regions_mixed_formats**: Excel, a European `;` CSV, JSON, ODS, TSV,
plus the product master as CSV. Point at the status line: each file was converted to Excel.

### Step 2: "One click, a full plan" (Plan page, about 60 s)
Click **Run all agents**. The timeline shows each agent with an **MCP** tag:
Data Steward → Forecaster → (Stock Planner ∥ Cost) → workbook.
- Say: *"The pipeline calls each agent's tool directly over MCP. No language model is involved, so
  there are 0 AI calls and the result is repeatable to the cent. The only Gemini call writes the
  executive summary."* The finish line shows **AI calls: 0 in the pipeline · 1 for the summary**.
- Fallback: if an agent's `/mcp` is unreachable, that step falls back to A2A by itself, and the tag shows **A2A**.

### Step 3: Dashboard
- **KPI row**: demand, revenue, net margin, coverage, planner adjustment, high-risk products.
- **Statistical forecast range · TimesFM**: the consensus plan against Google's TimesFM 3.0 forecast
  (BigQuery `AI.FORECAST`) with its P10–P90 range. The insight names any plan month outside the range.
  Filter Region = LATAM to show it follows the filters.
- **Forecast accuracy · backtest**: TimesFM error on the last 6 known months (median WAPE about 8%).
- **Reorder plan · next month**: safety stock from the forecast range (z × σ × √lead time), reorder
  point, order-up-to, **Order N now**, and the P90 stock-out date. Compare it with the master's fixed safety stock.
- **Freight**: land, sea or air per lane. **Suggested** = the cheapest mode that *arrives before stock
  runs short* (lead time + transit). Lanes that are late even by air come first, in red.

### Step 4: What-if (Dashboard, bottom)
Move **Demand** to 120%, then **Service level** to 99%, then **Lead-time change** to +14 days.
Each change answers in under a second: units, revenue, margin, high-risk products, products to
order now, units to order, safety stock, plus the products whose decision changes.
- Say: *"Nothing is saved and no AI is involved: it's the same supply, reorder and cost code the agents run."*
- **Reset** returns to the plan's own settings, and the numbers match the stored plan exactly.

### Step 5: "New data arrives" (Plan page)
Upload **D_more_scenarios/4 North America flu season.xlsx** (or set B or C) and run.
The finish line says what changed against the previous plan. **Recent runs** on the Plan page lists
every run with its version number (v20, v21 …) and that one-line *what changed*. For the detail
(new stock-out risk, earlier shortfall, freight mode switch, region added or removed, big volume
change), ask the Assistant "What changed since the last plan?"

### Step 6: "Any format, even ones we've never seen" (optional, 2 min)
Upload **E_more_formats**:
- `MEA plan (report).pdf`: a 7-page printed report; tables are read across pages (211 rows).
- `North America plan.parquet`: a data-lake export.
- `LATAM plan (Spanish headers).xlsx`: unknown headers (*Código de material, Pronóstico comercial …*).
  Gemini proposes a column mapping once, code checks it (headers exist, no duplicates, confidence),
  and it is remembered. The **Data** page shows "learned by Gemini … (1 AI call)". Upload it again: "0 AI calls".

The **Data** page's *Data quality* card lists, per file, rows loaded, rows set aside and why.

### Step 7: Assistant
Good questions:
- "What changed since the last plan?" (tool: `compare_plans`)
- "What if demand rises 20% and lead times grow two weeks?" (tool: `what_if`; nothing saved)
- "Which lanes should switch to air, and what does it cost?" (tool: `compare_freight_modes`)
- "Which products must we reorder now?" / "When does Respiclear Junior run out?"

## 4. Under the hood (one slide)

| Piece | Google Cloud |
|---|---|
| 4 agents (Data Steward, Forecaster, Stock Planner, Cost), each its own Cloud Run service | Cloud Run, ADK, A2A protocol + MCP (Streamable HTTP) |
| Pipeline: direct MCP tool calls, 0 tokens; A2A kept for one-agent runs and conversations | `agents/orchestrator/mcp_pipeline.py` |
| Statistical forecast + backtest | BigQuery `AI.FORECAST` (TimesFM 3.0), cached per series |
| Reorder maths, freight, what-if, what-changed | Plain Python, unit-tested (`tests/`, 127 tests) |
| Run history, plans, chats | BigQuery `qi-ai-sbx.supplyiq`, GCS run store |
| Narrative, Assistant, unknown layouts | Gemini 2.5 Flash on Vertex AI |
| Guards | Rate limits per caller; agents are private (Cloud Run IAM + ID tokens from the orchestrator) |

## 5. "Why not just ask ChatGPT?"

- **Numbers are computed, not generated.** Every figure comes from code the agents run; the LLM only
  writes words around the numbers and picks which tool to call.
- **Repeatable.** The same files give the same plan, row for row (a test checks this).
- **Auditable.** Each run keeps its inputs, the agents' outputs and a workbook; each run shows what changed against the one before.
- **Cheap.** 0 AI calls for the plan itself; one for the summary.
- **Your data stays in your project.** BigQuery, GCS and Vertex AI in `qi-ai-sbx`.

## 6. Caveats (say them before someone asks)

- Freight rates are an **indicative rate card**, not carrier quotes.
- TimesFM needs 12+ months of history per Region × product; newer series fall back to the team's baseline.
- The reorder plan covers the **next plan month** and uses on-hand stock from the product master.
- The demo data is synthetic (11 products, 6–12 regions).
- Rate limits are per Cloud Run instance (a guard against runaway clients, not a billing control).

## 7. Q&A crib

| Question | Answer |
|---|---|
| How long does a run take? | About 1 minute for 6 regions (TimesFM about 30 s cold, about 1 s cached) |
| What if an agent is down? | The step falls back from MCP to A2A; if both fail, the run reports which agent failed |
| Can it read our format? | xlsx, xls, ods, csv, tsv, json, parquet, PDF tables; unknown headers are learned once |
| How accurate is the forecast? | Backtest median WAPE about 8% on the demo data; shown per region on the Dashboard |
| Who can call the agents? | Only the orchestrator's service account (Cloud Run IAM + ID tokens) |
| Where is the data? | BigQuery dataset `supplyiq`, bucket `qi-ai-sbx-adk-sop-runs` |

## The same demo in chat (AskAI)

Start with `ASKAI_DEMO=on` and open `/askai-demo`. Pick **Stock Forecasting Agent**, then:

1. "What should I upload?": the columns, formats and two templates.
2. Attach the 7 files of set A: each is checked, then say "yes".
3. The five steps run, then the summary with the dashboard link and the files.
4. "What is the summary document?", "give me the summary in Excel".
5. Attach `1 LATAM tender update.csv` and say "build plan": the other five regions come from the plan in this chat.
   Units go from 177,049 to 178,633.

Questions need `gcloud auth application-default login` when running locally. If a link says it expired, ask for it again in the chat.

## 8. If something goes wrong

| Symptom | Do this |
|---|---|
| "Agents offline" right after opening | Cold start: wait 20 s and refresh the Agents page |
| A run is slow on the Forecaster | TimesFM is cold; it is cached for the next run |
| "Too many requests" | A rate limit; wait the seconds shown (limits: `RATE_RUN`, `RATE_ASK`, `RATE_WHATIF`) |
| Wrong numbers after practice runs | Re-upload set A (resets the 6 regions) |
| Live service broken | Roll back: `gcloud run services update-traffic adk-orchestrator --to-revisions <previous>=100 --region us-central1` |
