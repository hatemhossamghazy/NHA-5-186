import os
from pathlib import Path

import pandas as pd
import requests
import streamlit as st

DOCS = Path(__file__).resolve().parents[2] / "docs" / "modeling"
FAMILY_FILE = DOCS / "v1_per_family.md"
CWE_FILE = DOCS / "v1_per_cwe.md"
RELEASE_FILE = DOCS / "model_release_decision.md"
API_URL = os.environ.get("SHIELD_API_URL", "http://127.0.0.1:8000")

TEXT_COLUMNS = ["family", "CWE", "reliable"]
SCORE_FORMAT = {
    name: st.column_config.NumberColumn(format="%.3f") for name in ["precision", "recall", "f1"]
}


def read_tables(path):
    """Read a report file and return one table per language."""
    rows = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("## "):
            language = line[3:]
            rows[language] = []
        elif line.startswith("|") and "---" not in line:
            rows[language].append([cell.strip() for cell in line.strip("|").split("|")])

    tables = {}
    for language, lines in rows.items():
        table = pd.DataFrame(lines[1:], columns=lines[0])
        for column in table.columns:
            if column not in TEXT_COLUMNS:
                table[column] = pd.to_numeric(table[column], errors="coerce")
        tables[language] = table
    return tables


def comparison_table():
    """The V1 vs V2 table from the release decision report (the only table in that file)."""
    lines = RELEASE_FILE.read_text(encoding="utf-8").splitlines()
    rows = [
        [cell.strip() for cell in line.strip("|").split("|")]
        for line in lines
        if line.startswith("|") and "---" not in line
    ]
    return pd.DataFrame(rows[1:], columns=rows[0])


def show_tables(path):
    for language, table in read_tables(path).items():
        st.markdown(f"**{language}**")
        st.dataframe(table, hide_index=True, column_config=SCORE_FORMAT)


st.title("Model")

try:
    response = requests.get(f"{API_URL}/v1/model", timeout=5)
    response.raise_for_status()
    st.metric("Model in use", response.json()["default"])
except (requests.RequestException, ValueError, KeyError):
    st.warning("Cannot reach the API, so the model version is unknown.")

st.subheader("V1 vs V2 (GNN)")
st.dataframe(comparison_table(), hide_index=True)
st.caption(
    "Held-out C/C++ test: 37,200 functions, 1,643 of them vulnerable. V2 finds more "
    "vulnerabilities (higher recall) but raises more false alerts (lower precision). It also "
    "needs Joern to build a code graph for every scan and covers C/C++ only, so V1 stays the "
    "default model."
)

# The report names its run between backticks on one line; fall back if the format changes.
report_parts = FAMILY_FILE.read_text(encoding="utf-8").split("`")
run_name = report_parts[1] if len(report_parts) > 1 else "unknown"
st.subheader("V1 results by CWE family")
st.info(
    f"From training run `{run_name}` on the test split. The model in use was trained on the "
    "same data with the same settings and scores within 0.015 of it."
)
show_tables(FAMILY_FILE)

with st.expander("Results by exact CWE"):
    st.caption(
        "Exact-CWE scores are lower because every function in a fix commit gets the commit's "
        "CWE, and many CWEs have only a few commits. Do not trust rows with reliable = no."
    )
    show_tables(CWE_FILE)
