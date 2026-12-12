"""
CloseDesk - Component 5: P&L variance (flux) analysis
=====================================================

Compares November with October and with the November budget for every P&L
account, flags big movements, and shows the transactions that caused them.

Flag rule - a line is flagged if EITHER:
  A. the change is at least 10% AND at least Rs 50,000 (small noise is ignored;
     if October was zero, only the Rs 50,000 test applies), OR
  B. the change is material on its own: at least 2% of November revenue,
     whatever its % (so a 7% drop in sales worth Rs 25 lakh is not missed)

For each flagged line the tool lists the biggest November entries behind it,
so the reviewer - or later the AI agent - can write the commentary.
A recurring cost that drops to zero is treated as a possible missed accrual.

Run:
  python variance.py
  python variance.py --db closedesk_hard.duckdb --out out_hard
"""

import argparse
import csv
from pathlib import Path

import duckdb

PCT_LIMIT = 10            # %
MATERIALITY_PCT = 2       # % of Nov revenue: any change this big is flagged whatever its %
ABS_LIMIT = 50000 * 100   # Rs 50,000 in paise
INCOME = {"Sales - Domestic", "Interest Income"}


def inr(paise: int) -> str:
    """Indian grouping: 38000000 paise -> '3,80,000'."""
    r = str(abs(int(round(paise / 100))))
    head, tail = r[:-3], r[-3:]
    while len(head) > 2:
        tail, head = head[-2:] + "," + tail, head[:-2]
    return ("-" if paise < 0 else "") + ((head + "," + tail) if head else tail)


def rows(con, sql, params=None):
    cur = con.execute(sql, params or [])
    cols = [c[0] for c in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def analyse(con):
    budget = {r["account"]: r["budget_nov_paise"] for r in rows(con, "SELECT * FROM budget")}
    # Monthly activity per P&L account straight from the GL (income shown as positive).
    activity = rows(con, """
        SELECT account,
               SUM(CASE WHEN month(date) = 10 THEN debit_paise - credit_paise ELSE 0 END) AS oct,
               SUM(CASE WHEN month(date) = 11 THEN debit_paise - credit_paise ELSE 0 END) AS nov
        FROM gl_entries WHERE account IN (SELECT account FROM budget) GROUP BY account""")
    revenue = -next((a["nov"] for a in activity if a["account"] == "Sales - Domestic"), 0)
    material = revenue * MATERIALITY_PCT // 100
    results = []
    for a in sorted(activity, key=lambda r: r["account"]):
        sign = -1 if a["account"] in INCOME else 1
        oct_, nov = sign * a["oct"], sign * a["nov"]
        bud = budget.get(a["account"], 0)
        d_oct = nov - oct_
        pct = (d_oct * 100 / oct_) if oct_ else None
        rule_a = abs(d_oct) >= ABS_LIMIT and (pct is None or abs(pct) >= PCT_LIMIT)
        rule_b = abs(d_oct) >= material
        big = rule_a or rule_b

        drivers, flag_type, action = "", "", ""
        if big:
            if nov == 0 and oct_ > 0:
                flag_type = "Possible missed accrual"
                action = (f"Nothing booked in Nov; Oct was Rs {inr(oct_)}. "
                          f"Propose accrual: Dr {a['account']} {inr(oct_)} / Cr {a['account']} Payable "
                          f"(less TDS if applicable). Reviewer to confirm.")
            else:
                flag_type = "Increase" if d_oct > 0 else "Decrease"
                top = rows(con, """SELECT date, narration, party, debit_paise - credit_paise AS amt
                                   FROM gl_entries WHERE account = ? AND month(date) = 11
                                   ORDER BY abs(debit_paise - credit_paise) DESC LIMIT 3""", [a["account"]])
                oct_avg = con.execute("""SELECT AVG(debit_paise - credit_paise) FROM gl_entries
                                         WHERE account = ? AND month(date) = 10""", [a["account"]]).fetchone()[0] or 0
                parts = []
                for t in top:
                    amt = sign * t["amt"]
                    note = f" ({amt / abs(oct_avg):.0f}x the Oct average entry)" if oct_avg and abs(amt) > 3 * abs(oct_avg) else ""
                    parts.append(f"{t['date']:%d-%b} {t['party']} Rs {inr(amt)}{note}")
                drivers = "; ".join(parts)
        results.append({
            "account": a["account"],
            "oct_rupees": round(oct_ / 100, 2), "nov_rupees": round(nov / 100, 2),
            "budget_nov_rupees": round(bud / 100, 2),
            "change_vs_oct_rupees": round(d_oct / 100, 2),
            "change_vs_oct_pct": round(pct, 1) if pct is not None else "",
            "change_vs_budget_rupees": round((nov - bud) / 100, 2),
            "flag": "Yes" if big else "",
            "flag_rule": ("A: >=10% and >=Rs 50k" if rule_a else "") + (" + " if rule_a and rule_b else "")
                         + (f"B: >= {MATERIALITY_PCT}% of revenue" if rule_b else ""),
            "flag_type": flag_type,
            "top_nov_entries": drivers,
            "suggested_action": action,
        })
    return results


def score(con, results):
    key = rows(con, "SELECT * FROM answer_key WHERE module = 'Variance' ORDER BY error_id")
    want = {"One-off expense spike": "Repairs & Maintenance", "Nov rent accrual missed": "Rent"}
    out, caught = [], 0
    for k in key:
        acct = want.get(k["error_type"])
        hit = next((r for r in results if r["account"] == acct), None)
        ok = bool(hit and hit["flag"])
        caught += ok
        out.append(f"  [{'OK  ' if ok else 'MISS'}] {k['error_id']} {k['error_type']:<30} "
                   f"{acct}: {hit['flag_type'] if hit and hit['flag'] else 'not flagged'}")
    planted = set(want.values())
    other = [r["account"] for r in results if r["flag"] and r["account"] not in planted]
    return caught, len(key), out, other


def main():
    ap = argparse.ArgumentParser(description="CloseDesk variance analysis")
    ap.add_argument("--db", default="closedesk.duckdb")
    ap.add_argument("--out", default="out")
    args = ap.parse_args()
    con = duckdb.connect(args.db)
    results = analyse(con)

    out = Path(args.out)
    out.mkdir(exist_ok=True)
    with open(out / "variance.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(results[0].keys()))
        w.writeheader()
        w.writerows(results)
    con.execute("DROP TABLE IF EXISTS variance")
    con.execute("CREATE TABLE variance AS SELECT * FROM read_csv_auto(?, header=true, all_varchar=true)",
                [str(out / "variance.csv")])

    print(f"P&L variance Nov vs Oct 2026 - flag if (>= {PCT_LIMIT}% and >= Rs {ABS_LIMIT // 100:,}) "
          f"or change >= {MATERIALITY_PCT}% of Nov revenue\n")
    print(f"  {'Account':<30}{'Oct':>14}{'Nov':>14}{'Change':>14}{'%':>8}  Flag")
    for r in results:
        print(f"  {r['account']:<30}{r['oct_rupees']:>14,.0f}{r['nov_rupees']:>14,.0f}"
              f"{r['change_vs_oct_rupees']:>14,.0f}{str(r['change_vs_oct_pct']):>8}  {r['flag_type']}")
    caught, total, lines, other = score(con, results)
    print(f"\nScore vs answer key: caught {caught} of {total} planted variance errors")
    print("\n".join(lines))
    print(f"\nOther flagged lines (normal business movement, need commentary, not errors): {', '.join(other) or 'none'}")
    con.close()


if __name__ == "__main__":
    main()
