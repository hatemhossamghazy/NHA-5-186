"""History page: every scan made in this browser session, newest first.

Scans live in st.session_state["history"] (added by the scan page), so they are gone when the
browser tab is closed. There is no database on purpose.
"""

import pandas as pd
import streamlit as st
import ui

FINDINGS_PAGE = "pages/2_Findings.py"


def verdict(result: dict) -> str:
    return "Vulnerable" if result["vulnerable"] else "Clean"


def open_findings(entry: dict) -> None:
    """Make this scan the current one, so the Findings page shows it."""
    st.session_state["last_result"] = entry["result"]


st.title("History")
st.caption("Scans from this browser session. They are not saved anywhere else.")

history = st.session_state.get("history", [])
if not history:
    st.info("No scans yet. Scan some code on the Scan page and it will show up here.")
    st.stop()

summary = pd.DataFrame(
    [
        {
            "Time": entry["time"],
            "Language": entry["language"],
            "Result": verdict(entry["result"]),
            "CWE family": ui.pretty(entry["result"].get("cwe_family")) or "-",
            "CWE": entry["result"].get("cwe") or "-",
            "Vulnerability score": f"{ui.vulnerability_score(entry['result']):.0%}",
        }
        for entry in reversed(history)
    ]
)
st.dataframe(summary, hide_index=True)

for number, entry in reversed(list(enumerate(history, start=1))):
    title = f"#{number}  ·  {entry['time']}  ·  {entry['language']}  ·  {verdict(entry['result'])}"
    with st.expander(title):
        st.code(entry["code"], language="cpp" if entry["language"] == "cpp" else "python")
        ui.result_card(entry["result"])
        if st.button("Open in Findings", key=f"open-{number}"):
            open_findings(entry)
            st.switch_page(FINDINGS_PAGE)

if st.button("Clear history"):
    st.session_state["history"] = []
    st.rerun()
