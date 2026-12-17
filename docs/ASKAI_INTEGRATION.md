# Stock Forecasting Agent: AskAI integration guide

For the AskAI UI team. The Stock Forecasting Agent is one agent in AskAI's agent list. The user picks it, adds their
regional forecast files, says **build plan**, then gets a summary, a dashboard link and downloadable files, and asks
questions. All of it happens in the chat.

It uses the same session API as the other AskAI agents, plus file upload. Nothing existing was renamed; the new fields are additions.

| | |
|---|---|
| **Base URL (POC)** | `https://stock-agent-hmgzme2hma-uc.a.run.app/askai` (goes in AskAI's `agents.properties`). This is a proof of concept: use test data only. |
| **Base URL (production)** | Not set up yet. Production will have its own URL, API key, token secret and data, so keep all of these in settings, not in code. POC chats and plans don't move over. |
| **Base URL (local)** | `http://localhost:8080/askai` |
| **Agent name** | Stock Forecasting Agent |
| **Auth** | `Authorization: Bearer <key>` or `X-API-Key: <key>` on every call. We send you the key separately. Plus `X-User-Token: <jwt>` (section 1) |
| **Machine-readable** | `docs/askai_openapi.json` (OpenAPI 3), `docs/askai_postman_collection.json` (Postman) |
| **Working sample** | `ui/static/askai_demo/demo.js`: a small chat client that uses only these endpoints |

**Call the API from the AskAI backend, not from the browser.** The key and the token secret must not reach the browser.

## 1. What to build

### Users, agents and chats (required)

**Say who the user is.** Set `user_id` from the signed-in user, never from something the browser sends. Use one permanent id per
user and always write it the same way: `John@x.com` and `john@x.com` are two users with two separate histories.

**Prove it with a token.** Send a fresh JWT in `X-User-Token` on every call except `/` and `/health`:

| Claim | Value |
|---|---|
| `sub` | exactly the `user_id` of the call |
| `aud` | `stock-forecasting-agent` |
| `exp` | a few minutes from now, at most one hour |

Sign it with HS256 (HS384 and HS512 also work) and the secret we send you. Use the secret's text as the key, as it is: don't
hex-decode it. The secret is for this agent only; don't use it for another agent. On the POC the check is already on: a call
without a valid token gets 401.

**Keep agents apart.** For every chat, store the user, the agent and the `session_id`.

1. Send a chat's messages and files only to the agent the chat belongs to. A `session_id` means nothing to another agent.
2. When the user switches agent, open a chat of that agent: an earlier one, or a new `create_session`. Don't carry over messages or files.
3. Build "My chats" by asking each agent for its own list (`list_sessions`), and show the agent's name next to each chat.

**Session history is kept by the agent, so you don't need to store messages.**

- To show a chat, call `get_session` each time it is opened. It has every message, with fresh links. Show `events` in the order given.
- Continue a chat by sending its `session_id`. The agent itself remembers the earlier messages and the plan; don't repeat them in `message`.
- Create a session when the user starts a new chat, not on every page load. Hide chats with an empty `title`: nothing was said in them.
- A user's chats are found only under that `user_id`. For anyone else they answer 404.

### Showing replies

**Minimum (no UI change).** Show `content.text` as Markdown with clickable links that open in a new tab. This alone gives the
whole flow: the agent's text always contains the dashboard link, the download links and an upload link.

**Full experience.** Read `content.metadata` as well:

| Feature | Use |
|---|---|
| Attach button | `POST /upload`, then show `data.ai_responses[0]` |
| Answers that appear word by word, with the steps behind them | send `"stream_text": true` (section 5) |
| Build progress as one list | replies with `metadata.kind = "step"` (section 5) |
| Download cards | `metadata.attachments[]` |
| Buttons | `metadata.actions[]` |
| Quick replies | `metadata.suggestions[]`: show `label`, send `message` as the user's message |
| Welcome message when the agent is picked | `data.welcome` from `create_session` |
| Coming back to a chat while a plan is being built | `state.build` (section 6) |

## 2. Quick start

```bash
# on the POC, add to every call:  -H "X-User-Token: $USER_TOKEN"
B=http://localhost:8080/askai;  U=john.smith@example.com;  K="X-API-Key: $ASKAI_API_KEY"

# 1. start a chat
SID=$(curl -s -X POST $B/create_session -H "$K" -H 'Content-Type: application/json' -d "{\"user_id\":\"$U\"}" | jq -r .data.session.id)

# 2. add files (repeat -F per file)
curl -s -X POST "$B/upload/$U/$SID" -H "$K" -F "files=@Europe plan.csv" -F "files=@product master.csv" | jq -r '.data.ai_responses[0].text'

# 3. build the plan and watch each step (-N: don't buffer)
curl -N -X POST $B/query/stream -H "$K" -H 'Content-Type: application/json' \
     -d "{\"user_id\":\"$U\",\"session_id\":\"$SID\",\"message\":\"build plan\"}"

# 4. ask
curl -s -X POST $B/query -H "$K" -H 'Content-Type: application/json' \
     -d "{\"user_id\":\"$U\",\"session_id\":\"$SID\",\"message\":\"Which products may run out?\"}" | jq -r '.data.ai_responses[0].text'
```

Test files are in `data/demo_uploads/A_all_regions_mixed_formats`. All 7 together give 6 regions, 11 products,
**177,049 units** and **$5,046,997** revenue when the server runs with `PLANNING_MONTH=2026-11`.

**Planning month.** A plan starts in the current calendar month (UTC); earlier months are history. So without that setting the
same files give different totals each month (December 2026: 148,428 units), and after April 2027 they are refused because
every month in them is past. On the POC, which plans from the current month, check that totals are shown, not these exact figures.

## 3. Endpoints

| Method | Path | Purpose |
|---|---|---|
| POST | `/create_session` | start a chat |
| GET | `/list_sessions/{user_id}` | the user's chats ("My chats") |
| GET | `/get_session/{user_id}/{session_id}` | open a chat, or check a running build |
| DELETE | `/delete_session/{user_id}/{session_id}` | delete a chat and its uploads. Its plans can't be opened from a chat any more |
| POST | `/query/stream` | **send a message, stream the replies (use this one)** |
| POST | `/query` | send a message, get all replies at once |
| POST | `/upload/{user_id}/{session_id}` | add files |
| DELETE | `/delete_upload/{user_id}/{session_id}/{filename}` | remove a file that is waiting |
| GET | `/list_artifacts/{user_id}/{session_id}` | the chat's files and dashboard link |
| GET | `/get_artifact/{user_id}/{session_id}/{filename}` | download a file, server side |
| GET | `/` | name, description, example prompts, accepted file types (agent catalog) |
| GET | `/health` | `{"status": "healthy", "runner_initialized": true}` |

Opened by the user's browser from a link in a reply. **Use these links as they are; don't build them.** They need no key:

| Path | Purpose |
|---|---|
| `/files/{run_id}/{filename}?t=…` | download one of the plan's files |
| `/upload_page/{user_id}/{session_id}?t=…` | page to add files to the chat |
| `/templates/{name}` | the two Excel templates |
| `/dashboard/{run_id}?t=…` (on the host, not under `/askai`) | the plan's dashboard |

Except for `get_session`, `get_artifact`, `/query/stream`, `/` and `/health`, responses have the shape
`{"success": bool, "message": str, "data": {…}}`.

### POST /create_session
Request: `{"user_id": "john.smith@example.com"}`. `user_id`: 1 to 128 characters, letters, digits and `. _ @ -`.

```json
{"success": true, "message": "Session created for user john.smith@example.com",
 "data": {"user_id": "john.smith@example.com",
          "session": {"id": "2b3cc328e85545fb84ebcd46d3484b0b", "appName": "supplyiq", "userId": "john.smith@example.com",
                      "state": {"uploads": [], "run_id": null, "plans": []}, "events": [], "lastUpdateTime": 1797352211.44},
          "welcome": {"id": "8fd56b14", "text": "Hi! I'm the **Stock Forecasting Agent**. …", "author": "Stock Forecasting Agent",
                      "timestamp": 1797352211.44, "metadata": {"kind": "intro", "suggestions": [], "upload": {}}}}}
```
Keep `data.session.id`: it is the `session_id` of every other call. `data.welcome` is a ready reply to show first. It is not saved in the chat.

### GET /list_sessions/{user_id}
`data.sessions.sessions[]`, newest first, each with `id`, `title` (the user's first message, up to 80 characters; empty for a
chat with no messages), `lastUpdateTime` (epoch seconds), `state`, and an empty `events`.

### GET /get_session/{user_id}/{session_id}
The session itself (no `success`/`data` wrapper):

```json
{"id": "2b3c…", "appName": "supplyiq", "userId": "john.smith@example.com", "title": "build plan", "lastUpdateTime": 1797352241.8,
 "state": {"run_id": "68c7d7337608", "plans": ["68c7d7337608"], "uploads": [], "pending": null, "build": {"status": "done"}},
 "events": [
   {"id": "1f0a2b3c", "invocationId": "e-…", "author": "user", "timestamp": 1797352217.3,
    "content": {"role": "user", "parts": [{"text": "build plan"}]}},
   {"id": "3fe4a9dc", "invocationId": "e-…", "author": "Stock Forecasting Agent", "timestamp": 1797352239.7,
    "content": {"role": "model", "parts": [{"text": "**The plan is ready.** …"}]},
    "metadata": {"kind": "summary", "run_id": "68c7d7337608"}}]}
```
Events carry the same `metadata` as live replies, so one renderer works for both. Links are renewed on every read: show the
fresh response, don't cache old links.

### POST /query/stream and POST /query
```json
{"user_id": "john.smith@example.com", "session_id": "2b3c…", "message": "build plan",
 "files": [{"filename": "Europe plan.csv", "content_base64": "UmVnaW9uLFNLVSw…"}],
 "stream_text": true}
```
`stream_text` (default `false`, `/query/stream` only): send replies word by word and show what the agent is doing (section 5).
`message`: up to 8,000 characters. `files` is optional, an alternative to `/upload`; `message` may be empty when files are attached.

`/query` returns `data.ai_responses[]`, a list of replies (section 4), when everything is finished. For "build plan" that takes
one to two minutes, so set your timeout to at least 5 minutes or use `/query/stream` (section 5).

### POST /upload/{user_id}/{session_id}
`multipart/form-data`, field name **`files`**, repeated per file. Up to 30 files per chat, 25 MB each:
`.xlsx .xlsm .xls .csv .tsv .json .ods .parquet .pdf`. Each file is checked at once.

```json
{"success": true, "message": "7 file(s) uploaded",
 "data": {"uploaded": [{"id": "e65ff907", "original": "APAC plan.json", "role": "region", "regions": ["APAC"], "products": 7,
                        "rows": 462, "first": "2021-11", "last": "2027-04", "forecast_months": 6, "warnings": [], "size": 202183}],
          "problems": [], "uploads": [], "ai_responses": [{"text": "Got **7 files**. …", "metadata": {"kind": "upload"}}]}}
```
Show `data.ai_responses[0]` in the chat; it is already saved there. HTTP 200 with `success: false` means no file could be
used: the reply and `data.problems[]` say why. `data.uploads[]` lists every file now waiting in the chat.

### DELETE /delete_upload/{user_id}/{session_id}/{filename}
`filename` is the `original` name, URL-encoded. Only for files waiting for a build. Typing "remove Europe plan.csv" does the same.

### GET /list_artifacts and GET /get_artifact
`list_artifacts` returns `data.artifacts[]` (the current plan's files, each with `filename`, `title`, `description`, `format`,
`mime_type`, `url`, `expires_at`; then waiting uploads as `uploads/<name>`) and `data.links[]` with the dashboard.
`get_artifact` returns the bytes, for use on your server with the API key. In the browser use `url`.

### GET /
What to show in the agent catalog:

```json
{
 "message": "SupplyIQ Stock Forecasting Agent API (AskAI contract)",
 "app_name": "supplyiq",
 "agent": "Stock Forecasting Agent",
 "description": "Turns your regions' monthly demand forecasts into one checked supply plan: stock-out risks, what to reorder, freight, cost and margin, with a dashboard and downloadable files.",
 "example_prompts": [
  "What should I upload?",
  "build plan",
  "Which products may run out?",
  "…"
 ],
 "upload": {
  "accept": [
   ".csv",
   ".json",
   ".ods",
   "…"
  ],
  "max_mb": 25,
  "max_files": 30
 }
}
```

### Fields you can ignore
Responses also hold internal fields: `plan_log`, `built_at`, `finished_at`, `headline`, `ai_calls`, `via`, `note`, `skus`, `versions`,
`latest_version`, `deleted`. Don't depend on them; they can change.

## 4. A reply

```json
{"id": "3fe4a9dc", "text": "**The plan is ready.** …", "author": "Stock Forecasting Agent", "timestamp": 1797352239.74,
 "finish_reason": "STOP", "usage": {},
 "metadata": {
   "kind": "summary", "run_id": "68c7d7337608",
   "short_text": "**The plan is ready.** … (without the list of links)",
   "dashboard_url": "https://…/dashboard/68c7d7337608?t=1797957039.1544…",
   "actions": [{"type": "open_url", "label": "Open dashboard", "url": "https://…/dashboard/68c7d7337608?t=…"}],
   "attachments": [{"name": "plan_summary.pdf", "title": "Plan summary (PDF)", "description": "The report to read and share: …",
                    "format": "pdf", "mime_type": "application/pdf", "url": "https://…/askai/files/68c7d7337608/plan_summary.pdf?t=…",
                    "expires_at": "2026-12-22T16:30:39+00:00"}],
   "suggestions": [{"label": "Which products may run out?", "message": "Which products may run out?"}],
   "sources": {"regions": {"APAC": "upload", "Europe": "previous_plan", "MEA": "previous_plan"}, "master": "upload"}}}
```

`text` is Markdown: bold, bullet and numbered lists, links, inline code and tables. Every field in `metadata` except `kind` is optional.

| Field | What to do |
|---|---|
| `short_text` | If you draw `attachments` as cards, show this instead of `text`, so files aren't listed twice |
| `attachments[]` | Download links. `expires_at` is null for templates, which don't expire |
| `actions[]` | Only `open_url` today: a button that opens `url` in a new tab. Ignore types you don't know |
| `suggestions[]` | Quick replies. Show them on the latest reply only |
| `upload` | Present when files are welcome: `{url, accept[], max_mb, max_files}`. `url` is the upload page; the rest configures your attach button |

### Reply kinds

| `metadata.kind` | When | Extra fields |
|---|---|---|
| `intro` | "Hi", "help", "what can you do" | `upload`, `suggestions` |
| `upload_help` | "what should I upload?", "give me the template" | `upload`, `attachments` (templates) |
| `upload` | files added, removed or cleared | `uploaded[]`, `problems[]`, `files_ready`, `ready_to_build`, `replaced[]` |
| `needs_files` | something was asked that needs a plan, and there is none yet | `upload` |
| `confirm` | the agent asks before building, because the message was unclear | `suggestions` |
| `step` | build progress. **Stream and `/query` only, not saved** | `step`, `label`, `state`, `index`, `total` |
| `progress` | the finished step list. **Only in `get_session`** | `steps[]` |
| `building` | a message needs a plan that is still being built | `build` |
| `summary` | the plan is ready | all of the example above |
| `dashboard` | "open the dashboard" | `dashboard_url`, `actions` |
| `files` | "give me the files", "summary in Excel", "what is the summary document?" | `attachments`, `short_text` |
| `plans` | "show my plans" | `plans[]` |
| `answer` | the answer to a question | `activity[]` (the lookups made) |
| `error` | something failed; `text` is safe to show | `detail` on a failed build (for logs, don't show it) |

Treat an unknown kind as plain text.

## 5. Streaming

`/query/stream` answers with Server-Sent Events. `EventSource` can't send a POST, so read the response body (see `stream()` in
`demo.js`). Events are separated by a blank line; each has one `data: <json>` line. **Skip lines starting with `:`**: they are
keep-alives, sent every 15 seconds when nothing else happens. Turn off response buffering in any proxy in between.

```
data: {"type": "ai_response", "event_number": 3, "user_id": "…", "session_id": "…", "content": {…a reply…}}

: keep-alive

data: {"type": "complete", "content": "Stream completed - 12 AI response(s) received", "total_events": 12, …}
```

The last event is always `complete` or `error`:
`{"type": "error", "code": 503, "content": "Error 503: the AI service is temporarily unavailable. Please try again shortly."}`.

**Word by word (`"stream_text": true`).** Two more event types come before each reply, as in ChatGPT or Claude:

```
data: {"type": "activity", "reply_id": "3fe4a9dc", "id": "adk-…", "label": "Checking demand and supply: North America, Dec 2026", "state": "running", …}

data: {"type": "activity", "reply_id": "3fe4a9dc", "id": "adk-…", "label": "Checking demand and supply: North America, Dec 2026", "state": "done", …}

data: {"type": "text_delta", "reply_id": "3fe4a9dc", "delta": "**North America** plans", …}

data: {"type": "text_delta", "reply_id": "3fe4a9dc", "delta": " the most:", …}

data: {"type": "ai_response", "event_number": 1, "content": {"id": "3fe4a9dc", "text": "**North America** plans the most: …", "metadata": {…}}, …}
```

1. Show "Thinking…" until the first event.
2. `activity`: a lookup the agent is really making. Keep one row per `id` and update its `state`. Clear the text drawn so far:
   what the model wrote before a lookup was only a lead-in.
3. `text_delta`: append `delta` and draw the text again as Markdown. A link is never split across two deltas, but `**bold**` and tables can be.
4. `ai_response` with `content.id` = `reply_id`: **replace** the live text with this reply. It is the complete, saved version, with buttons and
   downloads. If `metadata.short_text` is present, that is the text that was streamed.
5. `error`: remove the live text and show the error.

Every reply is streamed this way except build steps, which have their own events. The lookups are saved as `metadata.activity[]` (`{label}`), so
they can also be shown when the chat is reopened. `create_session` and `/upload` are not streams: `typeOut()` in `demo.js` shows
how to give those replies the same look. Without `stream_text` none of these events are sent.

**Build steps.** A build sends a `start` reply, then `running` and `done` for each step. Show one list and update the row for `metadata.step`:

| `index` | `step` | `label` |
|---|---|---|
| 0 | `start` | Start (the text says where each region's data comes from) |
| 1 | `data_steward` | Data Steward |
| 2 | `forecaster` | Forecaster |
| 3 | `stock_planner` | Stock Planner (at the same time as Cost) |
| 4 | `cost` | Cost |
| 5 | `workbook` | Summary and workbook (usually the longest) |

`state` is `running`, `done` or `error`. The build ends with a `summary` reply, or an `error` reply, and then `complete`.

## 6. Leaving and coming back

**Closing the stream does not stop the work.** The agent finishes and saves its replies in the chat. So if the connection drops
before `complete`, don't send the message again: call `get_session`.

While a plan is being built, `get_session` has `state.build`:

```json
{"status": "running", "run_id": "68c7d7337608", "step": "forecaster", "started_at": 1797352217.3, "updated_at": 1797352219.0,
 "steps": [{"step": "data_steward", "label": "Data Steward", "state": "done", "text": "Intake done: …", "index": 1},
           {"step": "forecaster", "label": "Forecaster", "state": "running", "text": "…", "index": 2}]}
```
When a chat is opened with `status: "running"`, show the steps and call `get_session` every 3 to 5 seconds until it is `done` or
`error`; the summary is then in `events`. Only one plan is built at a time per chat.

**Upload page.** Files added there appear in the chat as an `upload` reply, but an open chat isn't told. Call `get_session` when the
browser tab gets the focus back.

## 7. What users can say

| They say | They get |
|---|---|
| "Hi" | what the agent does and what to upload |
| "What should I upload?", "give me the template" | the columns, formats and two Excel templates |
| "build plan", or "yes" after adding files | the plan |
| "use my latest plan" | in a new chat: continue with the newest plan from the user's other chats |
| "open the dashboard" | the dashboard link |
| "give me the summary in Excel", "pdf please", "csv" | that file |
| "What is the summary document?" | what it contains, with the link |
| "Which products may run out?", "What if demand rises 20%?", "What changed since the last plan?", "Were there problems in my files?" | an answer from this plan |
| "show my plans" | every plan in this chat |
| "remove Europe plan.csv", "clear the uploads" | files removed |

**Regions that aren't uploaded** come from the chat's earlier plan. The reply says so. A user can change one region by uploading
one file and saying "build plan". A plan never uses another user's data. (The code also has a "shared company data" option, which
is switched off; if it is ever switched on, `sources` can say `shared_data`.)

**Regions with only past months** are left out. The reply says so, and `metadata.sources.outdated[]` lists them (present only then).

**The plan's files:** `plan_summary.pdf` (the summary document, to read and share), `consolidated_plan.xlsx` (the full workbook),
`consolidated_data.csv`, `consolidated_data.json`, `consolidated_plan.ods`.

## 8. Errors and limits

Errors outside a stream are HTTP status codes with `{"detail": "…"}`.

| Code | Meaning | What to do |
|---|---|---|
| 400 | bad `user_id` | fix the call |
| 401 | missing or wrong key or user token; `detail` says which | check the key; make a new token |
| 403 | `user_id` is not the token's `sub` | fix the call |
| 403 | (links) the link expired or was changed | a page tells the user to ask for a new link |
| 503 | `detail` says no API key is configured | tell us |
| 404 | unknown chat, file or upload | start a new chat |
| 422 | neither message nor files, or a wrong body | fix the call |
| 429 | too many requests | wait `Retry-After` seconds |
| 500, 503, 504 | failure, or the AI service is busy | show `detail`, offer to try again |

Limits per user and minute: 20 messages, 6 builds, 30 upload calls. Dashboard, file and upload links work for 7 days.
**Anyone who has a link can open it until then**, so treat links as confidential.

## 9. Acceptance test

1. Pick the agent: the welcome message shows.
2. Ask "Which products run out in this plan?": it asks for files, and **no build starts**.
3. Attach the 7 test files: the reply lists 6 regions and the product master.
4. Say "yes": five steps, then the summary with **177,049 units** (with `PLANNING_MONTH=2026-11`, see section 2).
5. Open the dashboard and download each file.
6. Ask "Which region plans the most demand?": North America, 54,065 units (same setting).
   With `stream_text`, the lookups show first and the answer appears word by word.
7. Open another chat and come back: links, buttons and the step list are still there.
8. Attach only `1 LATAM tender update.csv` (folder `B_what_if_scenarios`) and say "build plan". Leave the chat while it builds and come back: the plan
   has all 6 regions, and the reply says the other five came from the earlier plan.
9. Ask "And how many units is that in December?" after step 6: the agent knows which region is meant.
10. Sign in as a second user: "My chats" is empty, "use my latest plan" says there is none, and the first user's `session_id` gives 404.
11. Switch to another agent and back: each agent shows only its own chats and files.
