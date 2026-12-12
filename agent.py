"""
CloseDesk - Component 7: AI agent
=================================

The rule engines (components 3-6) have already done the matching and the maths.
The agent handles only what rules can't do well, and NEVER posts anything:

  1. Unclear bank receipt  - read the candidates and pick the likely match (or none), with a reason
  2. Variance commentary   - write 2-3 CFO-style sentences per flagged P&L line
  3. Journal entries       - draft the entry for each "Propose JE" / missed accrual / missing TDS item

Safety rails (checked by code, not trusted to the AI):
  * Every write goes to a PROPOSALS table as "pending" - a human approves in the app.
  * Commentary may only use numbers that the facts tool returned. Any other number -> rejected.
  * A journal entry must balance and its total must equal the amount computed by code.
  * A bank match must be one of the candidates the tool offered.
  * Every tool call is written to an audit log (agent_log table).

Record and replay:
  * python agent.py --record    real API calls (needs ANTHROPIC_API_KEY); every reply saved to cache/
  * python agent.py --replay    no API key, no cost: replays the saved replies exactly (for the demo video)

Setup for --record (one time, on your PC):
  pip install anthropic duckdb
  set ANTHROPIC_API_KEY=sk-ant-...        (Windows)   |   export ANTHROPIC_API_KEY=sk-ant-...  (Mac/Linux)
"""

import argparse
import hashlib
import json
import os
import re
from datetime import datetime
from pathlib import Path

import duckdb

MODEL = os.environ.get("CLOSEDESK_MODEL", "claude-sonnet-5-5")
MAX_TURNS = 40
CACHE = Path("cache/agent_calls.jsonl")

SYSTEM_PROMPT = """You are CloseDesk's month-end close assistant for an Indian SME (Sahyadri Packaging Pvt Ltd,
Maharashtra), closing November 2026. Rule engines have already reconciled GST, bank, variance and compliance.
Your job is only the items they could not finish.

Standard operating procedure:
1. Call list_exceptions first.
2. For each bank item of type "Suggested (AI)": call get_bank_candidates, then confirm_match with one
   candidate's journal_id (or "none") and a one-sentence reason a CA would accept.
3. For each flagged variance line: call get_variance_facts, then write_commentary: 2-3 short sentences a CFO
   would read - what moved, the main driver, and the action if any.
4. For each item with needs_journal = true: call propose_journal_entry using EXACTLY the amounts in the item's
   journal_hint. Use only accounts from the allowed list it returns.
5. When all items are done, reply with a short close summary (max 6 bullet points): what you proposed and what
   is waiting for human approval.

Hard rules:
- Never calculate. Use only numbers returned by the tools, written exactly as the tools wrote them.
- Never claim anything is posted: everything you write is a proposal for a human to approve.
- If information is insufficient, say so instead of guessing.
- Indian formatting: Rs with lakh-style commas as given by the tools."""

ALLOWED_ACCOUNTS = [
    "Bank - HDFC Current A/c", "Bank Charges", "Input CGST", "Input SGST", "Input IGST",
    "Interest Income", "TDS Receivable", "TDS Payable", "Rent", "Rent Payable", "Trade Payables",
    "Professional Fees", "Repairs & Maintenance",
]


def inr(paise: int) -> str:
    """123456789 paise -> '12,34,567.89' (Indian grouping), drop .00."""
    neg = paise < 0
    rupees, p = divmod(abs(paise), 100)
    s = str(rupees)
    head, tail = s[:-3], s[-3:]
    while len(head) > 2:
        tail = head[-2:] + "," + tail
        head = head[:-2]
    out = (head + "," + tail) if head else tail
    out += f".{p:02d}" if p else ""
    return ("-" if neg else "") + out


def rows(con, sql, params=None):
    cur = con.execute(sql, params or [])
    cols = [c[0] for c in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


# ---------------------------------------------------------------------------
# Exceptions the agent works on (built by code from the rule-engine outputs)
# ---------------------------------------------------------------------------
def build_exceptions(con):
    ex = []
    for i, r in enumerate(rows(con, "SELECT * FROM bank_reco WHERE bucket IN ('Suggested (AI)', 'Propose JE')"), 1):
        item = {"id": f"BANK-{i}", "module": "Bank", "type": r["bucket"],
                "summary": r["bank_narration"][:90], "rule_reason": r["reason"],
                "amount_rupees": inr(int(r["amount_paise"])), "needs_journal": r["bucket"] == "Propose JE",
                "_journal_id": r["journal_id"], "_bank_line": r["bank_line"]}
        if r["bucket"] == "Propose JE":
            amt = int(r["amount_paise"])
            if "CHRG" in r["bank_narration"].upper():
                gst = [int(x) for x in re.findall(r"Input [CSI]GST (\d+)", r["reason"])]
                base = amt - sum(g * 100 for g in gst)
                item["journal_hint"] = (f"Dr Bank Charges {inr(base)}, " + ", ".join(
                    f"Dr {h} {inr(g * 100)}" for h, g in zip(re.findall(r"Input [CSI]GST", r["reason"]), gst))
                    + f" / Cr Bank - HDFC Current A/c {inr(amt)}")
                item["_total"] = amt
            elif "INT" in r["bank_narration"].upper():
                gross = amt * 10 // 9                      # net = 90% of gross (10% TDS)
                item["journal_hint"] = (f"Dr Bank - HDFC Current A/c {inr(amt)}, Dr TDS Receivable "
                                        f"{inr(gross - amt)} / Cr Interest Income {inr(gross)}")
                item["_total"] = gross
        ex.append(item)
    for i, r in enumerate(rows(con, "SELECT * FROM variance WHERE flag = 'Yes'"), 1):
        item = {"id": f"VAR-{i}", "module": "Variance", "type": r["flag_type"], "summary": r["account"],
                "rule_reason": r["flag_rule"], "needs_journal": r["flag_type"] == "Possible missed accrual",
                "_account": r["account"]}
        if item["needs_journal"]:
            amt = round(float(r["oct_rupees"]) * 100)
            tds = amt // 10
            item["journal_hint"] = (f"Dr {r['account']} {inr(amt)} / Cr {r['account']} Payable {inr(amt - tds)}, "
                                    f"Cr TDS Payable {inr(tds)} (10% TDS on rent)")
            item["_total"] = amt
        ex.append(item)
    for i, r in enumerate(rows(con, "SELECT * FROM compliance WHERE status = 'Flag'"), 1):
        item = {"id": f"COMP-{i}", "module": "Compliance", "type": r["check"],
                "summary": f"{r['pr_id']} {r['supplier']}", "rule_reason": r["reason"],
                "needs_journal": r["check"] == "TDS not deducted"}
        if item["needs_journal"]:
            m = re.search(r"Cr TDS Payable ([\d,]+)", r["reason"])
            amt = int(m.group(1).replace(",", "")) * 100
            item["journal_hint"] = f"Dr Trade Payables {inr(amt)} / Cr TDS Payable {inr(amt)}"
            item["_total"] = amt
        ex.append(item)
    return ex


# ---------------------------------------------------------------------------
# Tools: what the agent can see and do. Write tools only create PENDING proposals.
# ---------------------------------------------------------------------------
TOOLS = [
    {"name": "list_exceptions", "description": "List open items the rule engines could not finish.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "get_bank_candidates",
     "description": "For a 'Suggested (AI)' bank item: the bank line and book receipts that could match it.",
     "input_schema": {"type": "object", "properties": {"exception_id": {"type": "string"}},
                      "required": ["exception_id"]}},
    {"name": "confirm_match",
     "description": "Propose which book entry matches the bank line ('none' if no candidate fits).",
     "input_schema": {"type": "object", "properties": {
         "exception_id": {"type": "string"}, "journal_id": {"type": "string"},
         "reason": {"type": "string"}}, "required": ["exception_id", "journal_id", "reason"]}},
    {"name": "get_variance_facts", "description": "Facts for one flagged P&L line: amounts and top entries.",
     "input_schema": {"type": "object", "properties": {"exception_id": {"type": "string"}},
                      "required": ["exception_id"]}},
    {"name": "write_commentary",
     "description": "Propose 2-3 sentences of variance commentary using only numbers from get_variance_facts.",
     "input_schema": {"type": "object", "properties": {
         "exception_id": {"type": "string"}, "text": {"type": "string"}},
         "required": ["exception_id", "text"]}},
    {"name": "propose_journal_entry",
     "description": "Propose a journal entry (amounts in rupees). Must balance and match the item's journal_hint.",
     "input_schema": {"type": "object", "properties": {
         "exception_id": {"type": "string"},
         "lines": {"type": "array", "items": {"type": "object", "properties": {
             "account": {"type": "string"}, "debit": {"type": "number"}, "credit": {"type": "number"}},
             "required": ["account", "debit", "credit"]}},
         "narration": {"type": "string"}},
         "required": ["exception_id", "lines", "narration"]}},
]


class Tools:
    def __init__(self, con):
        self.con = con
        self.ex = {e["id"]: e for e in build_exceptions(con)}
        self.allowed_numbers = {}   # exception id -> numbers the commentary may use
        self.candidates = {}        # exception id -> journal ids offered

    def public(self, e):
        return {k: v for k, v in e.items() if not k.startswith("_")}

    def list_exceptions(self):
        return {"exceptions": [self.public(e) for e in self.ex.values()], "allowed_accounts": ALLOWED_ACCOUNTS}

    def get_bank_candidates(self, exception_id):
        e = self.ex[exception_id]
        line = rows(self.con, "SELECT * FROM bank_statement")[int(e["_bank_line"]) - 1]
        amt = line["cr"] or line["dr"]
        cands = rows(self.con, """SELECT journal_id, date, party, narration, debit_paise AS amt FROM gl_entries
            WHERE account = 'Bank - HDFC Current A/c' AND debit_paise BETWEEN ? AND ?
            AND date BETWEEN ? - INTERVAL 7 DAY AND ? + INTERVAL 7 DAY ORDER BY abs(debit_paise - ?) LIMIT 15""",
                     [amt * 0.9, amt * 1.1, line["date"], line["date"], amt])
        # Leave out receipts that the rule engine already matched to other bank lines.
        taken = {j for r in rows(self.con, "SELECT journal_id FROM bank_reco WHERE bucket IN ('Matched', 'Many-to-one match')")
                 for j in (r["journal_id"] or "").split(";")}
        cands = [c for c in cands if c["journal_id"] not in taken]
        self.candidates[exception_id] = {c["journal_id"] for c in cands}
        return {"bank_line": {"date": str(line["date"]), "narration": line["narration"], "amount_rupees": inr(amt)},
                "candidates": [{"journal_id": c["journal_id"], "date": str(c["date"]), "party": c["party"],
                                "narration": c["narration"], "amount_rupees": inr(c["amt"])} for c in cands]}

    def confirm_match(self, exception_id, journal_id, reason):
        if journal_id != "none" and journal_id not in self.candidates.get(exception_id, set()):
            return {"ok": False, "error": "journal_id was not one of the candidates offered"}
        self.propose(exception_id, "match", {"journal_id": journal_id}, reason)
        return {"ok": True, "status": "pending human approval"}

    def get_variance_facts(self, exception_id):
        e = self.ex[exception_id]
        v = rows(self.con, "SELECT * FROM variance WHERE account = ?", [e["_account"]])[0]
        p = lambda x: round(float(x) * 100)
        facts = {"account": v["account"], "oct_rupees": inr(p(v["oct_rupees"])), "nov_rupees": inr(p(v["nov_rupees"])),
                 "budget_nov_rupees": inr(p(v["budget_nov_rupees"])),
                 "change_vs_oct_rupees": inr(p(v["change_vs_oct_rupees"])),
                 "change_vs_oct_pct": v["change_vs_oct_pct"], "flag_type": v["flag_type"],
                 "flag_rule": v["flag_rule"], "top_nov_entries": v["top_nov_entries"],
                 "suggested_action": v["suggested_action"]}
        text = json.dumps(facts)
        self.allowed_numbers[exception_id] = {n.replace(",", "") for n in re.findall(r"\d[\d,]*(?:\.\d+)?", text)}
        return facts

    def write_commentary(self, exception_id, text):
        allowed = self.allowed_numbers.get(exception_id)
        if allowed is None:
            return {"ok": False, "error": "call get_variance_facts first"}
        used = {n.replace(",", "").rstrip(".") for n in re.findall(r"\d[\d,]*(?:\.\d+)?", text)}
        bad = sorted(n for n in used if n not in allowed and n.lstrip("-") not in allowed)
        if bad:
            return {"ok": False, "error": f"numbers not in the facts: {bad}. Use only numbers from the facts."}
        self.propose(exception_id, "commentary", {"text": text}, "Commentary drafted from tool facts only")
        return {"ok": True, "status": "pending human approval"}

    def propose_journal_entry(self, exception_id, lines, narration):
        e = self.ex[exception_id]
        if not e.get("needs_journal"):
            return {"ok": False, "error": "this item does not need a journal entry"}
        dr = sum(round(l["debit"] * 100) for l in lines)
        cr = sum(round(l["credit"] * 100) for l in lines)
        unknown = [l["account"] for l in lines if l["account"] not in ALLOWED_ACCOUNTS]
        if unknown:
            return {"ok": False, "error": f"accounts not allowed: {unknown}"}
        if dr != cr:
            return {"ok": False, "error": f"entry does not balance: debits {inr(dr)} vs credits {inr(cr)}"}
        if dr != e["_total"]:
            return {"ok": False, "error": f"total {inr(dr)} differs from the amount computed by code "
                                          f"{inr(e['_total'])}; use the journal_hint amounts"}
        self.propose(exception_id, "journal", {"lines": lines, "narration": narration}, e["rule_reason"])
        return {"ok": True, "status": "pending human approval"}

    def propose(self, exception_id, kind, content, reason):
        e = self.ex[exception_id]
        n = self.con.execute("SELECT COUNT(*) FROM proposals").fetchone()[0] + 1
        self.con.execute("INSERT INTO proposals VALUES (?,?,?,?,?,?,?,?,?)",
                         [f"P{n:03d}", exception_id, e["module"], kind, json.dumps(content), reason,
                          "pending", None, datetime.now().isoformat(timespec="seconds")])

    def run(self, name, args):
        try:
            return getattr(self, name)(**args)
        except Exception as err:   # report errors back to the agent instead of crashing
            return {"ok": False, "error": f"{type(err).__name__}: {err}"}


# ---------------------------------------------------------------------------
# Model calls with record / replay cache
# ---------------------------------------------------------------------------
class Model:
    def __init__(self, mode):
        self.mode = mode
        self.cache = {}
        if CACHE.exists():
            for line in CACHE.read_text(encoding="utf-8").splitlines():
                rec = json.loads(line)
                self.cache[rec["key"]] = rec["response"]
        if mode == "record":
            CACHE.unlink(missing_ok=True)   # a new recording replaces the old one
            self.cache = {}
            import anthropic  # only needed when recording
            self.client = anthropic.Anthropic()

    def call(self, request):
        key = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()
        if self.mode == "replay":
            if key not in self.cache:
                raise SystemExit("No saved reply for this step. Run with --record first (needs API key).")
            return self.cache[key]
        raw = self.client.messages.create(**request)
        # Keep every block exactly as the API returned it (including "thinking" blocks and their
        # signatures) - the API requires them to be sent back unchanged in the next turn.
        resp = {"stop_reason": raw.stop_reason,
                "content": [blk.model_dump(exclude_none=True) for blk in raw.content]}
        CACHE.parent.mkdir(exist_ok=True)
        with open(CACHE, "a", encoding="utf-8") as f:
            f.write(json.dumps({"key": key, "response": resp}) + "\n")
        return resp


def setup_tables(con):
    con.execute("DROP TABLE IF EXISTS proposals")
    con.execute("""CREATE TABLE proposals (proposal_id VARCHAR, exception_id VARCHAR, module VARCHAR,
                   kind VARCHAR, content VARCHAR, reason VARCHAR, status VARCHAR, reviewer_note VARCHAR,
                   created_at VARCHAR)""")
    con.execute("DROP TABLE IF EXISTS agent_log")
    con.execute("""CREATE TABLE agent_log (step INTEGER, tool VARCHAR, input VARCHAR, output VARCHAR,
                   ok BOOLEAN)""")


def run_agent(con, model):
    setup_tables(con)
    tools = Tools(con)
    messages = [{"role": "user", "content": "Close November 2026. Work through the open items per the SOP."}]
    step = 0
    for _ in range(MAX_TURNS):
        resp = model.call({"model": MODEL, "max_tokens": 2000, "system": SYSTEM_PROMPT,
                           "tools": TOOLS, "messages": messages})
        messages.append({"role": "assistant", "content": resp["content"]})
        calls = [b for b in resp["content"] if b["type"] == "tool_use"]
        if not calls:
            summary = "\n".join(b["text"] for b in resp["content"] if b["type"] == "text")
            return summary, step
        results = []
        for c in calls:
            step += 1
            out = tools.run(c["name"], c["input"])
            ok = not (isinstance(out, dict) and out.get("ok") is False)
            con.execute("INSERT INTO agent_log VALUES (?,?,?,?,?)",
                        [step, c["name"], json.dumps(c["input"]), json.dumps(out, default=str), ok])
            print(f"  step {step:>2}  {c['name']:<22} {'ok' if ok else 'REJECTED: ' + out['error'][:70]}")
            results.append({"type": "tool_result", "tool_use_id": c["id"],
                            "content": json.dumps(out, default=str)})
        messages.append({"role": "user", "content": results})
    return "Stopped: too many turns.", step


def main():
    ap = argparse.ArgumentParser(description="CloseDesk AI agent")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--record", action="store_true", help="real API calls; saves replies to cache/")
    g.add_argument("--replay", action="store_true", help="replay saved replies; no API key needed")
    ap.add_argument("--db", default="closedesk.duckdb")
    args = ap.parse_args()

    con = duckdb.connect(args.db)
    print(f"CloseDesk agent ({'record' if args.record else 'replay'} mode, model {MODEL})\n")
    summary, steps = run_agent(con, Model("record" if args.record else "replay"))
    n = con.execute("SELECT kind, COUNT(*) FROM proposals GROUP BY kind ORDER BY kind").fetchall()
    rejected = con.execute("SELECT COUNT(*) FROM agent_log WHERE NOT ok").fetchone()[0]
    print(f"\nProposals waiting for approval: {dict(n)}   (tool calls rejected by checks: {rejected})")
    print("\nAgent's close summary:\n" + summary)
    con.close()


if __name__ == "__main__":
    main()