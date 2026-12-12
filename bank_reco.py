"""
CloseDesk - Component 4: bank reconciliation
============================================

Matches every November bank entry in the books (GL, Bank - HDFC Current A/c)
against the HDFC bank statement, then builds a Bank Reconciliation Statement
(BRS) that must come to zero.

Buckets:
  Matched            same reference and amount on both sides
  Suggested (AI)     no reference in books, but one bank line fits on amount
                     and date - a person (or the AI agent later) confirms
  Many-to-one match  one bank credit = several book receipts (UPI batch)
  Reconciling item   in books, not yet in bank (e.g. cheque not presented)
  Propose JE         in bank, not in books (charges, interest) - a journal
                     entry is proposed; a person approves before posting

Passes run strictest first; each only looks at what is still unmatched.
No AI here - every rule is plain code.

Run:
  python bank_reco.py
  python bank_reco.py --db closedesk_hard.duckdb --out out_hard
"""

import argparse
import csv
from datetime import timedelta
from pathlib import Path

import duckdb

BANK = "Bank - HDFC Current A/c"
DATE_WINDOW = 3          # days: a receipt may show in the bank up to 3 days apart
BATCH_WINDOW = 2         # days: UPI receipts settle in one batch within 2 days


def rows(con, sql):
    cur = con.execute(sql)
    cols = [c[0] for c in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def classify_bank_only(nar: str):
    """Suggest a journal entry for a bank line that has no book entry."""
    n = nar.upper()
    if "CHRG" in n and ("CGST" in n or "SGST" in n or "IGST" in n):
        head = "Input CGST" if "CGST" in n else "Input SGST" if "SGST" in n else "Input IGST"
        return f"GST on bank charges: Dr {head} / Cr Bank"
    if "CHRG" in n:
        return "Bank charges not booked: Dr Bank Charges / Cr Bank"
    if "INT" in n and ("FD" in n or "TDS" in n):
        return ("FD interest credited net of 10% TDS: Dr Bank (net), Dr TDS Receivable (gross - net) "
                "/ Cr Interest Income (gross = net / 0.9)")
    return "Unidentified bank entry: ask accounts team"


def reconcile(con):
    books = rows(con, f"""SELECT journal_id, date, debit_paise, credit_paise, narration, ref, party, mode
                          FROM gl_entries WHERE account = '{BANK}'
                          AND date BETWEEN DATE '2026-11-01' AND DATE '2026-11-30'
                          ORDER BY date, journal_id""")
    bank = rows(con, "SELECT * FROM bank_statement")
    for i, b in enumerate(bank):
        b["line"] = i + 1
    for g in books:
        # Money in per books = debit to bank; must appear as a credit on the statement.
        g["in"], g["out"] = g["debit_paise"], g["credit_paise"]

    results = []

    def add(bucket, rule, g=None, bl=None, reason="", amount=0, book_signed=0, bank_signed=0):
        results.append({
            "bucket": bucket, "rule": rule,
            "journal_id": ";".join(x["journal_id"] for x in g) if isinstance(g, list) else (g["journal_id"] if g else ""),
            "book_date": (g[0] if isinstance(g, list) else g)["date"] if g else "",
            "book_narration": (f"{len(g)} receipts" if isinstance(g, list) else g["narration"]) if g else "",
            "bank_line": ";".join(str(x["line"]) for x in bl) if isinstance(bl, list) else (bl["line"] if bl else ""),
            "bank_date": (bl[0] if isinstance(bl, list) else bl)["date"] if bl else "",
            "bank_narration": (" + ".join(x["narration"] for x in bl) if isinstance(bl, list) else bl["narration"]) if bl else "",
            "amount_paise": amount,
            "book_signed_paise": book_signed,   # in books only: + receipt, - payment
            "bank_signed_paise": bank_signed,   # in bank only:  + credit,  - debit
            "reason": reason,
        })

    open_bank = list(bank)

    def same_amount(g, bl):
        return g["in"] == bl["cr"] and g["out"] == bl["dr"]

    # Pass 1 - same reference (UTR / cheque no) and same amount.
    left = []
    for g in books:
        bl = next((b for b in open_bank if g["ref"] and b["ref"] == g["ref"] and same_amount(g, b)), None)
        if bl:
            open_bank.remove(bl)
            add("Matched", "P1 reference", g, bl, amount=g["in"] or g["out"])
        else:
            left.append(g)

    # Pass 2 - no reference in books: one bank line with same amount within the date window.
    books_left, left = left, []
    for g in books_left:
        cands = [b for b in open_bank if same_amount(g, b)
                 and abs((b["date"] - g["date"]).days) <= DATE_WINDOW]
        if len(cands) == 1:
            bl = cands[0]
            open_bank.remove(bl)
            add("Suggested (AI)", "P2 amount + date", g, bl,
                f"Same amount, {abs((bl['date'] - g['date']).days)} day(s) apart, but bank narration "
                f"'{bl['narration'][:40]}' does not clearly name {g['party']}. Matched on amount within the "
                f"{DATE_WINDOW}-day window; confirm before accepting.",
                amount=g["in"] or g["out"])
        else:
            left.append(g)

    # Pass 3 - many-to-one: several UPI receipts = one bank credit.
    upi = [g for g in left if g["mode"] == "UPI"]
    for bl in [b for b in open_bank if b["cr"] > 0]:
        group = [g for g in upi if timedelta(0) <= bl["date"] - g["date"] <= timedelta(days=BATCH_WINDOW)]
        if group and sum(g["in"] for g in group) == bl["cr"]:
            open_bank.remove(bl)
            for g in group:
                left.remove(g)
                upi.remove(g)
            add("Many-to-one match", "P3 UPI batch", group, bl,
                f"One bank credit settles {len(group)} UPI receipts; totals agree", amount=bl["cr"])

    # Pass 4a - left in books only: timing differences.
    for g in left:
        if g["mode"] == "CHQ" and g["out"]:
            reason = "Cheque issued, not yet presented to bank: show in BRS"
        elif g["in"]:
            reason = "Deposit in books not yet credited by bank: show in BRS"
        else:
            reason = "Payment in books not yet debited by bank: investigate"
        add("Reconciling item", "P4 books only", g, None, reason, amount=g["in"] or g["out"],
            book_signed=g["in"] - g["out"])

    # Pass 4b - left in bank only: propose a journal entry.
    charges = [b for b in open_bank if "CHRG" in b["narration"].upper()]
    for day in sorted({b["date"] for b in charges}):
        grp = [b for b in charges if b["date"] == day]
        base = sum(b["dr"] for b in grp if not any(t in b["narration"].upper() for t in ("CGST", "SGST", "IGST")))
        heads = {t: sum(b["dr"] for b in grp if t in b["narration"].upper()) for t in ("CGST", "SGST", "IGST")}
        total = sum(b["dr"] for b in grp)
        je = f"Dr Bank Charges {base / 100:,.0f}" + "".join(
            f", Dr Input {t} {v / 100:,.0f}" for t, v in heads.items() if v) + f" / Cr Bank {total / 100:,.0f}"
        add("Propose JE", "P4 bank only", None, grp,
            f"Bank charges with GST not booked: {je}", amount=total, bank_signed=-total)
    for bl in [b for b in open_bank if b not in charges]:
        add("Propose JE", "P4 bank only", None, bl, classify_bank_only(bl["narration"]),
            amount=bl["cr"] or bl["dr"], bank_signed=bl["cr"] - bl["dr"])
    return books, bank, results


def brs(con, bank, results):
    """Bank Reconciliation Statement, from bank balance to books balance. Difference must be 0."""
    book_bal = con.execute(f"""SELECT SUM(debit_paise) - SUM(credit_paise) FROM gl_entries
                               WHERE account = '{BANK}' AND date <= DATE '2026-11-30'""").fetchone()[0]
    bank_bal = bank[-1]["balance"]
    lines = [("Balance as per bank statement, 30 Nov 2026", bank_bal)]
    running = bank_bal
    for r in results:
        if r["bucket"] == "Reconciling item":          # in books, not yet in bank
            amt = r["book_signed_paise"]               # cheque issued: books lower -> less
            what = "cheque issued, not presented" if amt < 0 else "deposit not yet credited"
            lines.append((("Add: " if amt > 0 else "Less: ") + f"{what} - {r['book_narration']}", amt))
            running += amt
        elif r["bucket"] == "Propose JE":              # in bank, not yet in books
            amt = -r["bank_signed_paise"]              # interest credited: bank higher -> less
            what = "credited by bank, not in books" if amt < 0 else "debited by bank, not in books"
            name = "Bank charges + GST" if ";" in str(r["bank_line"]) else r["bank_narration"][:45]
            lines.append((("Add: " if amt > 0 else "Less: ") + f"{what} - {name}", amt))
            running += amt
    lines.append(("Balance as per books, 30 Nov 2026", book_bal))
    return lines, running - book_bal


def score(con, results):
    key_rows = rows(con, "SELECT * FROM answer_key WHERE module = 'Bank' ORDER BY error_id")
    out, caught = [], 0
    for k in key_rows:
        ref = k["record_ref"]
        if ref.startswith("J"):
            hits = [r for r in results if ref in r["journal_id"].split(";")]
        else:  # e.g. "30-11-2026 CHRG" -> bank date + word in narration
            day, word = ref.split(" ", 1)
            hits = [r for r in results if r["bank_date"] and r["bank_date"].strftime("%d-%m-%Y") == day
                    and word.split()[0] in r["bank_narration"].upper()]
        got = {r["bucket"] for r in hits}
        ok = k["expected_bucket"] in got
        caught += ok
        out.append(f"  [{'OK  ' if ok else 'MISS'}] {k['error_id']} {k['error_type']:<46} "
                   f"expected {k['expected_bucket']:<18} got {', '.join(sorted(got)) or 'nothing'}")
    return caught, len(key_rows), out


def main():
    ap = argparse.ArgumentParser(description="CloseDesk bank reconciliation")
    ap.add_argument("--db", default="closedesk.duckdb")
    ap.add_argument("--out", default="out")
    args = ap.parse_args()

    con = duckdb.connect(args.db)
    books, bank, results = reconcile(con)

    out = Path(args.out)
    out.mkdir(exist_ok=True)
    with open(out / "bank_reco.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(results[0].keys()))
        w.writeheader()
        w.writerows(results)
    con.execute("DROP TABLE IF EXISTS bank_reco")
    con.execute("CREATE TABLE bank_reco AS SELECT * FROM read_csv_auto(?, header=true, all_varchar=true)",
                [str(out / "bank_reco.csv")])

    print(f"Bank reconciliation Nov 2026: {len(books)} book entries, {len(bank)} bank lines\n")
    counts = {}
    for r in results:
        counts[r["bucket"]] = counts.get(r["bucket"], 0) + 1
    for b in ("Matched", "Suggested (AI)", "Many-to-one match", "Reconciling item", "Propose JE"):
        print(f"  {b:<18} {counts.get(b, 0):>4}")

    lines, diff = brs(con, bank, results)
    with open(out / "brs.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["particulars", "amount_rupees"])
        for label, amt in lines:
            w.writerow([label, f"{amt / 100:.2f}"])
    print("\nBank Reconciliation Statement")
    for label, amt in lines:
        print(f"  {label[:62]:<62} {amt / 100:>16,.2f}")
    print(f"  {'Difference (must be zero)':<62} {diff / 100:>16,.2f}")

    caught, total, score_lines = score(con, results)
    print(f"\nScore vs answer key: caught {caught} of {total} planted bank errors")
    print("\n".join(score_lines))
    con.close()
    if diff != 0:
        raise SystemExit("BRS does not reconcile")


if __name__ == "__main__":
    main()
