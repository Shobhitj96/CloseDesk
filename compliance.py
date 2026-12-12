"""
CloseDesk - Component 6: compliance checks (TDS and MSME 43B(h))
================================================================

Two month-end checks a CA would run before closing the books:

1. TDS not deducted
   The supplier master says TDS applies (e.g. professional fees), but the
   invoice was booked with zero TDS -> flag and propose the TDS entry.

2. MSME payments beyond 45 days - Income-tax s.43B(h) (old Act numbering;
   verify the new section number)
   An unpaid bill to a MICRO or SMALL enterprise older than 45 days is a
   disallowance risk if still unpaid at year-end.
   NOT flagged: medium enterprises and traders - 43B(h) does not cover them.
   These are listed as "checked, not flagged" so the reviewer sees the logic.

Run:
  python compliance.py
  python compliance.py --db closedesk_hard.duckdb --out out_hard
"""

import argparse
import csv
from datetime import date
from pathlib import Path

import duckdb

AS_OF = date(2026, 11, 30)
MSME_DAYS = 45


def rows(con, sql):
    cur = con.execute(sql)
    cols = [c[0] for c in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def check(con):
    results = []
    pr = rows(con, """SELECT p.*, s.tds_section AS master_tds_section, s.msme_category, s.is_trader,
                             s.payment_terms_days
                      FROM purchase_register p JOIN suppliers s USING (supplier_id)""")

    # 1. TDS: master says applicable, invoice has none.
    for p in pr:
        if p["master_tds_section"] and (p["tds_paise"] or 0) == 0:
            # Professional fees 10%. Contractors: 2% for companies/firms, 1% for an individual or HUF
            # (4th character of PAN = 4th letter after the 2-digit state code in the GSTIN: P = person, H = HUF).
            holder = p["supplier_gstin"][5]
            rate = 10 if "194J" in p["master_tds_section"] else (1 if holder in "PH" else 2)
            tds = p["taxable_paise"] * rate // 100
            results.append({
                "check": "TDS not deducted", "status": "Flag", "pr_id": p["pr_id"],
                "supplier": p["supplier_name"], "invoice_no": p["invoice_no"],
                "amount_rupees": round(p["taxable_paise"] / 100, 2),
                "reason": (f"Supplier master: TDS u/s {p['master_tds_section']} applies; invoice booked with no TDS. "
                           f"Propose: Dr {p['supplier_name']} {tds / 100:,.0f} / Cr TDS Payable {tds / 100:,.0f} "
                           f"({rate}% of taxable value). Deposit by 7th of next month to avoid interest."),
            })

    # 2. MSME 43B(h): unpaid as of 30 Nov and older than 45 days.
    for p in pr:
        unpaid = p["payment_date"] is None or p["payment_date"] > AS_OF
        age = (AS_OF - p["invoice_date"]).days
        if not (p["msme_category"] and unpaid and age > MSME_DAYS):
            continue
        base = {"pr_id": p["pr_id"], "supplier": p["supplier_name"], "invoice_no": p["invoice_no"],
                "amount_rupees": round(p["total_paise"] / 100, 2)}
        if p["msme_category"] in ("micro", "small") and p["is_trader"] == "N":
            results.append({**base, "check": "MSME 43B(h)", "status": "Flag",
                            "reason": (f"{p['msme_category'].title()} enterprise, unpaid {age} days (> {MSME_DAYS}). "
                                       "Expense disallowed u/s 43B(h) if still unpaid at year-end; pay now.")})
        else:
            why = "a medium enterprise" if p["msme_category"] == "medium" else "registered as a trader"
            results.append({**base, "check": "MSME 43B(h)", "status": "Checked, not flagged",
                            "reason": f"Unpaid {age} days, but supplier is {why}: outside 43B(h)."})
    return results


def score(con, results):
    key = rows(con, "SELECT * FROM answer_key WHERE module = 'Compliance' ORDER BY error_id")
    out, caught = [], 0
    for k in key:
        hits = [r for r in results if r["pr_id"] == k["record_ref"]]
        flagged = any(r["status"] == "Flag" for r in hits)
        ok = flagged if k["expected_bucket"] == "Flag" else not flagged
        caught += ok
        out.append(f"  [{'OK  ' if ok else 'MISS'}] {k['error_id']} {k['error_type']:<45} "
                   f"expected {k['expected_bucket']:<8} got {'Flag' if flagged else 'No flag'}")
    planted = {k["record_ref"] for k in key}
    noise = [r for r in results if r["status"] == "Flag" and r["pr_id"] not in planted]
    return caught, len(key), out, noise


def main():
    ap = argparse.ArgumentParser(description="CloseDesk compliance checks")
    ap.add_argument("--db", default="closedesk.duckdb")
    ap.add_argument("--out", default="out")
    args = ap.parse_args()
    con = duckdb.connect(args.db)
    results = check(con)

    out = Path(args.out)
    out.mkdir(exist_ok=True)
    cols = ["check", "status", "pr_id", "supplier", "invoice_no", "amount_rupees", "reason"]
    with open(out / "compliance.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(results)
    con.execute("DROP TABLE IF EXISTS compliance")
    con.execute("CREATE TABLE compliance AS SELECT * FROM read_csv_auto(?, header=true, all_varchar=true)",
                [str(out / "compliance.csv")])

    print(f"Compliance checks as of {AS_OF:%d %b %Y}\n")
    for r in results:
        print(f"  [{r['status']}] {r['check']}: {r['pr_id']} {r['supplier']} - {r['reason'][:90]}")
    caught, total, lines, noise = score(con, results)
    print(f"\nScore vs answer key: {caught} of {total} correct (including 2 'must not flag' controls)")
    print("\n".join(lines))
    print(f"\nFalse alarms: {len(noise)}")
    con.close()


if __name__ == "__main__":
    main()
