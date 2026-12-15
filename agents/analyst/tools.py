"""Function tools for the Analyst (planning assistant) agent. ADK turns each
function into a tool the LLM can call; the figures come from the consolidated
run, never from the model."""
from __future__ import annotations

from shared import freight, reports


def query_planning_data(run_id: str) -> str:
    """Query the consolidated S&OP plan for this run_id. Returns cost & margin by
    product, freight/commute cost, on-hand inventory, months of cover, stock-out
    timing, reorder/lead-time info, monthly stock projection, and batch expiry."""
    return reports.build_analyst_context(run_id)


def query_demand_supply(run_id: str, product: str = "", region: str = "",
                        month: str = "") -> str:
    """Look up demand vs supply rows for this run_id, filtered by product (SKU or
    name), region (e.g. 'North America', 'LATAM', 'APAC') and/or month ('YYYY-MM',
    or 'YYYY' for a whole year). Returns demand, supply, gap, the supply source
    plant, the shipping lane (origin -> destination), freight per unit and drug
    cost per unit, plus totals."""
    return reports.query_demand_supply(run_id, product, region, month)


def compare_plans(run_id: str, previous_run_id: str = "") -> str:
    """What changed between this run_id's plan and the previous plan (or previous_run_id if
    given): units, revenue, landed cost, freight and net margin before and after, plus every
    change ranked by severity: products at higher supply risk, stock running short earlier,
    freight mode switches, regions added or removed and big Region x SKU volume changes."""
    from shared import diff
    if not previous_run_id:
        from shared import run_store as S
        recorded = S.read_json(run_id, "changes.json")
        if "base" in recorded:                     # the plan this one was compared with when it was built
            previous_run_id = recorded["base"] or ""
        else:
            from ui.app import previous_run
            previous_run_id = previous_run(run_id) or ""
    if not previous_run_id:
        return "This is the first plan: there is no earlier plan to compare with."
    return diff.as_text(diff.diff_runs(previous_run_id, run_id))


def what_if(run_id: str, demand_change_pct: float = 0.0, service_level_pct: float = 0.0,
            lead_time_change_days: float = 0.0, review_days: float = 0.0) -> str:
    """Try other settings on this run_id's plan, in memory, nothing saved: demand_change_pct
    (e.g. 20 for +20%, -10 for -10%), service_level_pct (80-99.5, 0 = keep the plan's),
    lead_time_change_days (-30..60) and review_days (7-90, 0 = keep the plan's). Returns plan vs
    scenario units, revenue, net margin, high-risk products, products to reorder now, units
    to order and safety stock, plus every product whose risk, order decision, order quantity
    or P90 stock-out date changes."""
    from shared import whatif
    raw = {"demand_scale": 1 + (demand_change_pct or 0) / 100, "lead_time_delta_days": lead_time_change_days or 0}
    if service_level_pct:
        raw["service_level"] = service_level_pct / 100
    if review_days:
        raw["review_days"] = review_days
    try:
        w = whatif.run_whatif(run_id, raw)
    except (ValueError, LookupError) as exc:
        return f"Cannot run that scenario: {exc}"
    p = w["params"]
    lines = [f"SCENARIO (nothing saved): demand x{p['demand_scale']:.2f}, service level {p['service_level']:.1%}, "
             f"review {p['review_days']:.0f} days, lead time {p['lead_time_delta_days']:+.0f} days.",
             "KPI | plan | scenario | change"]
    for k, label in [("units", "Units"), ("revenue", "Revenue USD"), ("net_margin", "Net margin USD"),
                     ("landed_cost", "Landed cost USD"), ("high_risk", "High-risk products"),
                     ("order_now", "Products to order now"), ("order_qty", "Units to order"),
                     ("safety_stock", "Safety stock units")]:
        lines.append(f"{label} | {w['baseline'][k]:,.0f} | {w['scenario'][k]:,.0f} | {w['delta'][k]:+,.0f}")
    lines.append("PRODUCTS THAT CHANGE:" if w["changed"] else "No product changes its decision.")
    for c in w["changed"]:
        lines.append(f"- {c['product']} ({c['sku']}): " + "; ".join(c["changes"]))
    return "\n".join(lines)


def compare_freight_modes(run_id: str, product: str = "", region: str = "") -> str:
    """Compare land (road or rail), sea and air freight for this run_id's supply lanes,
    optionally filtered by product (SKU or name) and/or region. For each lane returns the
    cost per unit and transit days by mode, the cheapest and the fastest mode, the
    suggested mode (the cheapest that arrives, lead time + transit, before the product runs
    short; otherwise the fastest, flagged late), the need-by month, the plan units on the lane and the extra freight cost of the
    suggested mode over the plan months, plus a note that the rates are indicative."""
    return freight.as_text(freight.compare(run_id, product, region))


def data_quality(run_id: str) -> str:
    """What was found in the uploaded files of this run_id's plan: per file, the rows loaded, the rows
    set aside, and every error, warning and note raised while reading it."""
    q = reports.data_quality(run_id)
    lines = [f"{q['rows_loaded']:,} rows loaded, {q['rows_set_aside']:,} set aside, {q['errors']} errors, {q['warnings']} warnings."]
    for f in q["files"]:
        lines.append(f"FILE {f['file']}: {f['rows_loaded']:,} rows loaded, {f['rows_set_aside']:,} set aside")
        lines += [f"  - {i['severity']}: {i['message']}" for i in f["issues"]]
    return "\n".join(lines)[:12000]
