"""Offline test of the agent's tools and safety checks, with a scripted fake model (no API key)."""
import json, sys
sys.path.insert(0, ".")
import duckdb, agent

class FakeModel:
    """Plays a fixed script of tool calls, including two deliberate mistakes the checks must reject."""
    def __init__(self):
        self.turn = 0
    def call(self, request):
        self.turn += 1
        t = lambda name, **inp: {"type": "tool_use", "id": f"t{self.turn}_{name}", "name": name, "input": inp}
        script = {
            1: [t("list_exceptions")],
            2: [t("get_bank_candidates", exception_id="BANK-1")],
            3: [t("confirm_match", exception_id="BANK-1", journal_id="J99999", reason="made-up id")],   # must be rejected
            4: [t("confirm_match", exception_id="BANK-1", journal_id="J00785",
                  reason="Same amount and date; 'BC ENT' matches Balaji Converters' initials.")],
            5: [t("get_variance_facts", exception_id="VAR-4")],
            6: [t("write_commentary", exception_id="VAR-4", text="Repairs rose by Rs 4,00,000.")],    # invented number
            7: [t("write_commentary", exception_id="VAR-4",
                  text="Repairs & Maintenance rose to Rs 4,79,278 from Rs 94,622. One invoice of Rs 380,000 on 27-Nov drives it.")],
            8: [t("propose_journal_entry", exception_id="BANK-3", narration="FD interest Nov", lines=[
                    {"account": "Bank - HDFC Current A/c", "debit": 45000, "credit": 0},
                    {"account": "TDS Receivable", "debit": 5000, "credit": 0},
                    {"account": "Interest Income", "debit": 0, "credit": 50000}])],
            9: [{"type": "text", "text": "- 1 match, 1 commentary, 1 journal proposed; all pending approval."}],
        }
        return {"stop_reason": "end_turn", "content": script[self.turn]}

import shutil, tempfile, os
tmp = os.path.join(tempfile.mkdtemp(), "test.duckdb")
shutil.copy("closedesk.duckdb", tmp)          # work on a copy: the real database stays untouched
con = duckdb.connect(tmp)
summary, steps = agent.run_agent(con, FakeModel())
log = con.execute("SELECT step, tool, ok FROM agent_log ORDER BY step").fetchall()
props = con.execute("SELECT kind, status FROM proposals").fetchall()
assert [r[2] for r in log] == [True, True, False, True, True, False, True, True], log
assert sorted(props) == [("commentary", "pending"), ("journal", "pending"), ("match", "pending")], props
print("PASS: checks rejected the made-up match and the invented number; 3 proposals pending approval")
