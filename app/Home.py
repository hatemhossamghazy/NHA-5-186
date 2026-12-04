"""SHIELD entrypoint: sets the look and the navigation once, for every page.

Run from the repo root with:  streamlit run app/Home.py

The scan form is in scan_page.py. Every file in app/pages/ becomes a page automatically,
named after its file (2_Findings.py -> "Findings"), so teammates only add a file.
"""

from pathlib import Path

import streamlit as st
import ui

st.set_page_config(page_title="SHIELD", page_icon="🛡️", layout="wide")
ui.inject_css()

PAGES_DIR = Path(__file__).resolve().parent / "pages"


def title_of(path: Path) -> str:
    """'2_Findings.py' -> 'Findings'."""
    return path.stem.split("_", 1)[-1].replace("_", " ")


pages = [st.Page("scan_page.py", title="Scan", icon=":material/search:", default=True)]
pages += [
    st.Page(f"pages/{path.name}", title=title_of(path)) for path in sorted(PAGES_DIR.glob("*.py"))
]

st.navigation(pages, position="top").run()
