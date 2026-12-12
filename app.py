"""
CloseDesk - Components 8, 9 and 11: the app
===========================================

One screen per step of the November close:
  Close checklist  - every close step, its due date and status (component 9)
  GST              - GSTR-2B reconciliation results and ITC at risk
  Bank             - Bank Reconciliation Statement and open items
  Variance         - flagged P&L lines and the AI's draft commentary
  Compliance       - TDS and MSME 43B(h) checks
  Approvals        - approve or reject each AI proposal; full audit trail (component 8)
  Scorecard        - accuracy against the answer key

Nothing is ever posted automatically: the AI only proposes, a person approves here.

Run:  streamlit run app.py
"""

import json
from datetime import date, datetime

import duckdb
import pandas as pd
import streamlit as st

DB = "closedesk.duckdb"
st.set_page_config(page_title="CloseDesk", layout="wide")


def q(sql, params=None):
    con = duckdb.connect(DB)
    try:
        return con.execute(sql, params or []).df()
    finally:
        con.close()


def run(sql, params=None):
    con = duckdb.connect(DB)
    try:
        con.execute(sql, params or [])
    finally:
        con.close()


def table_exists(name):
    return q("SELECT COUNT(*) AS n FROM information_schema.tables WHERE table_name = ?", [name])["n"][0] > 0


def rupees(paise):
    return f"Rs {float(paise) / 100:,.0f}"


def proposals():
    if not table_exists("proposals"):
        return pd.DataFrame(columns=["proposal_id", "exception_id", "module", "kind", "content",
                                     "reason", "status", "reviewer_note", "created_at"])
    return q("SELECT * FROM proposals ORDER BY proposal_id")


run("""CREATE TABLE IF NOT EXISTS approval_log (proposal_id VARCHAR, action VARCHAR, note VARCHAR,
       reviewer VARCHAR, decided_at VARCHAR)""")

st.sidebar.title("CloseDesk")
st.sidebar.caption("Sahyadri Packaging Pvt Ltd - November 2026 close")
page = st.sidebar.radio("Go to", ["Close checklist", "GST", "Bank", "Variance", "Compliance",
                                  "Approvals", "Scorecard"])
st.sidebar.divider()
st.sidebar.caption("AI drafts, rules verify, a human approves. Demo on synthetic data.")

props = proposals()
pending = props[props["status"] == "pending"]


# ---------------------------------------------------------------------------
if page == "Close checklist":
    st.title("November 2026 close checklist")
    gst = q("SELECT bucket, COUNT(*) AS n FROM gst_reco GROUP BY bucket")
    gst_open = int(gst[gst["bucket"] != "Exact"]["n"].sum())
    bank_open = int(q("SELECT COUNT(*) AS n FROM bank_reco WHERE bucket NOT IN ('Matched', 'Many-to-one match')")["n"][0])
    var_flags = int(q("SELECT COUNT(*) AS n FROM variance WHERE flag = 'Yes'")["n"][0])
    comp = q("SELECT \"check\", COUNT(*) AS n FROM compliance WHERE status = 'Flag' GROUP BY 1")
    tds_open = int(comp[comp["check"] == "TDS not deducted"]["n"].sum())
    msme_open = int(comp[comp["check"] == "MSME 43B(h)"]["n"].sum())

    def done(module, kind):
        p = props[(props["module"] == module) & (props["kind"] == kind)]
        return len(p), int((p["status"] == "approved").sum())

    var_c, var_ok = done("Variance", "commentary")
    _, accr_ok = done("Variance", "journal")
    accrual_open = 0 if accr_ok else int((q("SELECT COUNT(*) AS n FROM variance WHERE flag_type = 'Possible missed accrual'")["n"][0]))
    steps = [
        ("Bank reconciliation", date(2026, 12, 3), bank_open, f"BRS reconciled; {bank_open} item(s) to clear"),
        ("Accruals and provisions", date(2026, 12, 5), accrual_open,
         "Rent accrual approved" if accrual_open == 0 else "Rent accrual waiting for approval"),
        ("Variance review and commentary", date(2026, 12, 5), var_flags - var_ok,
         f"{var_flags} lines flagged; {var_ok} commentaries approved"),
        ("MSME 43B(h) payables review", date(2026, 12, 5), msme_open, f"{msme_open} supplier(s) to pay"),
        ("TDS deposit for November", date(2026, 12, 7), tds_open, f"{tds_open} missing deduction(s) to fix first"),
        ("GSTR-2B reconciliation (2B on 14 Dec)", date(2026, 12, 15), gst_open, f"{gst_open} exception(s)"),
        ("GSTR-3B filing", date(2026, 12, 20), gst_open, "After 2B exceptions are resolved"),
        ("AI proposals approved", date(2026, 12, 5), len(pending), f"{len(pending)} pending approval"),
    ]
    df = pd.DataFrame([{"Step": s, "Due": d.strftime("%d %b %Y"),
                        "Status": "Done" if n == 0 else f"Open ({n})", "Detail": note}
                       for s, d, n, note in steps])
    c1, c2, c3 = st.columns(3)
    c1.metric("Steps done", f"{(df['Status'] == 'Done').sum()} / {len(df)}")
    c2.metric("AI proposals pending", len(pending))
    c3.metric("Exceptions across modules", gst_open + bank_open + var_flags + tds_open + msme_open)
    st.dataframe(df, hide_index=True, width="stretch")
    st.caption("A step turns Done when its open items reach zero. Due dates follow the usual Indian SME calendar.")

# ---------------------------------------------------------------------------
elif page == "GST":
    st.title("GSTR-2B vs purchase register - November 2026")
    g = q("SELECT * FROM gst_reco")
    for c in ("itc_at_risk_paise", "itc_unclaimed_paise"):
        g[c] = pd.to_numeric(g[c], errors="coerce").fillna(0)
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Invoices", len(g))
    c2.metric("Exact matches", int((g["bucket"] == "Exact").sum()))
    c3.metric("ITC at risk", rupees(g["itc_at_risk_paise"].sum()))
    c4.metric("ITC unclaimed", rupees(g["itc_unclaimed_paise"].sum()))
    st.subheader("Exceptions")
    ex = g[(g["bucket"] != "Exact") | (g["reason"].fillna("") != "")]
    st.dataframe(ex[["bucket", "pr_id", "invoice_no_books", "invoice_no_2b", "supplier", "reason"]],
                 hide_index=True, width="stretch")
    with st.expander("All lines"):
        st.dataframe(g, hide_index=True, width="stretch")
    st.caption("Matched in passes: duplicates; same GSTIN + cleaned invoice number (tax heads compared "
               "separately, Rs 1 tolerance); GSTIN off by one character; supplier filed late (next month's 2B); "
               "left over.")

# ---------------------------------------------------------------------------
elif page == "Bank":
    st.title("Bank reconciliation - HDFC Current A/c, 30 Nov 2026")
    brs = pd.read_csv("out/brs.csv")
    st.subheader("Bank Reconciliation Statement")
    st.dataframe(brs, hide_index=True, width="stretch")
    b = q("SELECT * FROM bank_reco")
    st.subheader("Open items")
    st.dataframe(b[b["bucket"] != "Matched"][["bucket", "journal_id", "book_narration", "bank_narration", "reason"]],
                 hide_index=True, width="stretch")
    st.caption("Receipts without a reference are matched on amount within a 3-day window and marked for "
               "confirmation. Several UPI receipts settled in one bank credit are matched as a batch.")

# ---------------------------------------------------------------------------
elif page == "Variance":
    st.title("P&L variance - November vs October 2026")
    v = q("SELECT * FROM variance")
    st.dataframe(v[["account", "oct_rupees", "nov_rupees", "budget_nov_rupees", "change_vs_oct_rupees",
                    "change_vs_oct_pct", "flag_type", "flag_rule"]], hide_index=True, width="stretch")
    st.caption("Flagged if the change is >= 10% and >= Rs 50,000, or >= 2% of November revenue whatever its %.")
    com = props[props["kind"] == "commentary"]
    st.subheader("AI draft commentary")
    if com.empty:
        st.info("The AI agent has not run yet.")
    for _, p in com.iterrows():
        st.markdown(f"**{p['exception_id']}** ({p['status']}): {json.loads(p['content'])['text']}")
    for _, r in v[v["flag"] == "Yes"].iterrows():
        with st.expander(f"Drivers - {r['account']}"):
            st.write(r["top_nov_entries"] or r["suggested_action"] or "-")

# ---------------------------------------------------------------------------
elif page == "Compliance":
    st.title("Compliance checks - as of 30 Nov 2026")
    c = q("SELECT * FROM compliance")
    st.dataframe(c, hide_index=True, width="stretch")
    st.caption("MSME 43B(h) is an early warning: the disallowance applies only if still unpaid at year-end. "
               "Medium enterprises and traders are checked and shown, but not flagged. "
               "Contractor TDS: 2% for companies and firms, 1% for individuals/HUF.")

# ---------------------------------------------------------------------------
elif page == "Approvals":
    st.title("Approvals - AI proposals")
    if props.empty:
        st.info("No proposals yet. Run the agent: python agent.py --replay (or --record).")
    st.subheader(f"Pending ({len(pending)})")
    for _, p in pending.iterrows():
        content = json.loads(p["content"])
        with st.container(border=True):
            st.markdown(f"**{p['proposal_id']} - {p['module']} / {p['kind']}** ({p['exception_id']})")
            if p["kind"] == "journal":
                st.dataframe(pd.DataFrame(content["lines"]), hide_index=True)
                st.caption(content["narration"])
            elif p["kind"] == "commentary":
                st.write(content["text"])
            else:
                st.write(f"Match to book entry **{content['journal_id']}**")
            st.caption(f"Why: {p['reason']}")
            note = st.text_input("Reviewer note", key=f"note_{p['proposal_id']}")
            a, r, _ = st.columns([1, 1, 6])
            for col, action in ((a, "approved"), (r, "rejected")):
                if col.button(action[:-1].title() if action == "approved" else "Reject", key=f"{action}_{p['proposal_id']}"):
                    run("UPDATE proposals SET status = ?, reviewer_note = ? WHERE proposal_id = ?",
                        [action, note, p["proposal_id"]])
                    run("INSERT INTO approval_log VALUES (?,?,?,?,?)",
                        [p["proposal_id"], action, note, "Reviewer", datetime.now().isoformat(timespec="seconds")])
                    st.rerun()
    st.subheader("Decided")
    st.dataframe(props[props["status"] != "pending"][["proposal_id", "module", "kind", "status", "reviewer_note"]],
                 hide_index=True, width="stretch")
    with st.expander("Audit trail - every agent step and every approval"):
        if table_exists("agent_log"):
            st.dataframe(q("SELECT * FROM agent_log ORDER BY step"), hide_index=True, width="stretch")
        st.dataframe(q("SELECT * FROM approval_log ORDER BY decided_at"), hide_index=True, width="stretch")

# ---------------------------------------------------------------------------
elif page == "Scorecard":
    st.title("Scorecard - planted errors caught")
    if not table_exists("scorecard"):
        st.info("Run python evaluate.py first.")
    else:
        s = q("SELECT * FROM scorecard")
        rules = s[s["layer"] == "Rules"]
        st.metric("Rules layer", f"{int(rules['correct'].sum())} / {int(rules['total'].sum())} planted errors")
        st.dataframe(s, hide_index=True, width="stretch")
        st.caption("The rules were written knowing which error types were planted, so this shows the engine "
                   "works as designed - not that it would score the same on a real client's messier data.")
