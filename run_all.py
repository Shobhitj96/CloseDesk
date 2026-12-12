"""
CloseDesk - run the whole close in one go.

  python run_all.py            rules only (no API key needed), then the agent in replay mode if saved replies exist
  python run_all.py --record   also runs the AI agent live (needs ANTHROPIC_API_KEY)

Then open the app:  streamlit run app.py
"""
import subprocess
import sys
from pathlib import Path

steps = [
    ["generate.py"],                                   # 1. synthetic company + planted errors
    ["generate.py", "--seed", "7", "--out", "data_hard"],
    ["load.py"],                                       # 2. load into DuckDB + tie-out checks
    ["gst_reco.py"],                                   # 3. GSTR-2B reconciliation
    ["bank_reco.py"],                                  # 4. bank reconciliation + BRS
    ["variance.py"],                                   # 5. P&L variance
    ["compliance.py"],                                 # 6. TDS and MSME 43B(h)
]
if "--record" in sys.argv:
    steps.append(["agent.py", "--record"])             # 7. AI agent, live
elif Path("cache/agent_calls.jsonl").exists():
    steps.append(["agent.py", "--replay"])             # 7. AI agent, replayed
steps.append(["evaluate.py"])                          # 10. scorecard

for s in steps:
    print(f"\n=== python {' '.join(s)} ===")
    if subprocess.run([sys.executable, *s]).returncode != 0:
        sys.exit(f"Stopped: {s[0]} failed")
print("\nDone. Open the app with:  streamlit run app.py")
