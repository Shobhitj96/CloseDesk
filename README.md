# CloseDesk

**A month-end close assistant for Indian SMEs. AI drafts, rules verify, a human approves.**

**Demo video:** https://www.youtube.com/watch?v=aPZX7L_9Hhg

CloseDesk runs the November close of a synthetic Maharashtra company: GSTR-2B reconciliation, bank reconciliation, P&L variance analysis and TDS / MSME checks. An AI agent handles only what rules can't, and every AI output waits for human approval.

## Results on a dataset with 20 planted errors

| Module | Caught | False alarms |
|---|---|---|
| GSTR-2B reconciliation | 9 / 9 | 0 |
| Bank reconciliation (BRS difference: 0.00) | 5 / 5 | 0 |
| P&L variance | 2 / 2 | 0 |
| TDS and MSME 43B(h), incl. 2 "must not flag" controls | 4 / 4 | 0 |
| **Rules total** | **20 / 20** | **0** |

The same scores hold on a second dataset built from a different seed.

### AI agent results (recorded run, replayable from `cache/`)

| Check | Result |
|---|---|
| Unclear bank receipt matched to the right book entry | 1 / 1 |
| Journal entries proposed (bank charges with GST, FD interest net of TDS, rent accrual, missing TDS) | 4, all balanced and equal to code-computed amounts |
| Variance commentaries written from tool facts only | 5 |
| Tool calls rejected by the safety checks | 0 of 17 |

The agent says when the data can't explain a movement ("purchase team to confirm the driver") instead of inventing a cause, and flags the Rs 3.8 lakh repairs invoice for a capital-vs-revenue review.

## Demo video

[![CloseDesk demo video](https://img.youtube.com/vi/aPZX7L_9Hhg/hqdefault.jpg)](https://www.youtube.com/watch?v=aPZX7L_9Hhg)

Watch on YouTube: https://www.youtube.com/watch?v=aPZX7L_9Hhg (chapters let you jump to each screen). The same video is in this repository as `Demo Video.mp4`.

## How it works

| # | Component | File | What it does |
|---|---|---|---|
| 1 | Data generator | `generate.py` | Builds a fake company (40 suppliers, ~335 invoices, GSTR-2B, bank statement, GL, trial balance), plants 20 known errors and writes `answer_key.csv` |
| 2 | Data store | `load.py` | Loads everything into DuckDB and runs 12 tie-out checks |
| 3 | GST reconciliation | `gst_reco.py` | Matches 2B to the purchase register in passes; buckets: Exact, Suggested, Mismatch, Duplicate, Only in Books, Only in 2B |
| 4 | Bank reconciliation | `bank_reco.py` | Matches the bank statement to the books; builds the BRS from bank to books |
| 5 | Variance | `variance.py` | Flags P&L lines that moved a lot; lists the entries behind each move |
| 6 | Compliance | `compliance.py` | Missing TDS; MSME payables over 45 days (43B(h)) |
| 7 | AI agent | `agent.py` | Confirms the unclear bank receipt, writes variance commentary, drafts journal entries |
| 8, 9, 11 | App | `app.py` | Close checklist, a screen per module, approval queue, audit trail |
| 10 | Scorecard | `evaluate.py` | Scores every module against the answer key |

### Rules used, and why

- **GST:** each tax head (IGST, CGST, SGST) is compared separately, within Rs 1. A tax-head mismatch puts the full ITC at risk until it is reclassified.
- **Bank:** a receipt without a reference is matched on amount within a **3-day window** and marked for confirmation.
- **Variance:** a line is flagged if it moved **>= 10% and >= Rs 50,000**, or **>= 2% of November revenue** whatever its %.
- **MSME 43B(h):** an early warning at month end; the disallowance applies only if the bill is still unpaid at year end. Medium enterprises and traders are shown but not flagged.
- **TDS rates:** professional fees 10%. Contractors 2% for companies and firms, 1% for an individual or HUF, read from the 4th letter of the PAN.
- **Section numbers** use the Income-tax Act 2025, with the old section in brackets, e.g. `393(1) [old 194J]`. Verify them against the bare Act.

### AI agent safety rails (enforced by code)

- The agent never posts. Every output becomes a **pending proposal** that a person approves or rejects in the app.
- Commentary may only use **numbers returned by the facts tool**; any other number is rejected.
- A journal entry must **balance** and its total must **equal the amount computed by code**.
- A bank match must be **one of the candidates offered**.
- Every tool call and every approval is written to an **audit log**.

`tests/test_agent_offline.py` runs the agent with a scripted fake model that deliberately makes mistakes, and checks that the rails block them.

## Run it

```bash
pip install -r requirements.txt
python run_all.py              # rules only: no API key needed
streamlit run app.py           # open the app in your browser
```

### The AI agent

```bash
# one time, with an Anthropic API key (console.anthropic.com; a Claude Pro plan does not include API access)
set ANTHROPIC_API_KEY=sk-ant-...      # Windows  (Mac/Linux: export ANTHROPIC_API_KEY=sk-ant-...)
python run_all.py --record            # runs the agent live; saves every reply to cache/

# afterwards, no key and no cost: replays the saved run exactly
python run_all.py
```

Close the app before running the agent: the database file can be opened by only one program at a time for writing.

## Simplifications (deliberate, for a demo)

- Synthetic data only; one company, one bank account, one month.
- Salary TDS is a flat 8% of payroll; no PF or ESIC.
- GSTR-3B set-off is one entry; the head-wise order of set-off is not modelled.
- UPI settlements carry no MDR fee.
- The November budget is October actual +/- 5% (budget figures show paise; cosmetic).
