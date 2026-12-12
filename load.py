"""
CloseDesk - Component 2: data store
===================================

Loads every file from data/ into one DuckDB database (closedesk.duckdb),
then runs tie-out checks so we know nothing was lost or changed on the way in.

Plain English:
  * DuckDB is a database that lives in one file - like an Excel workbook,
    but you ask it questions in SQL instead of using formulas.
  * Each CSV becomes one table. The GSTR-2B JSON (nested: supplier -> invoices)
    is flattened into simple rows, one row per invoice.
  * Money stays in paise (whole numbers).

Run:
  python load.py                  # reads data/, writes closedesk.duckdb
  python load.py --data data_hard --db closedesk_hard.duckdb
"""

import argparse
import json
from pathlib import Path

import duckdb  # pip install duckdb


def to_paise(rupees: float) -> int:
    """2B JSON shows rupees like 1234.56 -> 123456 paise (rounded, no float error)."""
    return int(round(rupees * 100))


def flatten_2b(path: Path, period: str):
    """Turn the nested 2B JSON into two flat lists: invoices (b2b) and credit/debit notes (cdnr)."""
    doc = json.loads(path.read_text())["data"]["docdata"]
    invoices, notes = [], []
    for supplier in doc.get("b2b", []):              # one block per supplier GSTIN
        for inv in supplier["inv"]:                   # that supplier's invoices
            invoices.append((period, supplier["ctin"], supplier["trdnm"], inv["inum"], inv["dt"],
                             inv["pos"], to_paise(inv["txval"]), to_paise(inv["igst"]),
                             to_paise(inv["cgst"]), to_paise(inv["sgst"]), inv["itcavl"]))
    for supplier in doc.get("cdnr", []):
        for nt in supplier["nt"]:
            notes.append((period, supplier["ctin"], supplier["trdnm"], nt["ntnum"], nt["dt"], nt["typ"],
                          to_paise(nt["txval"]), to_paise(nt["igst"]),
                          to_paise(nt["cgst"]), to_paise(nt["sgst"])))
    return invoices, notes


def load(data: Path, db_path: Path):
    if db_path.exists():
        db_path.unlink()                              # start fresh every run
    con = duckdb.connect(str(db_path))

    # 1. Each CSV -> one table. DuckDB reads the header and guesses column types.
    csv_tables = {
        "suppliers": "suppliers.csv",
        "purchase_register": "purchase_register.csv",
        "bank_statement": "bank_statement_nov.csv",
        "gl_entries": "gl_entries.csv",
        "budget": "budget_nov.csv",
        "answer_key": "answer_key.csv",
    }
    for table, file in csv_tables.items():
        con.execute(f"CREATE TABLE {table} AS SELECT * FROM read_csv_auto(?, header=true)",
                    [str(data / file)])

    # Trial balances: one table with a 'period' column instead of two tables.
    con.execute("CREATE TABLE trial_balance (period VARCHAR, account VARCHAR, "
                "debit_paise BIGINT, credit_paise BIGINT)")
    for period in ("oct", "nov"):
        con.execute("INSERT INTO trial_balance SELECT ?, account, debit_paise, credit_paise "
                    "FROM read_csv_auto(?, header=true)", [period, str(data / f"trial_balance_{period}.csv")])

    # 2. GSTR-2B JSON -> two flat tables.
    con.execute("""CREATE TABLE gstr2b (period VARCHAR, supplier_gstin VARCHAR, supplier_name VARCHAR,
                   invoice_no VARCHAR, invoice_date VARCHAR, place_of_supply VARCHAR,
                   taxable_paise BIGINT, igst_paise BIGINT, cgst_paise BIGINT, sgst_paise BIGINT,
                   itc_available VARCHAR)""")
    con.execute("""CREATE TABLE gstr2b_notes (period VARCHAR, supplier_gstin VARCHAR, supplier_name VARCHAR,
                   note_no VARCHAR, note_date VARCHAR, note_type VARCHAR,
                   taxable_paise BIGINT, igst_paise BIGINT, cgst_paise BIGINT, sgst_paise BIGINT)""")
    for period, file in (("2026-11", "gstr2b_nov.json"), ("2026-12", "gstr2b_dec.json")):
        invoices, notes = flatten_2b(data / file, period)
        if invoices:
            con.executemany("INSERT INTO gstr2b VALUES (?,?,?,?,?,?,?,?,?,?,?)", invoices)
        if notes:
            con.executemany("INSERT INTO gstr2b_notes VALUES (?,?,?,?,?,?,?,?,?,?)", notes)
    # 2B dates arrive as dd-mm-yyyy text; store a real date too, for date maths later.
    con.execute("ALTER TABLE gstr2b ADD COLUMN inv_date DATE")
    con.execute("UPDATE gstr2b SET inv_date = strptime(invoice_date, '%d-%m-%Y')")
    return con


def tie_out(con, data: Path):
    """Prove the database matches the files. Returns a list of (check name, passed)."""
    q = lambda sql: con.execute(sql).fetchone()[0]
    results = []

    # a. Row counts: every CSV row arrived.
    for table, file in [("suppliers", "suppliers.csv"), ("purchase_register", "purchase_register.csv"),
                        ("bank_statement", "bank_statement_nov.csv"), ("gl_entries", "gl_entries.csv"),
                        ("answer_key", "answer_key.csv")]:
        file_rows = sum(1 for _ in open(data / file, encoding="utf-8")) - 1
        results.append((f"{table}: {file_rows} rows in file = rows in table",
                        q(f"SELECT COUNT(*) FROM {table}") == file_rows))

    # b. 2B: every invoice in the JSON arrived, and taxable totals match the JSON.
    for period, file in (("2026-11", "gstr2b_nov.json"), ("2026-12", "gstr2b_dec.json")):
        invoices, _ = flatten_2b(data / file, period)
        n = q(f"SELECT COUNT(*) FROM gstr2b WHERE period = '{period}'")
        t = q(f"SELECT COALESCE(SUM(taxable_paise), 0) FROM gstr2b WHERE period = '{period}'")
        results.append((f"2B {period}: invoice count and taxable total match JSON",
                        n == len(invoices) and t == sum(i[6] for i in invoices)))

    # c. Trial balance tallies (debits = credits) for both months.
    for period in ("oct", "nov"):
        diff = q(f"SELECT SUM(debit_paise) - SUM(credit_paise) FROM trial_balance WHERE period = '{period}'")
        results.append((f"Trial balance {period} tallies", diff == 0))

    # d. Trial balance file = what the GL adds up to (no ledger lost).
    mismatches = q("""
        WITH gl AS (SELECT account, SUM(debit_paise) - SUM(credit_paise) AS bal
                    FROM gl_entries GROUP BY account),
             tb AS (SELECT account, debit_paise - credit_paise AS bal
                    FROM trial_balance WHERE period = 'nov')
        SELECT COUNT(*) FROM gl FULL OUTER JOIN tb USING (account)
        WHERE COALESCE(gl.bal, 0) <> COALESCE(tb.bal, 0)""")
    results.append(("Nov trial balance = sum of GL, account by account", mismatches == 0))

    # e. Bank statement running balance is consistent row by row.
    bad_rows = q("""
        WITH s AS (SELECT *, ROW_NUMBER() OVER () AS rn FROM bank_statement)
        SELECT COUNT(*) FROM s a JOIN s b ON b.rn = a.rn + 1
        WHERE a.balance + b.cr - b.dr <> b.balance""")
    results.append(("Bank statement running balance consistent", bad_rows == 0))

    # f. Purchase register expense totals = GL expense postings from purchases.
    diff = q("""
        SELECT COUNT(*) FROM (
          SELECT expense_account AS account, SUM(taxable_paise) AS pr FROM purchase_register GROUP BY 1) p
        JOIN (
          SELECT account, SUM(debit_paise) AS gl FROM gl_entries
          WHERE narration LIKE 'Purchase %' GROUP BY 1) g USING (account)
        WHERE p.pr <> g.gl""")
    results.append(("Purchase register = GL purchase postings, by expense account", diff == 0))
    return results


def main():
    ap = argparse.ArgumentParser(description="CloseDesk data store loader")
    ap.add_argument("--data", default="data")
    ap.add_argument("--db", default="closedesk.duckdb")
    args = ap.parse_args()

    data, db = Path(args.data), Path(args.db)
    con = load(data, db)
    print(f"Loaded {data}/ into {db}\n")
    for (table,) in con.execute("SELECT table_name FROM information_schema.tables ORDER BY 1").fetchall():
        print(f"  {table:<20} {con.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]:>6} rows")
    print()
    results = tie_out(con, data)
    for name, ok in results:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}")
    con.close()
    if not all(ok for _, ok in results):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
