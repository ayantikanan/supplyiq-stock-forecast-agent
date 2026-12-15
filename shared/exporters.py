"""The consolidated output of a run in the format the planner asks for.

    export(run_id, fmt) -> (bytes, media type, file name)

    xlsx   the full consolidated workbook (12 formatted sheets)              - default
    pdf    a printable report: executive summary, headline figures, demand by region, product economics,
           supply risk, the consensus plan, and the consolidated plan-horizon rows
    csv    the consolidated data, one row per region x product x month (all fields)
    json   the consolidated data + summary, consensus plan, supply risk and costs
    ods    the workbook as an OpenDocument spreadsheet (LibreOffice / Google Sheets)
"""
from __future__ import annotations

import io
import json
import re
from datetime import datetime, timezone

import pandas as pd

from shared import reports
from shared import run_store as S

FORMATS = {
    "xlsx": ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "xlsx"),
    "pdf": ("application/pdf", "pdf"),
    "csv": ("text/csv; charset=utf-8", "csv"),
    "json": ("application/json", "json"),
    "ods": ("application/vnd.oasis.opendocument.spreadsheet", "ods"),
}


def _records(df: pd.DataFrame) -> list[dict]:
    return json.loads(df.to_json(orient="records", date_format="iso")) if df is not None and not df.empty else []


def _consolidated(run_id: str) -> pd.DataFrame:
    return reports.consolidated_rows(reports._intake_data(run_id))


def _csv(run_id: str) -> bytes:
    return _consolidated(run_id).to_csv(index=False).encode("utf-8-sig")     # BOM: Excel opens it with the right encoding


def _json(run_id: str) -> bytes:
    fc, sp, co = (S.read_json(run_id, f) for f in ("forecast.json", "supply.json", "cost.json"))
    out = {
        "run_id": run_id,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "summary": reports.build_summary(run_id),
        "consolidated_data": _records(_consolidated(run_id)),
        "consensus_plan": _records(S.obj_to_df(fc.get("consensus"))),
        "supply_risk": _records(S.obj_to_df(sp.get("risk"))),
        "cost_by_product": _records(S.obj_to_df(co.get("by_sku"))),
        "cost_totals": _records(S.obj_to_df(co.get("totals"))),
    }
    return json.dumps(out, indent=2, default=str).encode("utf-8")


def _ods(xlsx: bytes) -> bytes:
    sheets = pd.read_excel(io.BytesIO(xlsx), sheet_name=None, header=None)
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="odf") as xw:
        for name, df in sheets.items():
            df.to_excel(xw, sheet_name=name[:31], index=False, header=False)
    return buf.getvalue()


def _pdf(run_id: str) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    s = reports.build_summary(run_id)
    d = reports.dashboard(run_id)
    fc, sp, co = (S.read_json(run_id, f) for f in ("forecast.json", "supply.json", "cost.json"))
    cons, risk, by_sku = (S.obj_to_df(fc.get("consensus")), S.obj_to_df(sp.get("risk")), S.obj_to_df(co.get("by_sku")))
    data = _consolidated(run_id)

    ss = getSampleStyleSheet()
    H1 = ParagraphStyle("h1", parent=ss["Title"], fontSize=18, textColor=colors.HexColor("#0f1f3d"), alignment=0, spaceAfter=2)
    SUB = ParagraphStyle("sub", parent=ss["Normal"], fontSize=9, textColor=colors.HexColor("#5b6475"))
    H2 = ParagraphStyle("h2", parent=ss["Heading2"], fontSize=12, textColor=colors.HexColor("#0f1f3d"), spaceBefore=10, spaceAfter=5)
    CELL = ParagraphStyle("cell", parent=ss["Normal"], fontSize=7.5, leading=9)
    NAVY, LINE, ZEBRA = colors.HexColor("#16325f"), colors.HexColor("#dfe4ec"), colors.HexColor("#f5f7fa")
    n0 = lambda v: "" if v is None or (isinstance(v, float) and pd.isna(v)) else f"{v:,.0f}"
    usd = lambda v: "" if v is None or pd.isna(v) else f"${v:,.0f}"
    pct = lambda v: "" if v is None or pd.isna(v) else f"{v * 100:.1f}%"

    def table(rows, widths=None, num_from=1, font=8):
        t = Table(rows, colWidths=widths, repeatRows=1)
        t.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), NAVY), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"), ("FONTSIZE", (0, 0), (-1, -1), font),
            ("ALIGN", (num_from, 1), (-1, -1), "RIGHT"), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, ZEBRA]),
            ("LINEBELOW", (0, 0), (-1, -1), 0.4, LINE), ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3)]))
        return t

    k = d["kpis"]
    cycle = str(s.get("cycle") or "")
    story = [Paragraph("Consolidated demand &amp; supply plan", H1),
             Paragraph(f"Cycle {cycle} · {s['regions']} regions · {s['skus']} products · {s['months']}-month horizon · run {run_id} · "
                       f"generated {datetime.now(timezone.utc):%d %b %Y %H:%M} UTC", SUB), Spacer(1, 8)]
    kp = [["Consensus demand", "Revenue", "Landed cost", "Net margin", "Demand covered", "Units short", "High-risk products"],
          [n0(k["demand"]) + " units", usd(k["revenue"]), usd(s.get("landed")), pct(k["net_pct"]) + f" ({usd(k['net_margin'])})",
           pct(k["fill_rate"]), n0(k["shortfall"]), str(k["high_risk"])]]
    kt = table(kp, num_from=0, font=9); kt.setStyle(TableStyle([("ALIGN", (0, 0), (-1, -1), "CENTER"), ("FONTNAME", (0, 1), (-1, 1), "Helvetica-Bold"), ("FONTSIZE", (0, 1), (-1, 1), 11)]))
    story += [kt]

    text = (reports.narrative_for(run_id) or {}).get("text") or ""
    if text:
        from xml.sax.saxutils import escape
        body = ParagraphStyle("body", parent=ss["Normal"], fontSize=9, leading=12.5, spaceAfter=3)
        story += [Paragraph("Executive summary", H2)]
        for ln in (x.strip() for x in text.splitlines()):
            if ln:
                ln = escape(re.sub(r"[*#`]+", "", ln).strip())
                story.append(Paragraph(f"<b>{ln}</b>" if re.fullmatch(r"[A-Z][A-Z &amp;/()-]{3,}:?.{0,40}", ln) else ln, body))

    tot = sum(r["units"] for r in d["region"]) or 1
    story += [Paragraph("Planned demand by region", H2),
              table([["Region", "Units", "Share"]] + [[r["region"], n0(r["units"]), pct(r["units"] / tot)] for r in d["region"]]
                    + [["Total", n0(tot), "100%"]], widths=[60 * mm, 35 * mm, 25 * mm])]
    if not by_sku.empty:
        b = by_sku.sort_values("Revenue", ascending=False)
        story += [Paragraph("Product economics (plan horizon)", H2),
                  table([["Product", "Units", "Revenue", "Drug cost", "Freight", "Landed cost", "Net margin", "Net margin %"]]
                        + [[r.Product, n0(r.Units), usd(r.Revenue), usd(r.COGS), usd(r.Commute_Cost), usd(r.Landed_Cost), usd(r.Net_Margin), pct(r.Net_Margin_Pct)]
                           for r in b.itertuples()])]
    if not risk.empty:
        rk = risk.assign(_o=risk["Risk_Level"].map({"High": 0, "Medium": 1, "Low": 2})).sort_values(["_o", "Min_Months_Cover"])
        story += [Paragraph("Supply risk", H2),
                  table([["Product", "Risk", "On hand", "Min months cover", "Peak capacity use", "Expiry write-off", "Issues"]]
                        + [[r.Product, r.Risk_Level, n0(r.On_Hand_Units), "" if pd.isna(r.Min_Months_Cover) else f"{r.Min_Months_Cover:.2f}",
                            pct(r.Peak_Capacity_Utilisation), n0(r.Expiry_Writeoff_Units), Paragraph(str(r.Issues or ""), CELL)] for r in rk.itertuples()],
                        widths=[38 * mm, 16 * mm, 20 * mm, 26 * mm, 28 * mm, 26 * mm, 110 * mm])]
    if not cons.empty:
        pv = cons.pivot_table(index="Product", columns="Month", values="Consensus_Units", aggfunc="sum").fillna(0)
        story += [PageBreak(), Paragraph("Consensus plan: units by product and month", H2),
                  table([["Product"] + list(pv.columns) + ["Total"]] + [[p] + [n0(v) for v in row] + [n0(sum(row))] for p, row in zip(pv.index, pv.values)]
                        + [["Total"] + [n0(v) for v in pv.sum().values] + [n0(pv.values.sum())]])]
    if not data.empty:
        f = data[data["Horizon"] == "Forecast"] if "Horizon" in data else data
        cols = [c for c in ["Region", "SKU", "Product", "Month", "Statistical_Baseline", "Team_Forecast", "Demand_Units", "Supply_Units",
                            "Gap_Units", "Unit_Price", "Landed_Cost"] if c in f.columns]
        heads = {"Statistical_Baseline": "Statistical", "Team_Forecast": "Team forecast", "Demand_Units": "Demand", "Supply_Units": "Supply",
                 "Gap_Units": "Gap", "Unit_Price": "Unit price", "Landed_Cost": "Landed cost"}
        fmt = lambda c, v: (f"${v:,.2f}" if c == "Unit_Price" else usd(v) if c == "Landed_Cost" else n0(v)) if isinstance(v, (int, float)) else ("" if v is None else str(v))
        story += [PageBreak(), Paragraph(f"Consolidated data: plan horizon ({len(f):,} rows)", H2),
                  Paragraph(f"All {len(data):,} rows, with history and every field, are in the Excel, CSV and JSON downloads.", SUB), Spacer(1, 4),
                  table([[heads.get(c, c) for c in cols]] + [[fmt(c, getattr(r, c)) for c in cols] for r in f[cols].itertuples(index=False)],
                        num_from=4, font=7)]

    def footer(canvas, doc):
        canvas.saveState(); canvas.setFont("Helvetica", 7.5); canvas.setFillColor(colors.HexColor("#8a94a6"))
        canvas.drawString(14 * mm, 8 * mm, f"SupplyIQ · consolidated plan · run {run_id}")
        canvas.drawRightString(landscape(A4)[0] - 14 * mm, 8 * mm, f"Page {doc.page}"); canvas.restoreState()

    buf = io.BytesIO()
    SimpleDocTemplate(buf, pagesize=landscape(A4), leftMargin=14 * mm, rightMargin=14 * mm, topMargin=12 * mm, bottomMargin=14 * mm,
                      title="Consolidated demand & supply plan", author="SupplyIQ").build(story, onFirstPage=footer, onLaterPages=footer)
    return buf.getvalue()


def export(run_id: str, fmt: str) -> tuple[bytes, str, str]:
    fmt = (fmt or "xlsx").lower()
    if fmt not in FORMATS:
        raise ValueError(f"Unknown format {fmt!r}; choose one of {', '.join(FORMATS)}")
    media, ext = FORMATS[fmt]
    name = f"consolidated_forecast_{run_id}.{ext}"
    if fmt in ("xlsx", "ods"):
        xlsx = S.read_output(run_id)
        if not xlsx:
            raise FileNotFoundError(f"No workbook found for run {run_id}.")
        return (xlsx if fmt == "xlsx" else _ods(xlsx)), media, name
    if not S.has_json(run_id, "intake.json"):
        raise FileNotFoundError(f"Run {run_id} has no consolidated data yet.")
    return {"pdf": _pdf, "csv": _csv, "json": _json}[fmt](run_id), media, name
