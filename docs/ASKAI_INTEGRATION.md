# Stock Forecast Agent: AskAI integration guide

The Stock Forecast Agent is SupplyIQ as one agent in AskAI. A user picks it from the agent list,
uploads the regional forecast files, says **build plan**, watches each step run, then asks questions
about the finished plan. It has the same session API as the other AskAI agents, plus one upload endpoint.

**Base URL:** `https://adk-orchestrator-hmgzme2hma-uc.a.run.app/askai` (this goes in AskAI's `agents.properties`).
**Auth (optional):** when the service has `ASKAI_API_KEY` set, send `Authorization: Bearer <key>` or `X-API-Key: <key>` on every call.

## The conversation

| User does | Agent replies (`content.metadata.kind`) |
| --- | --- |
| Opens a chat and says "Hi" (or "help", "what can you do") | `intro`: what it is, what it can do, which files to upload |
| Attaches files | `upload`: the files it accepted, any it rejected and why, what is still missing |
| Asks anything before a plan exists | `needs_files`: asks for the files and "build plan" |
| Says "build plan" | `step` × about 11 (each step `running`, then `done`), then `summary` |
| Asks about the plan | `answer` (Gemini, from the plan's own numbers; off-topic questions are declined) |
| "dashboard" / "files" / "summary" | `dashboard` / `files` / `answer` (direct, no AI) |

Other phrases: "build plan from stored data" plans without uploads; "use the latest plan" opens the newest
stored plan; "clear the uploads" removes uploaded files. Uploading new files and saying "build plan" again
makes a new version of the plan in the same chat.

**Files the agent accepts:** one file per region (Excel, CSV, TSV, JSON, ODS, XLS, Parquet or PDF tables; column
names may vary) and optionally the product master, recognised by "product master" in its file name. Up to
30 files of 25 MB each per chat. Regions not uploaded, and the product master if none is uploaded, come
from the latest stored data.

## Endpoints

| Method | Path | Body | Returns |
| --- | --- | --- | --- |
| POST | `/create_session` | `{"user_id"}` | `data.session` (use `data.session.id`) |
| GET | `/list_sessions/{user_id}` | | `data.sessions.sessions[]`, newest first, without events |
| GET | `/get_session/{user_id}/{session_id}` | | the session with all `events` and `state` |
| DELETE | `/delete_session/{user_id}/{session_id}` | | also deletes the chat's uploads |
| POST | `/query` | `{"user_id", "session_id", "message", "files"?}` | `data.ai_responses[]`, all at once |
| POST | `/query/stream` | same | Server-Sent Events, one per reply (below) |
| POST | `/upload/{user_id}/{session_id}` | multipart, field `files` (repeat per file) | `data.uploaded[]`, `data.problems[]`, `data.ai_responses[]` |
| DELETE | `/delete_upload/{user_id}/{session_id}/{filename}` | | removes one uploaded file |
| GET | `/list_artifacts/{user_id}/{session_id}` | | `data.artifacts[]` and `data.links[]` (the dashboard) |
| GET | `/get_artifact/{user_id}/{session_id}/{filename}` | | the file's bytes |
| GET | `/health` | | `{"status": "healthy"}` |

**Two ways to send files** (use either):
1. `POST /upload/...` as multipart when the user attaches files, then show `data.ai_responses[0]` in the chat.
2. Put them on the message: `"files": [{"filename": "Europe plan.csv", "content_base64": "<base64>"}]`.
   `message` may be empty when files are attached. Files and "build plan" can go in one message.

## Streaming events

Each SSE line is `data: <json>`. Types:

```json
{"type": "ai_response", "event_number": 3, "user_id": "...", "session_id": "...",
 "content": {"text": "✓ **Forecaster** — Forecast done: 11 SKUs, 177,049 consensus units ...",
             "author": "Stock Forecast Agent", "timestamp": 1765746000.1, "finish_reason": "STOP", "usage": {},
             "metadata": {"kind": "step", "step": "forecaster", "label": "Forecaster", "state": "done",
                          "index": 2, "total": 5, "run_id": "5100031dbe60", "via": "mcp"}}}
{"type": "complete", "content": "Stream completed - 13 AI response(s) received", "total_events": 13}
{"type": "error", "code": 429, "content": "Error 429: ..."}
```

`content.text` is Markdown and always readable on its own, so a UI that ignores `metadata` still works.
To show progress as a step list instead of separate messages, group replies with `metadata.kind == "step"`
by `metadata.step` and update the row on each new `state`:

| `step` | `label` | `index` |
| --- | --- | --- |
| `start` | Start | 0 |
| `data_steward` | Data Steward | 1 |
| `forecaster` | Forecaster | 2 |
| `stock_planner` | Stock Planner | 3 (runs in parallel with Cost) |
| `cost` | Cost | 4 |
| `workbook` | Summary and workbook | 5 (the longest step, about a minute: Gemini writes the summary) |

`state` is `running`, `done` or `error`. A full build takes about 1.5 minutes.

The last reply of a build has `metadata.kind == "summary"`:

```json
{"kind": "summary", "run_id": "5100031dbe60",
 "dashboard_url": "https://adk-orchestrator-hmgzme2hma-uc.a.run.app/dashboard/5100031dbe60",
 "artifacts": ["plan_summary.pdf", "consolidated_plan.xlsx", "consolidated_data.csv"]}
```

Show `dashboard_url` as a button or link that opens in a new tab (`target="_blank"`). It opens that plan's
dashboard on its own page, without the SupplyIQ menu. The same link is in the Markdown text and in
`list_artifacts` → `data.links`.

## Artifacts

`list_artifacts` returns:
- `plan_summary.pdf`: the plan summary report (the "summary document")
- `consolidated_plan.xlsx`: the full workbook, 14 sheets
- `consolidated_data.csv`: every region, product and month in one table
- `uploads/<file name>`: files uploaded since the last build (`kind: "upload"`, `role: "region"` or `"master"`)

The plan files appear once a plan is built. `get_artifact` returns them with the right content type.

## Errors and limits

- 404: unknown session or file. 422: a message with neither text nor files.
- 429: too many requests, with a `Retry-After` header. Questions: 20 a minute per user. A message that builds a plan also counts against the build limit (6 a minute per user).
- Errors during a stream come as `{"type": "error", "code", "content"}`, and `content` is safe to show.

## Try it

```bash
B=https://adk-orchestrator-hmgzme2hma-uc.a.run.app/askai
SID=$(curl -s -X POST $B/create_session -H 'Content-Type: application/json' -d '{"user_id":"john.smith"}' | jq -r .data.session.id)
curl -s -X POST $B/query -H 'Content-Type: application/json' -d "{\"user_id\":\"john.smith\",\"session_id\":\"$SID\",\"message\":\"Hi\"}" | jq -r '.data.ai_responses[0].text'
curl -s -X POST $B/upload/john.smith/$SID -F "files=@North America plan.xlsx" -F "files=@product master.csv" | jq .message
curl -N -X POST $B/query/stream -H 'Content-Type: application/json' -d "{\"user_id\":\"john.smith\",\"session_id\":\"$SID\",\"message\":\"build plan\"}"
```

OpenAPI for every endpoint: `https://adk-orchestrator-hmgzme2hma-uc.a.run.app/docs` (the `askai` section).
