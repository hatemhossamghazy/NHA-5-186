"""Scan page: paste code, choose a language, scan.

The result is saved in st.session_state["last_result"] in the same shape as POST /v1/scan.
Every other page reads it from there. Each scan is also added to st.session_state["history"].
app/Home.py is the entrypoint that shows this page.
"""

from datetime import datetime
from pathlib import Path

import streamlit as st
import ui
from api_client import ApiError, languages, scan

APP_DIR = Path(__file__).resolve().parent
RESULT_PAGE = "pages/1_Result.py"  # built by another teammate; used once the file exists
FALLBACK_LANGUAGES = ["python", "cpp"]
MAX_SNIPPET_BYTES = 200 * 1024  # same limit as the API

EXAMPLES = {
    "python": (
        "def get_user(request, cursor):\n"
        '    user_id = request.args["id"]\n'
        '    query = "SELECT * FROM users WHERE id = " + user_id\n'
        "    cursor.execute(query)\n"
        "    return cursor.fetchone()\n"
    ),
    "cpp": ("void copy_name(const char *input) {\n    char buf[16];\n    strcpy(buf, input);\n}\n"),
}


@st.cache_data(ttl=60, show_spinner=False)
def load_languages() -> list[str] | None:
    """Language ids from the API, or None when the API cannot be reached."""
    try:
        ids = [item["id"] for item in languages()]
        return sorted(ids, key=lambda name: name != "python")  # python first
    except ApiError:
        return None


def load_example() -> None:
    """Button callback: put the example for the chosen language into the text box."""
    st.session_state["code"] = EXAMPLES.get(st.session_state["language"], "")


def show_summary(result: dict) -> None:
    """Result shown here until the Result page exists."""
    ui.result_card(result)
    st.page_link("pages/2_Findings.py", label="See findings")


ui.header("Paste a function, pick its language, and scan it for likely vulnerabilities.")

available = load_languages()
if available is None:
    st.warning("Cannot reach the API. Showing default languages; scans will fail until it is up.")
    available = FALLBACK_LANGUAGES

language = st.selectbox("Language", available, key="language")
code = st.text_area("Code", height=320, key="code", placeholder="Paste code here")

scan_col, example_col = st.columns([1, 3])
scan_clicked = scan_col.button("Scan", type="primary", use_container_width=True)
if language in EXAMPLES:
    example_col.button("Load example", on_click=load_example)

if scan_clicked:
    if not code.strip():
        st.warning("Paste some code first.")
    elif len(code.encode("utf-8")) > MAX_SNIPPET_BYTES:
        st.error(f"The code is larger than {MAX_SNIPPET_BYTES // 1024} KB. Paste one function.")
    else:
        try:
            with st.spinner("Scanning... the first scan can take a while."):
                result = scan(code, language)
        except ApiError as error:
            st.error(error.message)
        else:
            st.session_state["last_result"] = result
            st.session_state.setdefault("history", []).append(
                {
                    "time": datetime.now().strftime("%H:%M:%S"),
                    "language": language,
                    "code": code,
                    "result": result,
                }
            )
            if (APP_DIR / RESULT_PAGE).exists():
                st.switch_page(RESULT_PAGE)
            else:
                show_summary(result)
