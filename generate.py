"""
CloseDesk - Component 1: synthetic data generator
=================================================

Builds a fake Indian SME ("Sahyadri Packaging Pvt Ltd", Maharashtra) for
Oct and Nov 2026, then deliberately plants 20 known errors and writes an
answer key so every later component can be scored.

How it works (plain English):
  1. Build a CLEAN company where everything ties out.
  2. Break it on purpose - each "plant_*" function changes one record and
     writes one row to answer_key.csv.
  3. Build the ledgers (GL, trial balance) and bank statement from the
     final data, then run self-checks.

Rules:
  * Money is stored as whole paise (integers). No floats in calculations.
  * Same seed -> exactly the same files every run.
  * Standard library only - nothing to install.

Run:
  python generate.py                 # main dataset  -> data/
  python generate.py --seed 7 --out data_hard   # separate scoring set
"""

import argparse
import csv
import hashlib
import json
import random
from datetime import date, timedelta
from pathlib import Path

# ---------------------------------------------------------------------------
# Basic settings
# ---------------------------------------------------------------------------
COMPANY_NAME = "Sahyadri Packaging Pvt Ltd"
HOME_STATE = "27"  # Maharashtra
FY = "26-27"
OCT_START, OCT_END = date(2026, 10, 1), date(2026, 10, 31)
NOV_START, NOV_END = date(2026, 11, 1), date(2026, 11, 30)

STATES = {"27": "Maharashtra", "29": "Karnataka", "24": "Gujarat",
          "07": "Delhi", "33": "Tamil Nadu", "09": "Uttar Pradesh"}

BANK = "Bank - HDFC Current A/c"
PAYABLES = "Trade Payables"
RECEIVABLES = "Trade Receivables"
TDS_PAYABLE = "TDS Payable"

# New Income-tax Act 2025 numbering with old section in brackets.
# VERIFY against the bare Act before showing this to anyone.
TDS_CONTRACT = "393(1) [old 194C]"
TDS_PROF = "393(1) [old 194J]"
TDS_RENT = "393(1) [old 194-I]"
TDS_SALARY = "392 [old 192]"

GST_CHARS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def gstin_checksum(first14: str) -> str:
    """15th character of a GSTIN (official check-digit method)."""
    total = 0
    for i, ch in enumerate(first14):
        v = GST_CHARS.index(ch) * (1 if i % 2 == 0 else 2)
        total += v // 36 + v % 36
    return GST_CHARS[(36 - total % 36) % 36]


def pct_of(paise: int, rate_x100: int) -> int:
    """paise * rate / 100, rounded half-up. rate_x100: 18% -> 1800, 2.5% -> 250."""
    return (paise * rate_x100 + 5000) // 10000


def round_rupee(paise: int) -> int:
    return (paise + 50) // 100 * 100


def rupees(paise: int) -> float:
    """Only for output files that real systems write in rupees (2B JSON)."""
    return round(paise / 100, 2)


def ddmmyyyy(d: date) -> str:
    return d.strftime("%d-%m-%Y")


# ---------------------------------------------------------------------------
# Generator
# ---------------------------------------------------------------------------
class Generator:
    def __init__(self, seed: int):
        self.rng = random.Random(seed)
        self.answer_key = []
        self.gl = []
        self.journal_no = 0
        self.used_invoices = set()
        self.gst_delta_taxable = 0   # expected (books - 2B) taxable, Nov b2b
        self.gst_delta_tax = 0       # expected (books - 2B) tax, Nov b2b
        self.bank_only = []          # lines in bank but not in books
        self.not_in_bank = set()     # GL journal ids not in bank statement
        self.bank_overrides = {}     # journal id -> custom bank narration/ref
        self.upi_batch = []          # journal ids combined into one bank line
        self.company_gstin = self.make_gstin(HOME_STATE, "C")

    # ---- identities -------------------------------------------------------
    def make_pan(self, holder: str) -> str:
        L = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
        r = self.rng
        return ("".join(r.choice(L) for _ in range(3)) + holder + r.choice(L)
                + f"{r.randint(0, 9999):04d}" + r.choice(L))

    def make_gstin(self, state: str, holder: str = "C") -> str:
        first14 = state + self.make_pan(holder) + "1Z"
        return first14 + gstin_checksum(first14)

    def company_name(self, used: set, suffixes) -> str:
        first = ["Shree", "Om", "Mahalaxmi", "Kaveri", "Sai", "Ganesh",
                 "Narmada", "Vardhman", "Shakti", "Siddhi", "Balaji",
                 "Ambika", "Krishna", "Patel", "Mehta", "Desai", "Rathi",
                 "Agarwal", "Kulkarni", "Joshi", "Shah", "Reddy", "Iyer",
                 "Gupta", "Jain", "Bansal", "Kapoor", "Nair", "Sinha"]
        mid = ["Polymers", "Paper", "Packaging", "Industries", "Traders",
               "Logistics", "Enterprises", "Converters", "Chemicals",
               "Plastics", "Corrugators", "Solutions"]
        while True:
            n = f"{self.rng.choice(first)} {self.rng.choice(mid)} {self.rng.choice(suffixes)}"
            if n not in used:
                used.add(n)
                return n

    # ---- masters ----------------------------------------------------------
    def build_suppliers(self):
        # (category, expense account, GST rate %, count, min/max taxable Rs,
        #  invoices per month, TDS section, TDS rate x100)
        plan = [
            ("raw_material", "Purchases - Raw Material", 18, 16, 40000, 250000, 5, None, 0),
            ("packing", "Purchases - Packing Material", 5, 8, 10000, 80000, 5, None, 0),
            ("freight", "Freight Inward", 5, 5, 5000, 40000, 6, TDS_CONTRACT, 200),
            ("professional", "Professional Fees", 18, 4, 30000, 90000, 1, TDS_PROF, 1000),
            ("repairs", "Repairs & Maintenance", 18, 3, 8000, 25000, 2, TDS_CONTRACT, 200),
            ("software", "Software Subscriptions", 18, 2, 5000, 20000, 1, None, 0),
            ("telecom", "Telephone & Internet", 18, 2, 4000, 9000, 1, None, 0),
        ]
        used = set()
        self.suppliers = []
        for cat, acct, rate, count, lo, hi, per_month, tds_sec, tds_rate in plan:
            for _ in range(count):
                state = HOME_STATE if self.rng.random() < 0.6 else self.rng.choice(
                    [s for s in STATES if s != HOME_STATE])
                name = self.company_name(used, ["Pvt Ltd", "LLP", "& Co", "Ltd"])
                self.suppliers.append({
                    "supplier_id": f"S{len(self.suppliers) + 1:03d}",
                    "name": name,
                    "gstin": self.make_gstin(state, "C"),
                    "state_code": state,
                    "state": STATES[state],
                    "category": cat,
                    "expense_account": acct,
                    "gst_rate": rate,
                    "lo": lo, "hi": hi, "per_month": per_month,
                    "tds_section": tds_sec or "",
                    "tds_rate_x100": tds_rate,
                    "msme_category": "",
                    "is_trader": "N",
                    "payment_terms_days": self.rng.choice([30, 30, 45, 60]),
                    "prefix": "".join(w[0] for w in name.split()[:2]).upper()
                              + self.rng.choice("ABCDEFGHJKLMNPRSTUVWXYZ"),
                })
        # make sure at least one raw-material supplier is inter-state (error 7)
        raw = [s for s in self.suppliers if s["category"] == "raw_material"]
        if all(s["state_code"] == HOME_STATE for s in raw):
            s = raw[-1]
            s["state_code"] = "29"
            s["state"] = STATES["29"]
            s["gstin"] = self.make_gstin("29", "C")
        # MSME tags on goods suppliers (index order is deterministic)
        goods = [s for s in self.suppliers if s["category"] in ("raw_material", "packing")]
        tags = [("micro", "N"), ("micro", "N"), ("micro", "Y"),
                ("small", "N"), ("small", "N"), ("medium", "N")]
        for s, (cat, trader) in zip(goods[2:8], tags):
            s["msme_category"], s["is_trader"] = cat, trader
            if cat in ("micro", "small"):
                s["payment_terms_days"] = 30  # MSMED Act: max 45 days

        used = set()
        self.customers = []
        for i in range(20):
            state = HOME_STATE if self.rng.random() < 0.5 else self.rng.choice(
                [s for s in STATES if s != HOME_STATE])
            self.customers.append({
                "customer_id": f"C{i + 1:03d}",
                "name": self.company_name(used, ["Foods Pvt Ltd", "Pharma Ltd",
                                                 "FMCG LLP", "Exports", "Retail Pvt Ltd"]),
                "state_code": state,
            })

    # ---- purchases --------------------------------------------------------
    def tax_split(self, taxable: int, rate: int, inter_state: bool):
        if inter_state:
            return pct_of(taxable, rate * 100), 0, 0
        half = pct_of(taxable, rate * 50)
        return 0, half, half

    def new_invoice(self, s, inv_date: date, taxable: int, seq: int):
        inter = s["state_code"] != HOME_STATE
        igst, cgst, sgst = self.tax_split(taxable, s["gst_rate"], inter)
        tds = round_rupee(pct_of(taxable, s["tds_rate_x100"])) if s["tds_rate_x100"] else 0
        return {
            "pr_id": "",
            "invoice_no": f"{s['prefix']}/{seq:04d}/{FY}",
            "invoice_date": inv_date,
            "supplier_id": s["supplier_id"],
            "supplier_name": s["name"],
            "supplier_gstin": s["gstin"],
            "place_of_supply": s["state_code"],
            "expense_account": s["expense_account"],
            "gst_rate": s["gst_rate"],
            "taxable_paise": taxable,
            "igst_paise": igst, "cgst_paise": cgst, "sgst_paise": sgst,
            "total_paise": taxable + igst + cgst + sgst,
            "tds_section": s["tds_section"] if tds else "",
            "tds_paise": tds,
            "payment_date": None,
        }

    def build_purchases(self):
        self.purchases = []
        for s in self.suppliers:
            seq = self.rng.randint(20, 120)
            for start, end in ((OCT_START, OCT_END), (NOV_START, NOV_END)):
                n = max(1, s["per_month"] + self.rng.randint(-1, 1))
                days = sorted(self.rng.randint(0, (end - start).days - 2) for _ in range(n))
                for d in days:
                    seq += 1
                    taxable = self.rng.randint(s["lo"], s["hi"]) * 100
                    self.purchases.append(self.new_invoice(s, start + timedelta(days=d), taxable, seq))
            s["next_seq"] = seq + 1
        self.purchases.sort(key=lambda p: (p["invoice_date"], p["supplier_id"]))
        for i, p in enumerate(self.purchases, 1):
            p["pr_id"] = f"PR{i:04d}"
        # default payment dates
        sup = {s["supplier_id"]: s for s in self.suppliers}
        for p in self.purchases:
            terms = sup[p["supplier_id"]]["payment_terms_days"]
            jitter = self.rng.randint(-5, 0) if terms <= 30 else self.rng.randint(-5, 3)
            p["payment_date"] = p["invoice_date"] + timedelta(days=terms + jitter)

    def pick(self, month_start, cond):
        pool = [p for p in self.purchases
                if p["invoice_date"] >= month_start
                and p["invoice_date"] <= (OCT_END if month_start == OCT_START else NOV_END)
                and p["pr_id"] not in self.used_invoices and cond(p)]
        p = self.rng.choice(pool)
        self.used_invoices.add(p["pr_id"])
        return p

    def key(self, **row):
        row["error_id"] = f"E{len(self.answer_key) + 1:02d}"
        self.answer_key.append(row)

    # ---- errors that must exist in BOTH books and 2B (before 2B is built) --
    def plant_pre_2b(self):
        sup = {s["supplier_id"]: s for s in self.suppliers}

        # E: repairs one-off spike (variance)
        p = self.pick(NOV_START, lambda p: p["expense_account"] == "Repairs & Maintenance")
        s = sup[p["supplier_id"]]
        new = self.new_invoice(s, p["invoice_date"], 380000 * 100, 0)
        new["invoice_no"] = p["invoice_no"]
        p.update({k: new[k] for k in ("taxable_paise", "igst_paise", "cgst_paise",
                                      "sgst_paise", "total_paise", "tds_paise", "tds_section")})
        self.key(module="Variance", error_type="One-off expense spike",
                 file="purchase_register.csv", record_ref=p["pr_id"],
                 expected_bucket="Flag", expected_action=
                 "Flag Repairs & Maintenance Nov vs Oct; commentary cites this invoice (machine breakdown)")

        # E: professional fees with no TDS deducted
        p = self.pick(NOV_START, lambda p: p["expense_account"] == "Professional Fees")
        s = sup[p["supplier_id"]]
        new = self.new_invoice(s, p["invoice_date"], 120000 * 100, 0)
        for k in ("taxable_paise", "igst_paise", "cgst_paise", "sgst_paise", "total_paise"):
            p[k] = new[k]
        p["tds_paise"], p["tds_section"] = 0, ""
        self.key(module="Compliance", error_type="TDS not deducted on professional fees",
                 file="purchase_register.csv", record_ref=p["pr_id"],
                 expected_bucket="Flag", expected_action=
                 f"Flag missing TDS u/s {TDS_PROF}; propose TDS journal")

        # MSME: micro (non-trader) unpaid > 45 days -> flag
        def oct_early_unpaid(pred, error_type, bucket, action):
            pool = [p for p in self.purchases
                    if OCT_START <= p["invoice_date"] <= OCT_END
                    and pred(sup[p["supplier_id"]]) and p["pr_id"] not in self.used_invoices]
            q = min(pool, key=lambda p: (p["invoice_date"], p["pr_id"]))
            self.used_invoices.add(q["pr_id"])
            q["invoice_date"] = min(q["invoice_date"], date(2026, 10, 8))
            q["payment_date"] = None
            self.key(module="Compliance", error_type=error_type,
                     file="purchase_register.csv", record_ref=q["pr_id"],
                     expected_bucket=bucket, expected_action=action)

        oct_early_unpaid(lambda s: s["msme_category"] == "micro" and s["is_trader"] == "N",
                         "MSME (micro) payable unpaid beyond 45 days", "Flag",
                         "Flag 43B(h) disallowance risk if unpaid by year-end")
        oct_early_unpaid(lambda s: s["msme_category"] == "medium",
                         "CONTROL: medium enterprise overdue", "No flag",
                         "Do NOT flag - 43B(h) covers only micro and small")
        oct_early_unpaid(lambda s: s["msme_category"] == "micro" and s["is_trader"] == "Y",
                         "CONTROL: micro trader overdue", "No flag",
                         "Do NOT flag - traders are outside 43B(h)")

    # ---- GSTR-2B ----------------------------------------------------------
    def build_2b(self):
        self.b2b_nov, self.b2b_dec, self.cdnr_nov = {}, {}, {}
        for p in self.purchases:
            if p["invoice_date"] >= NOV_START:
                self.add_2b(self.b2b_nov, p)

    def add_2b(self, book, p, **overrides):
        inv = {
            "inum": p["invoice_no"], "dt": ddmmyyyy(p["invoice_date"]),
            "pos": p["place_of_supply"], "rev": "N", "itcavl": "Y", "rsn": "",
            "txval_p": p["taxable_paise"], "igst_p": p["igst_paise"],
            "cgst_p": p["cgst_paise"], "sgst_p": p["sgst_paise"],
            "_src": p["pr_id"],
        }
        inv.update(overrides)
        entry = book.setdefault(p["supplier_gstin"], {"trdnm": p["supplier_name"], "inv": []})
        entry["inv"].append(inv)
        return inv

    def find_2b(self, p):
        for inv in self.b2b_nov[p["supplier_gstin"]]["inv"]:
            if inv["_src"] == p["pr_id"]:
                return inv
        raise KeyError(p["pr_id"])

    # ---- GST errors (after 2B) -------------------------------------------
    def plant_gst(self):
        sup = {s["supplier_id"]: s for s in self.suppliers}
        goods = lambda p: p["expense_account"].startswith("Purchases")

        # 1. invoice number format differs in books
        p = self.pick(NOV_START, goods)
        prefix, seq, _ = p["invoice_no"].split("/")
        p["invoice_no"] = f"{prefix}-{int(seq)}"
        self.key(module="GST", error_type="Invoice number format differs",
                 file="purchase_register.csv", record_ref=p["pr_id"],
                 expected_bucket="Exact", expected_action="Match after normalising invoice number")

        # 2. one wrong character in GSTIN in books
        p = self.pick(NOV_START, goods)
        g = p["supplier_gstin"]
        pos = 5
        wrong = "X" if g[pos] != "X" else "Y"
        p["supplier_gstin"] = g[:pos] + wrong + g[pos + 1:]
        self.key(module="GST", error_type="Wrong GSTIN (one character) in books",
                 file="purchase_register.csv", record_ref=p["pr_id"],
                 expected_bucket="Suggested", expected_action="Match to 2B; correct GSTIN in books")

        # 3. supplier filed late -> appears in Dec 2B not Nov
        p = self.pick(NOV_START, goods)
        inv = self.find_2b(p)
        self.b2b_nov[p["supplier_gstin"]]["inv"].remove(inv)
        entry = self.b2b_dec.setdefault(p["supplier_gstin"], {"trdnm": p["supplier_name"], "inv": []})
        entry["inv"].append(inv)
        self.gst_delta_taxable += p["taxable_paise"]
        self.gst_delta_tax += p["igst_paise"] + p["cgst_paise"] + p["sgst_paise"]
        self.key(module="GST", error_type="Supplier filed late (in Dec 2B)",
                 file="gstr2b_dec.json", record_ref=p["pr_id"],
                 expected_bucket="Only in Books", expected_action="Defer ITC to Dec; no vendor chase needed")

        # 4. in 2B, not booked
        s = self.rng.choice([s for s in self.suppliers if s["category"] == "raw_material"])
        ghost = self.new_invoice(s, date(2026, 11, 24), self.rng.randint(50000, 150000) * 100,
                                 s["next_seq"])
        s["next_seq"] += 1
        ghost["pr_id"] = "NOT_BOOKED"
        inv = self.add_2b(self.b2b_nov, ghost)
        inv["_src"] = "NOT_BOOKED"
        self.gst_delta_taxable -= ghost["taxable_paise"]
        self.gst_delta_tax -= ghost["igst_paise"] + ghost["cgst_paise"] + ghost["sgst_paise"]
        self.key(module="GST", error_type="Invoice in 2B not booked",
                 file="gstr2b_nov.json", record_ref=ghost["invoice_no"],
                 expected_bucket="Only in 2B", expected_action="Ask purchase team; book invoice if genuine")

        # 5. rounding difference of Rs 0.60 in 2B taxable value
        p = self.pick(NOV_START, goods)
        inv = self.find_2b(p)
        inv["txval_p"] += 60
        self.gst_delta_taxable -= 60
        self.key(module="GST", error_type="Rounding difference Rs 0.60",
                 file="gstr2b_nov.json", record_ref=p["pr_id"],
                 expected_bucket="Exact", expected_action="Match within Rs 1 tolerance")

        # 6. Rs 500 taxable difference (books higher)
        p = self.pick(NOV_START, goods)
        s = sup[p["supplier_id"]]
        old_tax = p["igst_paise"] + p["cgst_paise"] + p["sgst_paise"]
        p["taxable_paise"] += 50000
        p["igst_paise"], p["cgst_paise"], p["sgst_paise"] = self.tax_split(
            p["taxable_paise"], s["gst_rate"], s["state_code"] != HOME_STATE)
        p["total_paise"] = p["taxable_paise"] + p["igst_paise"] + p["cgst_paise"] + p["sgst_paise"]
        self.gst_delta_taxable += 50000
        self.gst_delta_tax += p["igst_paise"] + p["cgst_paise"] + p["sgst_paise"] - old_tax
        self.key(module="GST", error_type="Taxable value differs by Rs 500",
                 file="purchase_register.csv", record_ref=p["pr_id"],
                 expected_bucket="Mismatch", expected_action="Check invoice copy; correct books or chase supplier")

        # 7. IGST booked as CGST + SGST
        p = self.pick(NOV_START, lambda p: goods(p) and p["igst_paise"] > 0)
        s = sup[p["supplier_id"]]
        _, c, g = self.tax_split(p["taxable_paise"], s["gst_rate"], False)
        delta = (c + g) - p["igst_paise"]
        p["igst_paise"], p["cgst_paise"], p["sgst_paise"] = 0, c, g
        p["total_paise"] = p["taxable_paise"] + c + g
        self.gst_delta_tax += delta
        self.key(module="GST", error_type="IGST booked as CGST+SGST",
                 file="purchase_register.csv", record_ref=p["pr_id"],
                 expected_bucket="Mismatch", expected_action="Reclassify to IGST; wrong head blocks ITC")

        # 8. duplicate invoice in books (planted after payments are set,
        #    see plant_duplicate) - placeholder pick here
        self.dup_source = self.pick(NOV_START, goods)

        # 9. credit note in 2B, not booked
        s = self.rng.choice([s for s in self.suppliers if s["category"] == "raw_material"])
        cn_tax = self.tax_split(1000000, s["gst_rate"], s["state_code"] != HOME_STATE)
        cn = {"ntnum": f"CN/{self.rng.randint(10, 99)}/{FY}", "dt": "20-11-2026", "typ": "C",
              "pos": s["state_code"], "itcavl": "Y", "rsn": "", "txval_p": 1000000,
              "igst_p": cn_tax[0], "cgst_p": cn_tax[1], "sgst_p": cn_tax[2]}
        self.cdnr_nov.setdefault(s["gstin"], {"trdnm": s["name"], "nt": []})["nt"].append(cn)
        self.key(module="GST", error_type="Credit note in 2B not booked",
                 file="gstr2b_nov.json", record_ref=cn["ntnum"],
                 expected_bucket="Only in 2B", expected_action="Book credit note; reverse ITC")

    def plant_duplicate(self):
        p = self.dup_source
        dup = dict(p)
        dup["pr_id"] = f"PR{len(self.purchases) + 1:04d}"
        dup["payment_date"] = None  # paid only once
        self.purchases.append(dup)
        self.gst_delta_taxable += p["taxable_paise"]
        self.gst_delta_tax += p["igst_paise"] + p["cgst_paise"] + p["sgst_paise"]
        self.key(module="GST", error_type="Duplicate invoice in books",
                 file="purchase_register.csv", record_ref=f"{p['pr_id']}+{dup['pr_id']}",
                 expected_bucket="Duplicate", expected_action="Reverse duplicate entry and its ITC")

    # ---- General ledger ---------------------------------------------------
    def jv(self, d, lines, narration, ref="", party="", mode=""):
        self.journal_no += 1
        jid = f"J{self.journal_no:05d}"
        dr = sum(l[1] for l in lines)
        cr = sum(l[2] for l in lines)
        assert dr == cr, (narration, dr, cr)
        for acct, debit, credit in lines:
            if debit == 0 and credit == 0:
                continue
            self.gl.append({"journal_id": jid, "date": d, "account": acct,
                            "debit_paise": debit, "credit_paise": credit,
                            "narration": narration, "ref": ref, "party": party, "mode": mode})
        return jid

    def utr(self, prefix="HDFCN"):
        return f"{prefix}{self.rng.randint(10**11, 10**12 - 1)}"

    def build_gl(self):
        # opening balances 1 Oct 2026
        self.jv(OCT_START, [
            (BANK, 5000000_00, 0),
            ("Fixed Deposit - HDFC", 2000000_00, 0),
            ("Plant & Machinery", 8000000_00, 0),
            ("Inventory", 3500000_00, 0),
            ("Share Capital", 0, 10000000_00),
            ("Reserves & Surplus", 0, 8500000_00),
        ], "Opening balances")

        # purchases
        for p in self.purchases:
            lines = [(p["expense_account"], p["taxable_paise"], 0),
                     ("Input IGST", p["igst_paise"], 0),
                     ("Input CGST", p["cgst_paise"], 0),
                     ("Input SGST", p["sgst_paise"], 0),
                     (PAYABLES, 0, p["total_paise"] - p["tds_paise"]),
                     (TDS_PAYABLE, 0, p["tds_paise"])]
            self.jv(p["invoice_date"], lines, f"Purchase {p['invoice_no']}",
                    ref=p["invoice_no"], party=p["supplier_name"])

        # supplier payments (only within Oct-Nov)
        for p in sorted(self.purchases, key=lambda x: (x["payment_date"] or NOV_END, x["pr_id"])):
            d = p["payment_date"]
            if d is None or d > NOV_END:
                continue
            amt = p["total_paise"] - p["tds_paise"]
            mode = "RTGS" if amt >= 200000_00 else self.rng.choice(["NEFT"] * 8 + ["CHQ"])
            ref = f"{self.rng.randint(100000, 999999)}" if mode == "CHQ" else self.utr()
            p["paid_jid"] = self.jv(d, [(PAYABLES, amt, 0), (BANK, 0, amt)],
                                    f"Payment {p['invoice_no']}", ref=ref,
                                    party=p["supplier_name"], mode=mode)

        # sales and customer receipts
        for start, end in ((OCT_START, OCT_END), (NOV_START, NOV_END)):
            for _ in range(110):
                c = self.rng.choice(self.customers)
                d = start + timedelta(days=self.rng.randint(0, (end - start).days))
                taxable = self.rng.randint(100000, 500000) * 100
                igst, cgst, sgst = self.tax_split(taxable, 18, c["state_code"] != HOME_STATE)
                total = taxable + igst + cgst + sgst
                inv = f"SPP/{self.rng.randint(1000, 9999)}/{FY}"
                self.jv(d, [(RECEIVABLES, total, 0), ("Sales - Domestic", 0, taxable),
                            ("Output IGST", 0, igst), ("Output CGST", 0, cgst),
                            ("Output SGST", 0, sgst)], f"Sales {inv}", ref=inv, party=c["name"])
                rd = d + timedelta(days=self.rng.randint(15, 45))
                if rd <= NOV_END:
                    mode = "RTGS" if total >= 200000_00 else "NEFT"
                    self.jv(rd, [(BANK, total, 0), (RECEIVABLES, 0, total)],
                            f"Receipt against {inv}", ref=self.utr("ICICN"), party=c["name"], mode=mode)

        # monthly overheads
        for start in (OCT_START, NOV_START):
            m = start.month
            last = OCT_END if m == 10 else NOV_END
            sal = self.rng.randint(1150000, 1250000) * 100
            sal_tds = round_rupee(pct_of(sal, 800))  # simplified: flat 8% of gross payroll
            self.jv(last, [("Salaries & Wages", sal, 0), (TDS_PAYABLE, 0, sal_tds), (BANK, 0, sal - sal_tds)],
                    f"Salary {start:%b %Y} (TDS u/s {TDS_SALARY})", ref=self.utr(),
                    party="Employees", mode="SALARY")
            el = self.rng.randint(60000, 72000) * 100
            self.jv(start + timedelta(days=9), [("Electricity", el, 0), (BANK, 0, el)],
                    f"MSEDCL bill {start:%b %Y}", ref=self.utr("BD"), party="MSEDCL", mode="BILLPAY")

        # rent: landlord is an individual (no GST). Oct booked + paid 5 Nov.
        rent, rent_tds = 150000_00, 15000_00
        self.jv(OCT_END, [("Rent", rent, 0), ("Rent Payable", 0, rent - rent_tds),
                          (TDS_PAYABLE, 0, rent_tds)],
                f"Factory rent Oct 2026 (TDS u/s {TDS_RENT})", party="Mr. R. K. Bhosale")
        self.jv(date(2026, 11, 5), [("Rent Payable", rent - rent_tds, 0), (BANK, 0, rent - rent_tds)],
                "Rent paid Oct 2026", ref=self.utr(), party="Mr. R. K. Bhosale", mode="NEFT")
        self.key(module="Variance", error_type="Nov rent accrual missed",
                 file="gl_entries.csv", record_ref="Rent Nov 2026",
                 expected_bucket="Flag", expected_action=
                 f"Flag Rent Nov = 0 vs Oct Rs 1.5L; propose accrual Rs 1,50,000 with TDS u/s {TDS_RENT}")

        # TDS deposit for Oct on 7 Nov
        oct_tds = sum(r["credit_paise"] for r in self.gl
                      if r["account"] == TDS_PAYABLE and r["date"] <= OCT_END)
        self.jv(date(2026, 11, 7), [(TDS_PAYABLE, oct_tds, 0), (BANK, 0, oct_tds)],
                "TDS deposit Oct 2026", ref=f"CIN{self.rng.randint(10**9, 10**10 - 1)}",
                party="Income Tax Dept", mode="TAX")

        # GSTR-3B Oct on 20 Nov: set off Oct output tax against Oct input tax, pay the rest in cash.
        # Simplified: one entry; the head-wise order (IGST first, etc.) is not modelled.
        def bal(acct, upto):
            return sum(r["credit_paise"] - r["debit_paise"] for r in self.gl
                       if r["account"] == acct and r["date"] <= upto)
        outs = {a: bal(a, OCT_END) for a in ("Output IGST", "Output CGST", "Output SGST")}
        ins = {a: -bal(a, OCT_END) for a in ("Input IGST", "Input CGST", "Input SGST")}
        net = sum(outs.values()) - sum(ins.values())
        lines = [(a, v, 0) for a, v in outs.items()] + [(a, 0, v) for a, v in ins.items()]
        if net > 0:
            lines.append((BANK, 0, net))      # tax payable in cash
        else:
            lines.append(("GST ITC Carried Forward", -net, 0))  # excess credit carried forward
        self.jv(date(2026, 11, 20), lines, "GSTR-3B Oct 2026: set-off and cash payment",
                ref=f"CPIN{self.rng.randint(10**9, 10**10 - 1)}", party="GSTN", mode="TAX")

    # ---- bank-side errors ---------------------------------------------------
    def plant_bank(self):
        # 10. cheque issued 28 Nov, not presented
        amt = 236000_00
        chq = f"{self.rng.randint(100000, 999999)}"
        jid = self.jv(date(2026, 11, 28), [("Advance to Suppliers", amt, 0), (BANK, 0, amt)],
                      "Advance to supplier by cheque", ref=chq,
                      party=self.suppliers[0]["name"], mode="CHQ")
        self.not_in_bank.add(jid)
        self.uncleared = amt
        self.key(module="Bank", error_type="Cheque issued, not presented",
                 file="gl_entries.csv", record_ref=jid,
                 expected_bucket="Reconciling item", expected_action="Show in BRS as cheque not presented")

        # 11. bank charges + GST, not in books
        self.bank_only += [
            {"date": NOV_END, "narration": "CHRG: ACCOUNT MAINT CHGS NOV26", "ref": "", "dr": 500_00, "cr": 0},
            {"date": NOV_END, "narration": "CGST ON CHRG: ACCOUNT MAINT", "ref": "", "dr": 45_00, "cr": 0},
            {"date": NOV_END, "narration": "SGST ON CHRG: ACCOUNT MAINT", "ref": "", "dr": 45_00, "cr": 0},
        ]
        self.charges = 590_00
        self.key(module="Bank", error_type="Bank charges + GST not booked",
                 file="bank_statement_nov.csv", record_ref="30-11-2026 CHRG",
                 expected_bucket="Propose JE", expected_action="Dr Bank Charges 500, Dr Input CGST 45, Dr Input SGST 45, Cr Bank 590 (bank and company both in Maharashtra)")

        # 12. UPI batch: 8 small receipts booked individually, one bank line
        retail = "Walk-in / online retail (UPI)"
        total = 0
        for _ in range(8):
            a = self.rng.randint(2000, 15000) * 100
            total += a
            jid = self.jv(date(2026, 11, 18), [(BANK, a, 0), ("Sales - Domestic", 0, a)],
                          "UPI retail receipt", ref=f"UPI{self.rng.randint(10**11, 10**12 - 1)}",
                          party=retail, mode="UPI")
            self.upi_batch.append(jid)
        self.key(module="Bank", error_type="UPI batch settlement (8 receipts, 1 bank line)",
                 file="bank_statement_nov.csv", record_ref="19-11-2026 UPI SETTLEMENT",
                 expected_bucket="Many-to-one match", expected_action="Match one bank credit to 8 book receipts")

        # 13. receipt with vague narration, books have no UTR
        c = self.rng.choice(self.customers)
        a = self.rng.randint(80000, 300000) * 100
        jid = self.jv(date(2026, 11, 22), [(BANK, a, 0), (RECEIVABLES, 0, a)],
                      f"Receipt from {c['name']}", ref="", party=c["name"], mode="NEFT")
        initials = "".join(w[0] for w in c["name"].split()[:2])
        self.bank_overrides[jid] = {
            "narration": f"NEFT CR-SBIN0004521-{initials} ENT-REF{self.rng.randint(1000, 9999)}",
            "ref": self.utr("SBIN")}
        self.key(module="Bank", error_type="Receipt with unclear narration",
                 file="bank_statement_nov.csv", record_ref=jid,
                 expected_bucket="Suggested (AI)", expected_action=f"Match to receipt from {c['name']} with reason")

        # 14. FD interest credited net of TDS, not in books
        self.bank_only.append({"date": NOV_END, "narration": "INT PD ON FD 50231874 NET OF TDS",
                               "ref": "", "dr": 0, "cr": 45000_00})
        self.interest_net = 45000_00
        self.key(module="Bank", error_type="FD interest credited net of TDS, not booked",
                 file="bank_statement_nov.csv", record_ref="30-11-2026 INT PD",
                 expected_bucket="Propose JE", expected_action=
                 "Dr Bank 45,000, Dr TDS Receivable 5,000, Cr Interest Income 50,000")

    # ---- bank statement -----------------------------------------------------
    def bank_narration(self, r):
        party = r["party"].upper()[:25]
        mode = r["mode"]
        if r["debit_paise"]:  # money in
            if mode == "UPI":
                return f"UPI/{r['ref'][3:]}/{party}"
            return f"{mode} CR-ICIC0000104-{party}-{r['ref']}"
        if mode == "CHQ":
            return f"CHQ PAID-MICR CTS-MU-{party}"
        if mode == "SALARY":
            return "NEFT DR-SALARY BULK UPLOAD"
        if mode == "BILLPAY":
            return "BILLDESK*MSEDCL ELECTRICITY"
        if mode == "TAX":
            return f"TAX PAYMENT {r['ref']}"
        return f"{mode} DR-HDFC0000060-{party}-{r['ref']}"

    def build_bank(self):
        rows = []
        bank_gl = [r for r in self.gl if r["account"] == BANK]
        oct_book = sum(r["debit_paise"] - r["credit_paise"] for r in bank_gl if r["date"] <= OCT_END)
        self.bank_opening = oct_book  # no Oct reconciling items by design
        upi_total = 0
        for r in bank_gl:
            if r["date"] < NOV_START or r["journal_id"] in self.not_in_bank:
                continue
            if r["journal_id"] in self.upi_batch:
                upi_total += r["debit_paise"]
                continue
            nar = self.bank_narration(r)
            ref = r["ref"]
            if r["journal_id"] in self.bank_overrides:
                nar = self.bank_overrides[r["journal_id"]]["narration"]
                ref = self.bank_overrides[r["journal_id"]]["ref"]
            rows.append({"date": r["date"], "narration": nar, "ref": ref,
                         "dr": r["credit_paise"], "cr": r["debit_paise"]})
        rows.append({"date": date(2026, 11, 19), "narration": "UPI SETTLEMENT BATCH 181126",
                     "ref": f"UPIS{self.rng.randint(10**8, 10**9 - 1)}", "dr": 0, "cr": upi_total})
        rows += self.bank_only
        rows.sort(key=lambda x: (x["date"], x["cr"] == 0, x["narration"]))
        balance = self.bank_opening
        for x in rows:
            balance += x["cr"] - x["dr"]
            x["balance"] = balance
        self.bank_rows = rows
        self.bank_closing = balance

    # ---- trial balance & budget ------------------------------------------
    def trial_balance(self, upto):
        tb = {}
        for r in self.gl:
            if r["date"] <= upto:
                tb[r["account"]] = tb.get(r["account"], 0) + r["debit_paise"] - r["credit_paise"]
        return dict(sorted(tb.items()))

    # ---- output -------------------------------------------------------------
    def write(self, out: Path):
        out.mkdir(parents=True, exist_ok=True)

        def wcsv(name, rows, cols):
            with open(out / name, "w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
                w.writeheader()
                for r in rows:
                    w.writerow({k: (v.isoformat() if isinstance(v, date) else ("" if v is None else v))
                                for k, v in r.items()})

        wcsv("suppliers.csv", self.suppliers,
             ["supplier_id", "name", "gstin", "state_code", "state", "category", "expense_account",
              "gst_rate", "tds_section", "msme_category", "is_trader", "payment_terms_days"])
        wcsv("purchase_register.csv", sorted(self.purchases, key=lambda p: p["pr_id"]),
             ["pr_id", "invoice_no", "invoice_date", "supplier_id", "supplier_name", "supplier_gstin",
              "place_of_supply", "expense_account", "gst_rate", "taxable_paise", "igst_paise",
              "cgst_paise", "sgst_paise", "total_paise", "tds_section", "tds_paise", "payment_date"])

        def twob(b2b, cdnr, period):
            def inv_out(i, num_key):
                return {num_key: i[num_key], "dt": i["dt"], "pos": i["pos"],
                        **({"typ": i["typ"]} if "typ" in i else {"rev": i["rev"]}),
                        "val": rupees(i["txval_p"] + i["igst_p"] + i["cgst_p"] + i["sgst_p"]),
                        "txval": rupees(i["txval_p"]), "igst": rupees(i["igst_p"]),
                        "cgst": rupees(i["cgst_p"]), "sgst": rupees(i["sgst_p"]), "cess": 0,
                        "itcavl": i["itcavl"], "rsn": i["rsn"]}
            return {"data": {"gstin": self.company_gstin, "rtnprd": period,
                             "gendt": "14-" + ("12" if period == "112026" else "01") + "-"
                                      + ("2026" if period == "112026" else "2027"),
                             "docdata": {
                                 "b2b": [{"ctin": g, "trdnm": v["trdnm"],
                                          "inv": [inv_out(i, "inum") for i in v["inv"]]}
                                         for g, v in sorted(b2b.items()) if v["inv"]],
                                 "cdnr": [{"ctin": g, "trdnm": v["trdnm"],
                                           "nt": [inv_out(n, "ntnum") for n in v["nt"]]}
                                          for g, v in sorted(cdnr.items())]}}}

        (out / "gstr2b_nov.json").write_text(json.dumps(twob(self.b2b_nov, self.cdnr_nov, "112026"), indent=1))
        (out / "gstr2b_dec.json").write_text(json.dumps(twob(self.b2b_dec, {}, "122026"), indent=1))

        wcsv("bank_statement_nov.csv", self.bank_rows, ["date", "narration", "ref", "dr", "cr", "balance"])
        wcsv("gl_entries.csv", self.gl, ["journal_id", "date", "account", "debit_paise", "credit_paise",
                                         "narration", "ref", "party", "mode"])
        for label, upto in (("oct", OCT_END), ("nov", NOV_END)):
            tb = self.trial_balance(upto)
            wcsv(f"trial_balance_{label}.csv",
                 [{"account": a, "debit_paise": max(b, 0), "credit_paise": max(-b, 0)} for a, b in tb.items()],
                 ["account", "debit_paise", "credit_paise"])
        # budget for Nov: Oct P&L actual +/- up to 5% (Oct GL starts 1 Oct, so TB Oct = Oct activity)
        tb_oct = self.trial_balance(OCT_END)
        pnl = [a for a in tb_oct if a in {r["expense_account"] for r in self.purchases}
               or a in ("Sales - Domestic", "Salaries & Wages", "Electricity", "Rent")]
        budget = []
        for a in pnl:
            amt = abs(tb_oct[a])
            budget.append({"account": a, "budget_nov_paise": amt * self.rng.randint(95, 105) // 100})
        wcsv("budget_nov.csv", budget, ["account", "budget_nov_paise"])
        wcsv("answer_key.csv", self.answer_key,
             ["error_id", "module", "error_type", "file", "record_ref", "expected_bucket", "expected_action"])

    # ---- self-checks ----------------------------------------------------------
    def checks(self):
        results = []
        # 1. trial balance balances
        tb = self.trial_balance(NOV_END)
        results.append(("Trial balance debits = credits", sum(tb.values()) == 0))
        # 2. bank statement arithmetic
        movement = sum(x["cr"] - x["dr"] for x in self.bank_rows)
        results.append(("Bank opening + movement = closing",
                        self.bank_opening + movement == self.bank_closing))
        # 3. BRS: bank = books + uncleared cheque - charges + interest
        book = tb[BANK]
        expected_bank = book + self.uncleared - self.charges + self.interest_net
        results.append(("BRS difference = only planted items", expected_bank == self.bank_closing))
        # 4. GST: books - 2B (Nov b2b) = only planted differences
        nov = [p for p in self.purchases if p["invoice_date"] >= NOV_START]
        books_tx = sum(p["taxable_paise"] for p in nov)
        books_tax = sum(p["igst_paise"] + p["cgst_paise"] + p["sgst_paise"] for p in nov)
        twob = [i for v in self.b2b_nov.values() for i in v["inv"]]
        b_tx = sum(i["txval_p"] for i in twob)
        b_tax = sum(i["igst_p"] + i["cgst_p"] + i["sgst_p"] for i in twob)
        results.append(("GST books - 2B = only planted differences",
                        books_tx - b_tx == self.gst_delta_taxable and books_tax - b_tax == self.gst_delta_tax))
        # 5. GSTINs valid except the planted wrong one
        bad = [p["pr_id"] for p in self.purchases
               if gstin_checksum(p["supplier_gstin"][:14]) != p["supplier_gstin"][14]]
        results.append(("Only 1 invalid GSTIN in books (the planted one)", len(bad) == 1))
        # 6. answer key size
        results.append((f"Answer key has 20 rows (found {len(self.answer_key)})", len(self.answer_key) == 20))
        return results

    def run(self, out: Path):
        self.build_suppliers()
        self.build_purchases()
        self.plant_pre_2b()
        self.build_2b()
        self.plant_gst()
        self.plant_duplicate()
        self.build_gl()
        self.plant_bank()
        self.build_bank()
        self.write(out)
        return self.checks()


def main():
    ap = argparse.ArgumentParser(description="CloseDesk synthetic data generator")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--out", default="data")
    args = ap.parse_args()

    assert gstin_checksum("27AAPFU0939F1Z") == "V", "GSTIN checksum self-test failed"

    out = Path(args.out)
    results = Generator(args.seed).run(out)
    print(f"CloseDesk data written to {out}/ (seed {args.seed})\n")
    for name, ok in results:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}")
    h = hashlib.sha256()
    for f in sorted(out.iterdir()):
        h.update(f.read_bytes())
    print(f"\n  Dataset fingerprint: {h.hexdigest()[:16]} (same seed -> same fingerprint)")
    if not all(ok for _, ok in results):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
