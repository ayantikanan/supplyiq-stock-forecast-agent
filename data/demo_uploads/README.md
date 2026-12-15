# Demo uploads

Files to upload by hand on the **Plan** page (drag them onto "Drop sheets", or click **browse**).
Rebuild them with `python scripts/make_demo_uploads.py`.

**The expected figures below need `PLANNING_MONTH=2026-11`.** Without it a plan starts in the current month, so the totals are lower.

## A_all_regions_mixed_formats: "it reads any format"

Every region in a structured data format (Excel, CSV, TSV, JSON, ODS), plus the product master as CSV. The numbers are the
same as the data in BigQuery now, so the result must match today's plan exactly.

| File | Format | What it shows |
|---|---|---|
| North America plan.xlsx | Excel | the standard template |
| Europe plan.csv | CSV | European Excel export: `;` separators, comma decimals (18,50) |
| APAC plan.json | JSON | a system / API export, its own field names |
| Greater China plan.xlsx | Excel | a "Read me" cover sheet first, the data on sheet "Plan", months as 2026/11 (costs come from the master) |
| LATAM plan.ods | OpenDocument | LibreOffice / Google Sheets; no Region column (taken from the file name) |
| MEA plan.tsv | Tab-separated text | |
| product master.csv | CSV | recognised as the product master by its name |

**Upload all 7 → Run all agents.** The status line says each file was converted to Excel.

**Expected:** 6 regions, 11 products, **177,049 units, $5,046,997 revenue, 71.0% margin,
99.4% covered**. That's identical to before, proving every format was read correctly.

## B_what_if_scenarios: "a new upload changes everything"

Upload these 3 (no product master needed). The other regions and the master come from BigQuery.

| File | Story | What changes |
|---|---|---|
| 1 LATAM tender update.csv | LATAM won a hospital tender: Jan–Apr 2027 forecast +35% for 2 products; supply not raised | LATAM 23,408 → **24,992** units; LATAM coverage falls to **93%** |
| 2 Japan new market.json | a brand-new market, never uploaded before | **7th region**: Japan, **15,150** units |
| 3 Europe Cork constraint.xlsx | the Cork plant ships only 60% of the two oncology products in Jan–Mar 2027 | Europe units unchanged; coverage **99.9% → 98.6%** |

**Expected after the run:** 7 regions · **193,783 units** (was 177,049) · **$5.60M revenue**
(was $5.05M) · **98.3% covered** (was 99.4%) · **3,366 units short** (was 1,130).

Where to look:
- **Dashboard**: the KPIs change; filter Region = LATAM (the shortfall) or Japan (a whole new market); the region × month grid gains a Japan row.
- **Download → Excel / PDF report / CSV / JSON / ODS**: the consolidated plan includes Japan and the new numbers.
- **Data** page: 7 regions; LATAM, Europe and Japan show the new files.
- **Assistant**: ask "what changed in LATAM?" or "how much does Japan add?"

## Reset after a practice run

Upload all of set A again (it restores the 6 regions to today's data). Japan stays in
BigQuery as a 7th region until its rows are deleted from `supplyiq.demand`.

## C_new_markets: "five new markets, five different teams"

Built by `python scripts/make_more_sheets.py`. Each market is modelled on an existing region (same
products, plants and prices), scaled to its size with its own month-to-month variation, and shipped
to its own city, so each one is a new region on the Dashboard and new lanes in the freight comparison.

| File | Format | Modelled on | Lane destination | Plan units (Nov 26 – Apr 27, team forecast) |
|---|---|---|---|---|
| India plan.xlsx | Excel, title rows above the header, months "Nov-2026" | APAC | Mumbai (road from Hyderabad) | ~23,200 |
| Canada plan.csv | CSV, the standard template | North America | Toronto (road from Morris Plains) | ~15,300 |
| South Korea plan.json | JSON, an ERP export with its own field names | Greater China | Seoul | ~12,000 |
| Nordics plan.ods | OpenDocument, European headers | Europe | Stockholm (road from Basel / Cork) | ~13,600 |
| South Africa plan.xlsx | Excel, "Read me" cover sheet, no costs (from the master) | MEA | Johannesburg | ~5,700 |

**Upload any or all → Run all agents.** Each adds a region (up to 12 in total), so units, revenue and the
freight comparison grow. New markets stay in BigQuery until their rows are deleted from `supplyiq.demand`.

## D_more_scenarios: two more what-ifs

| File | Story | What changes |
|---|---|---|
| 4 North America flu season.xlsx | a strong flu season: Respiclear demand +30% Dec 2026 – Feb 2027, supply not raised | North America shortfall; Respiclear risk rises |
| 5 APAC Tuas plant outage.csv | the Tuas plant ships half its volume in Jan – Feb 2027 | APAC coverage drops; products that turn high-risk get air suggested in the freight comparison |

To undo them, upload the North America and APAC files from set A again.
