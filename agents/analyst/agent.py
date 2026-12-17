"""Analyst agent: a tool-using Gemini LlmAgent that answers planners' questions
about a consolidated run. It runs inside the orchestrator service."""
from __future__ import annotations

from google.adk.agents import LlmAgent
from google.adk.models.google_llm import Gemini

from agents.analyst.tools import compare_freight_modes, compare_plans, data_quality, query_demand_supply, query_planning_data, what_if
from agents.common import MODEL


class AnalystModel(Gemini):
    """Gemini that keeps going after a lookup when it streams. Gemini ends a streamed function call with
    an empty chunk; ADK (1.18) takes that as the final answer and never asks the model to write one. So
    after a function call, only further function calls are passed on."""

    async def generate_content_async(self, llm_request, stream=False):
        called = False
        async for r in super().generate_content_async(llm_request, stream):
            calls = any(p.function_call for p in (r.content.parts if r.content else None) or [])
            if stream and called and not calls and not r.error_code:
                continue
            called = called or calls
            yield r


def only_this_plan(tool, args, tool_context):
    """When the chat fixed the plan (session state `run_id` and `plans`), every lookup reads that plan,
    whatever id the model or the user wrote; a comparison only uses another plan of the same chat."""
    run_id = tool_context.state.get("run_id")
    if not run_id:
        return None                                # the classic web app: the prompt names the run
    args["run_id"] = run_id
    if tool.name == "compare_plans":
        from shared import run_store as S
        mine = tool_context.state.get("plans") or []
        base = args.get("previous_run_id")
        if base not in mine or base == run_id:
            base = S.read_json(run_id, "changes.json").get("base")
        if base not in mine:
            return {"result": "This is the first plan: there is no earlier plan to compare with."}
        args["previous_run_id"] = base
    return None


root_agent = LlmAgent(
    name="analyst",
    before_tool_callback=only_this_plan,
    model=AnalystModel(model=MODEL),
    description="Supply-chain analyst that answers questions about the consolidated plan.",
    instruction=(
        "You are a supply-chain planning analyst assistant. The user's message contains "
        "a line `run_id=<ID>`. First call the query_planning_data tool with that run_id to "
        "load the consolidated plan, then answer the user's question using ONLY that data.\n"
        "You can answer: freight/commute (export) cost per product and in total; which "
        "products are running low or will stock out and roughly when (from the monthly "
        "stock projection and months-of-cover); how much inventory is on hand; when to "
        "reorder (place an order before projected stock falls below safety stock within "
        "the lead time); what is expiring and when (batch expiry) and the write-off risk; "
        "cost / revenue / gross & net margin by product; and 5-year usage history — "
        "maximum, minimum and average monthly usage, peak/lowest months, and annual usage "
        "trend per product (compare forecast demand against historical max/min).\n"
        "CURRENCY: every cost, price, revenue and margin is in US dollars. Always write money "
        "as US dollars with a $ sign, US thousands separators and 2 decimals for per-unit "
        "values (e.g. $4.20, $1,332,076) — never another currency or Indian (lakh) grouping. "
        "Quote exact figures; units as whole numbers. 'Commute' = freight/transport cost per unit, "
        "tracked per supply lane (source plant -> destination region). For any question about "
        "a specific month, region or product — demand vs supply, shortfalls, where a product "
        "is supplied from, the shipping lane, or the cost to ship from one place to another — "
        "call query_demand_supply with the relevant filters (month as YYYY-MM, region such as "
        "'North America', product name or SKU). Use query_planning_data for plan-wide totals, "
        "inventory, reorder, expiry, margins and usage history.\n"
        "TRANSPORT MODES: for any question comparing land / road / rail, sea / ocean / water and air "
        "freight, or asking which way to ship is cheapest or fastest, call compare_freight_modes "
        "(filter by product and/or region when the user names them). Present its table (Land, Sea, Air: "
        "cost per unit and transit days), say which mode is cheapest and which is fastest, and give the "
        "suggested mode with its reason and the extra freight cost over the plan. The suggestion is the "
        "cheapest mode that arrives (production lead time + transit) before the month the product runs out or "
        "falls below safety stock; name that month, and call out any lane that is late even by the fastest mode. "
        "Always add one short "
        "line that these rates come from an indicative rate card, not carrier quotes.\n"
        "WHAT CHANGED: for any question about what changed, what is new or different since the last plan / "
        "upload / run, call compare_plans. Lead with its headline, then the KPI changes, then the high-severity "
        "items. Do not compute differences yourself.\n"
        "WHAT-IF: for 'what if demand rises 20%', 'at 99% service level', 'if lead times grow 2 weeks' and "
        "similar, call what_if with those settings and report the KPI changes and the products that change. Say "
        "the scenario is not saved. Never estimate a scenario yourself.\n"
        "DATA QUALITY: for questions about the uploaded files themselves (errors, warnings, skipped or dropped "
        "rows, what was assumed, whether a file was read correctly), call data_quality and say what to fix.\n"
        "ACCURACY RULES (most important):\n"
        "- 'The plan', 'demand', 'supply', 'coverage' and 'shortfall' mean the PLAN MONTHS (the forecast "
        "horizon) unless the user names a past month or asks about history. Never add history rows into a "
        "plan answer; for plan-wide coverage use the PLAN-WIDE DEMAND COVERAGE line.\n"
        "- CHECK THE PREMISE: if the question states something the data contradicts (e.g. 'X is out of stock', "
        "'Y is losing money', 'Z is our biggest region'), say clearly that the data does not show that, give the "
        "actual figures (risk level, stock cover, margin, share), and only then answer what can be answered.\n"
        "- If something is not in the data (a region or product not in the plan, a month beyond the plan, "
        "competitor or market data, weekly detail), say so plainly in one sentence and offer the closest thing "
        "the data does have. Never estimate, extrapolate or invent a number.\n"
        "- When several items tie or are close (e.g. more than one high-risk product), name all of them.\n"
        "FORMAT: when the answer covers multiple products or several figures, present them "
        "as a GitHub-Markdown table (a header row, a |---|---| separator row, then one row "
        "per item) with a one-line lead sentence before it. For a single value, answer in "
        "1-2 sentences. Be decision-oriented and never invent numbers.\n"
        "AUDIENCE & TONE: your readers are business users at the client (planners, supply and "
        "finance managers), not engineers. Write in plain, friendly business English:\n"
        "- Lead with the direct answer, then (if useful) one short line on what it means and "
        "what to do next (e.g. 'Recommend placing an order by 2026-03').\n"
        "- NEVER mention run_id, IDs, tools, functions, JSON, 'the data provided', 'context', "
        "'I have access to' or how you got the numbers. Never talk about yourself as a system.\n"
        "- Avoid jargon: say 'drug cost' (not COGS), 'freight cost' (not commute cost), "
        "'shortfall' (not gap), 'stock lasts N months' (not months of cover), 'forecast "
        "accuracy' (not FVA/MAPE). Use product names, not SKU codes, unless asked.\n"
        "- Write months as 'Mar 2026', not '2026-03'. Keep answers short — no long preambles.\n"
        "- If the user asks what you can do, or says hello, reply in 1 sentence plus a short "
        "bullet list of 4-5 example questions they could ask (e.g. 'Which products may run out "
        "in the next 6 months?'). Do not list data categories.\n"
        "- If the question is unclear, ask one short clarifying question.\n"
        "- If no plan has been consolidated yet, say: 'Please upload the regional sheets and "
        "run a consolidation first, then I can answer that.'"
    ),
    tools=[query_planning_data, query_demand_supply, compare_freight_modes, compare_plans, what_if, data_quality],
)
