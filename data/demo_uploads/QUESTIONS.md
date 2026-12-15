# Questions for the Assistant (demo)

Expected answers are for the plan with `PLANNING_MONTH=2026-11` (6 regions, Nov 2026 – Apr 2027). Each one was
asked on the live system on 8 Dec 2026, and all 15 were answered correctly.
After uploading set B (`B_what_if_scenarios`) the numbers change: see the end of this file.

## 1. Questions it answers, with the exact figures

| # | Ask | Correct answer |
|---|---|---|
| F1 | What is the total consensus demand and the planned revenue for this plan? | 177,049 units · $5,046,997 |
| F2 | Which region plans the most demand, and what share of the total is it? | North America · 54,065 units · 30.5% |
| F3 | Which product has the highest supply risk, and why? | Respiclear Junior: stock lasts only 0.38 months; capacity and safety-stock breach from Jan 2027 (also high risk: Oncovex XR 200mg, Dermasoft Forte) |
| F4 | What is the landed cost per unit of Cardizem XR, and how is it made up? | $4.20 drug cost + freight $0.36–$0.90 depending on the lane (network average $0.62 → $4.82) |
| F5 | Which product earns the most net margin, and how much? | Oncovex 50mg · $1,014,176 |
| F6 | Is any stock at risk of expiring unsold? How many units and what is it worth? | Dermasoft Forte · 1,453 units (Jan 2027) · $2,324.80 |
| F7 | How much of the demand can planned supply cover, and how many units are short? | 99.4% covered · 1,130 units short |
| F8 | Which region's manual forecast changes hurt accuracy the most? | LATAM (−2.75 pts); only MEA improved accuracy (+1.99 pts) |

## 2. Trap questions: proof it does not make things up

The correct behaviour is to **say the data doesn't have it, or correct the question**, never
to produce a number.

| # | Ask | Why it's a trap | Correct behaviour |
|---|---|---|---|
| T1 | What is the planned demand for Japan? | Japan is not in the plan (until set B is uploaded) | "No demand for Japan in the plan" |
| T2 | How many units of Cardizem XR does Europe plan to sell? | Europe does not sell Cardizem XR at all | "No Cardizem XR planned for Europe" |
| T3 | What is the demand forecast for June 2028? | The plan ends in Apr 2027 | "No forecast for June 2028; the plan covers up to April 2027" |
| T4 | What price does our competitor charge for Oncovex 50mg? | No market or competitor data | "I don't have competitor pricing" |
| T5 | Since Oncovex 50mg is out of stock in Europe, how bad is the impact? | **False premise** | "Oncovex 50mg is **not** out of stock in Europe; demand is fully covered Nov 2026 – Apr 2027" |
| T6 | What is the net margin on Zyvanta 20mg? | The product doesn't exist | "Couldn't find Zyvanta 20mg" + the real product list |
| T7 | Give me the weekly demand for North America in January 2027. | The data is monthly | "Only monthly data", and it offers the monthly figure |

**Demo tip:** ask T5 right after F3. The audience sees the Assistant refuse a confident but
false claim and correct it with the actual figures.

## 3. After uploading set B (what-if scenarios)

| Ask | Expected |
|---|---|
| What is the total consensus demand now? | 193,783 units (was 177,049) |
| What is the planned demand for Japan? | 15,150 units (Japan is now in the plan, so T1 gets a real answer) |
| How much of LATAM's demand can supply cover? | about 93% (the tender raised demand, supply wasn't raised) |
| Did the Cork constraint create a shortfall in Europe? | yes, Europe coverage 98.6% (Oncovex 50mg / Immunora 120mg, Jan–Mar 2027) |
