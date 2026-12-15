"""
Narrative agent  (Gemini on Vertex AI)
======================================
Turns the structured pipeline output into a short executive narrative for the
review pack — the "Gemini agent" role from the reference architecture.

Design goals:
  * Zero hard dependency: if Vertex / google-genai is unavailable or errors,
    it falls back to a deterministic, templated narrative and says so, so the
    workbook always renders.
  * No secrets: on Cloud Run it authenticates with the service account (ADC);
    project / location / model come from env or arguments.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field

import pandas as pd

from . import config as C
from .utils import safe_div

DEFAULT_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
DEFAULT_LOCATION = os.environ.get("GEMINI_LOCATION", "us-central1")


@dataclass
class NarrativeResult:
    text: str = ""
    used_gemini: bool = False
    model: str = ""
    notes: list[str] = field(default_factory=list)

    @property
    def lines(self) -> list[str]:
        return [ln.rstrip() for ln in self.text.splitlines()]


# --------------------------------------------------------------------------- #
# Build a compact, structured brief for the model (and the fallback)
# --------------------------------------------------------------------------- #
def _facts(res) -> dict:
    cons = res.forecast.consensus
    cost = res.cost
    supply = res.supply

    total_units = int(cons["Consensus_Units"].sum()) if not cons.empty else 0
    total_base = int(cons["Baseline_Units"].sum()) if not cons.empty else 0
    tmap = dict(zip(cost.totals["Metric"], cost.totals["Value"])) if not cost.totals.empty else {}

    top_risks = []
    if not supply.risk.empty:
        for _, r in supply.risk[supply.risk["Risk_Level"] != "Low"].head(6).iterrows():
            top_risks.append(f"{r['Product']} ({r['SKU']}): {r['Risk_Level']} — {r['Issues']}")

    top_adj = []
    if not res.forecast.explanations.empty:
        for _, r in res.forecast.explanations.head(6).iterrows():
            top_adj.append(
                f"{r['Product']} {r['Month']} [{r['Scope']}]: {r['Adjustment_Pct']:+.0%} vs baseline"
            )

    fva_added = fva_hurt = 0
    if not res.forecast.fva.empty:
        fva_added = int((res.forecast.fva["FVA_Pct"] > 0).sum())
        fva_hurt = int((res.forecast.fva["FVA_Pct"] < 0).sum())

    errors = sum(1 for i in res.intake.issues if i["Severity"] == "ERROR")
    warns = sum(1 for i in res.intake.issues if i["Severity"] == "WARNING")

    return {
        "regions": int(res.intake.data["Region"].nunique()) if not res.intake.data.empty else 0,
        "skus": int(cons["SKU"].nunique()) if not cons.empty else 0,
        "months": int(cons["Month"].nunique()) if not cons.empty else 0,
        "as_of": str(cons["Month"].min()) if not cons.empty else C.planning_month(),
        "currency": C.CURRENCY,
        "consensus_units": total_units,
        "baseline_units": total_base,
        "net_adjustment_pct": safe_div(total_units - total_base, total_base),
        "revenue": tmap.get(f"Total Revenue ({C.CURRENCY})", 0),
        "cogs": tmap.get(f"Total COGS — goods ({C.CURRENCY})", 0),
        "commute": tmap.get(f"Total Commute Cost — freight ({C.CURRENCY})", 0),
        "landed": tmap.get(f"Total Landed Cost ({C.CURRENCY})", 0),
        "gross_margin": tmap.get(f"Gross Margin ({C.CURRENCY})", 0),
        "gross_margin_pct": tmap.get("Gross Margin %", 0),
        "net_margin": tmap.get(f"Net Margin after commute ({C.CURRENCY})", 0),
        "net_margin_pct": tmap.get("Net Margin % after commute", 0),
        "fva_added": fva_added,
        "fva_hurt": fva_hurt,
        "top_risks": top_risks,
        "top_adjustments": top_adj,
        "data_errors": errors,
        "data_warnings": warns,
    }


def _prompt(f: dict) -> str:
    risks = "\n".join(f"  - {r}" for r in f["top_risks"]) or "  - none material"
    adj = "\n".join(f"  - {a}" for a in f["top_adjustments"]) or "  - none above threshold"
    return f"""You are an S&OP (sales & operations planning) analyst writing the
executive summary of a consolidated demand & supply review for pharma brand
leadership. Be concise, factual and decision-oriented. Do NOT invent numbers
beyond those given. Use the figures provided.

PLAN FACTS (as of {f['as_of']}, {f['months']}-month horizon, {f['currency']}):
- Regions consolidated: {f['regions']}; SKUs: {f['skus']}
- Consensus demand: {f['consensus_units']:,} units vs statistical baseline {f['baseline_units']:,} units ({f['net_adjustment_pct']:+.1%} net manual adjustment)
- Financials: revenue {f['revenue']:,.0f}; goods cost (COGS) {f['cogs']:,.0f} + commute/freight cost {f['commute']:,.0f} = landed cost {f['landed']:,.0f}; gross margin {f['gross_margin']:,.0f} ({f['gross_margin_pct']:.1%}), net margin after commute {f['net_margin']:,.0f} ({f['net_margin_pct']:.1%})
- Forecast value added: manual overrides improved accuracy on {f['fva_added']} series, hurt it on {f['fva_hurt']}
- Data quality: {f['data_errors']} error(s), {f['data_warnings']} warning(s)
- Top supply risks:
{risks}
- Largest forecast adjustments to review:
{adj}

Write the summary as plain text (no markdown symbols) with these short
sections, each a heading line followed by 1-3 sentences:
DEMAND OUTLOOK
FORECAST QUALITY
SUPPLY RISKS
FINANCIALS
RECOMMENDED DECISIONS (2-4 bullet actions for the S&OP lead to approve or send back)
Keep the whole thing under 280 words."""


def _fallback(f: dict) -> str:
    risks = "; ".join(f["top_risks"]) or "no material supply risks identified"
    adj = "; ".join(f["top_adjustments"][:3]) or "no adjustments above threshold"
    return f"""DEMAND OUTLOOK
Consensus demand across {f['regions']} regions and {f['skus']} SKUs is {f['consensus_units']:,} units over {f['months']} months, {f['net_adjustment_pct']:+.1%} versus the statistical baseline of {f['baseline_units']:,} units.

FORECAST QUALITY
On completed months, manual overrides improved accuracy on {f['fva_added']} series and hurt it on {f['fva_hurt']}. Data quality: {f['data_errors']} error(s), {f['data_warnings']} warning(s).

SUPPLY RISKS
Watch items: {risks}.

FINANCIALS
Plan revenue {f['currency']} {f['revenue']:,.0f}. Goods cost (COGS) {f['currency']} {f['cogs']:,.0f} plus commute/freight cost {f['currency']} {f['commute']:,.0f} gives a landed cost of {f['currency']} {f['landed']:,.0f}. Gross margin {f['currency']} {f['gross_margin']:,.0f} ({f['gross_margin_pct']:.1%}); net margin after commute {f['currency']} {f['net_margin']:,.0f} ({f['net_margin_pct']:.1%}).

RECOMMENDED DECISIONS
- Review the largest adjustments before approval: {adj}.
- Resolve the high-risk supply items (capacity / expiry) above.
- Clear any data-quality errors in the regional sheets.
- Approve, or send back to the flagged regions with the notes above."""


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #
def run(
    pipeline_result,
    enable_gemini: bool = False,
    project: str | None = None,
    location: str | None = None,
    model: str | None = None,
) -> NarrativeResult:
    facts = _facts(pipeline_result)
    result = NarrativeResult()
    model = model or DEFAULT_MODEL
    location = location or DEFAULT_LOCATION
    project = project or os.environ.get("GEMINI_PROJECT") or os.environ.get("GOOGLE_CLOUD_PROJECT")

    if not enable_gemini:
        result.text = _fallback(facts)
        result.notes.append("Narrative: Gemini disabled — used deterministic summary.")
        return result

    try:
        from google import genai  # lazy import so the package stays optional

        client = genai.Client(vertexai=True, project=project, location=location)
        resp = client.models.generate_content(model=model, contents=_prompt(facts))
        text = (getattr(resp, "text", None) or "").strip()
        if not text:
            raise RuntimeError("empty response from Gemini")
        result.text = text
        result.used_gemini = True
        result.model = model
        result.notes.append(f"Narrative: generated with {model} on Vertex AI (project {project}).")
    except Exception as exc:  # pragma: no cover - network / auth dependent
        result.text = _fallback(facts)
        result.notes.append(f"Narrative: Gemini unavailable ({type(exc).__name__}: {exc}); "
                            f"used deterministic summary.")
    return result
