"""
CloseDesk - Component 10: evaluation (scorecard)
================================================

Scores every module against the answer key and writes out/scorecard.csv.

  Rules layer : did the rule engines put each planted error in the right bucket?
  AI layer    : did the agent pick the right bank receipt, and how many of its
                proposals did the safety checks reject? (only after the agent has run)

Honest note for the README: the rules were written knowing which error TYPES were
planted, so a perfect rules score shows the engine works as designed - not that it
would score the same on a real client's messier data.

Run:
  python evaluate.py
  python evaluate.py --db closedesk_hard.duckdb --out out_hard
"""

import argparse
import csv
import json
from pathlib import Path

import duckdb

import bank_reco
import compliance
import gst_reco
import variance


def evaluate(con):
    rows = []
    g_caught, g_total, g_noise, g_lines = gst_reco.score(con, gst_reco.reconcile(con))
    rows.append(("Rules", "GST reconciliation", g_caught, g_total, len(g_noise)))
    _, _, b_results = bank_reco.reconcile(con)
    b_caught, b_total, _ = bank_reco.score(con, b_results)
    rows.append(("Rules", "Bank reconciliation", b_caught, b_total, 0))
    v_caught, v_total, _, _ = variance.score(con, variance.analyse(con))
    rows.append(("Rules", "Variance", v_caught, v_total, 0))
    c_caught, c_total, _, c_noise = compliance.score(con, compliance.check(con))
    rows.append(("Rules", "Compliance (incl. 2 must-not-flag controls)", c_caught, c_total, len(c_noise)))

    has_agent = con.execute("SELECT COUNT(*) FROM information_schema.tables "
                            "WHERE table_name = 'proposals'").fetchone()[0]
    ai = {}
    if has_agent:
        props = con.execute("SELECT kind, content FROM proposals").fetchall()
        if props:
            want = con.execute("SELECT record_ref FROM answer_key "
                               "WHERE error_type = 'Receipt with unclear narration'").fetchone()[0]
            picked = [json.loads(c)["journal_id"] for k, c in props if k == "match"]
            rows.append(("AI", "Unclear bank receipt matched to the right entry",
                         int(want in picked), 1, sum(p != want for p in picked)))
            ai = {
                "commentaries": sum(k == "commentary" for k, _ in props),
                "journals": sum(k == "journal" for k, _ in props),
                "rejected_by_checks": con.execute("SELECT COUNT(*) FROM agent_log WHERE NOT ok").fetchone()[0],
                "tool_calls": con.execute("SELECT COUNT(*) FROM agent_log").fetchone()[0],
            }
    return rows, ai


def main():
    ap = argparse.ArgumentParser(description="CloseDesk scorecard")
    ap.add_argument("--db", default="closedesk.duckdb")
    ap.add_argument("--out", default="out")
    args = ap.parse_args()
    con = duckdb.connect(args.db)
    rows, ai = evaluate(con)

    out = Path(args.out)
    out.mkdir(exist_ok=True)
    with open(out / "scorecard.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["layer", "check", "correct", "total", "false_alarms"])
        w.writerows(rows)
    con.execute("DROP TABLE IF EXISTS scorecard")
    con.execute("CREATE TABLE scorecard AS SELECT * FROM read_csv_auto(?, header=true)",
                [str(out / "scorecard.csv")])

    print("CloseDesk scorecard\n")
    for layer, name, ok, total, noise in rows:
        print(f"  {layer:<6} {name:<52} {ok:>2} / {total:<2}  false alarms: {noise}")
    rules = [r for r in rows if r[0] == "Rules"]
    print(f"\n  Rules total: {sum(r[2] for r in rules)} / {sum(r[3] for r in rules)} planted errors handled correctly")
    if ai:
        print(f"  AI agent: {ai['commentaries']} commentaries, {ai['journals']} journal entries proposed; "
              f"{ai['rejected_by_checks']} of {ai['tool_calls']} tool calls rejected by safety checks")
    else:
        print("  AI agent: not run yet (python agent.py --record, or --replay)")
    con.close()


if __name__ == "__main__":
    main()
