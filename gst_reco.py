"""
CloseDesk - Component 3: GST reconciliation engine (GSTR-2B vs purchase register)
=================================================================================

Matches every November purchase invoice in the books against GSTR-2B and puts
each one in a bucket, the way a CA would tick them off:

  Exact          same supplier, same invoice, amounts within Rs 1
  Suggested      very likely the same invoice, but something small is off
                 (e.g. one wrong character in the GSTIN) - a human confirms
  Mismatch       same invoice, but amount or tax head differs
  Duplicate      the same invoice booked twice in the books
  Only in Books  in books, not in Nov 2B (late filing -> ITC deferred, or missing)
  Only in 2B     in 2B, not in books (unbooked invoice or credit note)

The matching runs in PASSES, strictest first. Each pass only looks at what
the earlier passes left unmatched - like ticking easy items first.

No AI here: every rule is plain code, so every result can be explained.

Run:
  python gst_reco.py                       # uses closedesk.duckdb, writes out/gst_reco.csv
  python gst_reco.py --db closedesk_hard.duckdb --out out_hard
"""

import argparse
import csv
import re
from pathlib import Path

import duckdb

HEADS = ("igst_paise", "cgst_paise", "sgst_paise")
TOLERANCE = 100        # Rs 1 in paise: differences up to this are treated as rounding
PERIOD = "2026-11"     # the month being closed
NEXT_PERIOD = "2026-12"


# ---------------------------------------------------------------------------
# Invoice number cleaning
# ---------------------------------------------------------------------------
def normalise(inv_no: str) -> str:
    """'KRI/0045/26-27', 'KRI-45', 'kri 0045' -> 'KRI45'.

    Steps: uppercase; drop a financial-year suffix like /26-27; drop every
    character that isn't a letter or digit; drop leading zeros in each number.
    """
    s = inv_no.upper().strip()
    s = re.sub(r"[/\-\s]*\d{2}-?\d{2}$", "", s) if re.search(r"\d{2}-\d{2}$", s) else s
    s = re.sub(r"[^A-Z0-9]", " ", s)
    parts = [p.lstrip("0") or "0" if p.isdigit() else p for p in s.split()]
    return "".join(parts)


def chars_different(a: str, b: str) -> int:
    """How many positions differ between two GSTINs of the same length."""
    if len(a) != len(b):
        return 99
    return sum(1 for x, y in zip(a, b) if x != y)


def tax(r) -> int:
    return r["igst_paise"] + r["cgst_paise"] + r["sgst_paise"]


# ---------------------------------------------------------------------------
# Load what we need from the database
# ---------------------------------------------------------------------------
def rows(con, sql):
    cur = con.execute(sql)
    cols = [c[0] for c in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def reconcile(con):
    books = rows(con, f"""SELECT * FROM purchase_register
                          WHERE strftime(invoice_date, '%Y-%m') = '{PERIOD}' ORDER BY pr_id""")
    twob = rows(con, f"SELECT * FROM gstr2b WHERE period = '{PERIOD}'")
    twob_next = rows(con, f"SELECT * FROM gstr2b WHERE period = '{NEXT_PERIOD}'")
    notes = rows(con, f"SELECT * FROM gstr2b_notes WHERE period = '{PERIOD}'")

    for r in books + twob + twob_next:
        r["key"] = normalise(r["invoice_no"])

    results = []

    def add(bucket, rule, b=None, g=None, reason="", itc_at_risk=0, itc_unclaimed=0):
        results.append({
            "bucket": bucket, "rule": rule,
            "pr_id": b["pr_id"] if b else "",
            "invoice_no_books": b["invoice_no"] if b else "",
            "invoice_no_2b": g["invoice_no"] if g else "",
            "gstin_books": b["supplier_gstin"] if b else "",
            "gstin_2b": g["supplier_gstin"] if g else "",
            "supplier": (b or g)["supplier_name"],
            "taxable_books": b["taxable_paise"] if b else "",
            "taxable_2b": g["taxable_paise"] if g else "",
            "tax_books": tax(b) if b else "",
            "tax_2b": tax(g) if g else "",
            "itc_at_risk_paise": itc_at_risk,
            "itc_unclaimed_paise": itc_unclaimed,
            "reason": reason,
        })

    # Pass 0 - duplicates in books: same GSTIN + same cleaned invoice number twice.
    seen, open_books = {}, []
    for b in books:
        k = (b["supplier_gstin"], b["key"])
        if k in seen:
            add("Duplicate", "P0 duplicate", b, None,
                f"Same invoice already booked as {seen[k]['pr_id']}", itc_at_risk=tax(b))
        else:
            seen[k] = b
            open_books.append(b)

    open_2b = list(twob)

    def take_2b(pred):
        for g in open_2b:
            if pred(g):
                open_2b.remove(g)
                return g
        return None

    # Pass 1 - same GSTIN + same cleaned invoice number. Then compare amounts.
    still_open = []
    for b in open_books:
        g = take_2b(lambda g: g["supplier_gstin"] == b["supplier_gstin"] and g["key"] == b["key"])
        if not g:
            still_open.append(b)
            continue
        rule = "P1 exact" if g["invoice_no"] == b["invoice_no"] else "P1 cleaned invoice no"
        d_taxable = b["taxable_paise"] - g["taxable_paise"]
        heads_swapped = (b["igst_paise"] > 0) != (g["igst_paise"] > 0)
        if heads_swapped:
            add("Mismatch", rule, b, g, "Tax head differs: books "
                + ("IGST" if b["igst_paise"] else "CGST+SGST") + ", 2B "
                + ("IGST" if g["igst_paise"] else "CGST+SGST") + " - reclassify", itc_at_risk=tax(b))
        elif abs(d_taxable) > TOLERANCE or any(abs(b[h] - g[h]) > TOLERANCE for h in HEADS):
            diffs = [f"taxable {'higher' if d_taxable > 0 else 'lower'} in books by Rs {abs(d_taxable) / 100:,.2f}"] \
                if abs(d_taxable) > TOLERANCE else []
            diffs += [f"{h[:4].upper()} differs by Rs {(b[h] - g[h]) / 100:,.2f}"
                      for h in HEADS if abs(b[h] - g[h]) > TOLERANCE]
            add("Mismatch", rule, b, g, ("; ".join(diffs)[:1].upper() + "; ".join(diffs)[1:]) + " - check invoice copy",
                itc_at_risk=max(tax(b) - tax(g), 0))
        else:
            note = "" if rule == "P1 exact" else "Invoice number written differently"
            if d_taxable:
                note = (note + "; " if note else "") + f"Rounding difference Rs {abs(d_taxable) / 100:.2f}"
            add("Exact", rule, b, g, note)

    # Pass 2 - GSTIN off by one character, same invoice and amount -> Suggested.
    open_books, still_open = still_open, []
    for b in open_books:
        g = take_2b(lambda g: chars_different(g["supplier_gstin"], b["supplier_gstin"]) == 1
                    and g["key"] == b["key"]
                    and abs(g["taxable_paise"] - b["taxable_paise"]) <= TOLERANCE)
        if g:
            add("Suggested", "P2 GSTIN typo", b, g,
                "GSTIN differs by one character; correct the supplier master", itc_at_risk=tax(b))
        else:
            still_open.append(b)

    # Pass 3 - not in Nov 2B but in next month's 2B -> supplier filed late.
    for b in still_open:
        late = next((g for g in twob_next
                     if g["supplier_gstin"] == b["supplier_gstin"] and g["key"] == b["key"]), None)
        if late:
            add("Only in Books", "P3 filed late", b, late,
                "Supplier filed late: appears in Dec 2B; claim ITC in Dec", itc_at_risk=0)
        else:
            add("Only in Books", "P3 not in 2B", b, None,
                "Not in Nov or Dec 2B; chase supplier before claiming ITC", itc_at_risk=tax(b))

    # Pass 4 - whatever is left in 2B was never booked.
    for g in open_2b:
        add("Only in 2B", "P4 not booked", None, g,
            f"In 2B but not in books; ITC Rs {tax(g) / 100:,.2f} available if genuine - check with purchase team",
            itc_unclaimed=tax(g))
    for n in notes:
        n["invoice_no"] = n["note_no"]
        add("Only in 2B", "P4 credit note", None, n,
            f"Credit note in 2B not booked; reverse ITC Rs {tax(n) / 100:,.2f}", itc_at_risk=tax(n))
    return results


# ---------------------------------------------------------------------------
# Score against the answer key
# ---------------------------------------------------------------------------
def score(con, results):
    key_rows = rows(con, "SELECT * FROM answer_key WHERE module = 'GST' ORDER BY error_id")
    lines, caught = [], 0
    for k in key_rows:
        refs = k["record_ref"].split("+")
        hits = [r for r in results
                if r["pr_id"] in refs or r["invoice_no_2b"] in refs or r["invoice_no_books"] in refs]
        got = {r["bucket"] for r in hits}
        ok = k["expected_bucket"] in got
        caught += ok
        lines.append(f"  [{'OK  ' if ok else 'MISS'}] {k['error_id']} {k['error_type']:<42} "
                     f"expected {k['expected_bucket']:<14} got {', '.join(sorted(got)) or 'nothing'}")
    planted = {ref for k in key_rows for ref in k["record_ref"].split("+")}
    noise = [r for r in results if r["bucket"] != "Exact"
             and not ({r["pr_id"], r["invoice_no_2b"], r["invoice_no_books"]} & planted)]
    return caught, len(key_rows), noise, lines


def main():
    ap = argparse.ArgumentParser(description="CloseDesk GST reconciliation")
    ap.add_argument("--db", default="closedesk.duckdb")
    ap.add_argument("--out", default="out")
    args = ap.parse_args()

    con = duckdb.connect(args.db)
    results = reconcile(con)

    # Save results: CSV for Excel, and a table in the database for later components.
    out = Path(args.out)
    out.mkdir(exist_ok=True)
    with open(out / "gst_reco.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(results[0].keys()))
        w.writeheader()
        w.writerows(results)
    con.execute("DROP TABLE IF EXISTS gst_reco")
    con.execute("CREATE TABLE gst_reco AS SELECT * FROM read_csv_auto(?, header=true, all_varchar=true)",
                [str(out / "gst_reco.csv")])

    # Summary by bucket
    print(f"GST reconciliation {PERIOD}  ({len(results)} lines)\n")
    buckets = {}
    for r in results:
        b = buckets.setdefault(r["bucket"], [0, 0, 0])
        b[0] += 1
        b[1] += r["itc_at_risk_paise"]
        b[2] += r["itc_unclaimed_paise"]
    for name in ("Exact", "Suggested", "Mismatch", "Duplicate", "Only in Books", "Only in 2B"):
        n, risk, unclaimed = buckets.get(name, [0, 0, 0])
        print(f"  {name:<14} {n:>4} lines   ITC at risk Rs {risk / 100:>12,.2f}"
              f"   unclaimed Rs {unclaimed / 100:>10,.2f}")

    caught, total, noise, lines = score(con, results)
    print(f"\nScore vs answer key: caught {caught} of {total} planted GST errors")
    print("\n".join(lines))
    print(f"\nFalse alarms (non-Exact lines not in answer key): {len(noise)}")
    for r in noise:
        print(f"  {r['bucket']}: {r['pr_id'] or r['invoice_no_2b']} - {r['reason']}")
    con.close()


if __name__ == "__main__":
    main()
