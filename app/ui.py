"""Shared look for the SHIELD pages: CSS, page header and the result card.

Pages call inject_css() once at the top. The colours come from .streamlit/config.toml, so
change the theme there and this file follows.
"""

from html import escape

import streamlit as st

CSS = """
<style>
.block-container { max-width: 1040px; margin: 0 auto; padding-top: 3.2rem; }
header[data-testid="stHeader"] { background: transparent; }
[data-testid="stHeaderActionElements"] { display: none; }  /* anchor icon next to titles */

/* Sections drawn as cards: bordered containers, alerts and tables. */
div[data-testid="stVerticalBlockBorderWrapper"]:has(> div > [data-testid="stVerticalBlock"]) {
    border-radius: 12px;
}
div[data-testid="stAlert"] { border-radius: 12px; border: 1px solid rgba(148, 163, 184, 0.25); }
div[data-testid="stDataFrame"] { border-radius: 12px; overflow: hidden; }
[data-testid="stMetricLabel"] { opacity: 0.7; }

/* Code box: monospace like an editor, not the page font. */
div[data-testid="stTextArea"] textarea {
    font-family: ui-monospace, "Cascadia Code", Consolas, Menlo, monospace;
    font-size: 0.88rem;
    line-height: 1.55;
}

/* Page header */
.shield-hero { display: flex; align-items: center; gap: 1rem; margin-bottom: 0.4rem; }
.shield-hero .mark {
    width: 52px; height: 52px; border-radius: 14px; font-size: 1.7rem;
    display: flex; align-items: center; justify-content: center;
    background: linear-gradient(135deg, #14B8A6, #0E7490);
}
.shield-hero h1 { margin: 0; padding: 0; font-size: 2.1rem; letter-spacing: 0.04em; }
.shield-tagline { opacity: 0.7; margin: 0 0 1.4rem 0; }

/* Result card */
.shield-card {
    border: 1px solid rgba(148, 163, 184, 0.25);
    border-left: 6px solid var(--tone);
    border-radius: 12px; padding: 1.1rem 1.3rem; margin: 1rem 0;
    background: rgba(148, 163, 184, 0.06);
}
.shield-card .eyebrow {
    font-size: 0.78rem; letter-spacing: 0.1em; text-transform: uppercase;
    color: var(--tone); font-weight: 700;
}
.shield-card .headline { font-size: 1.7rem; font-weight: 700; margin: 0.15rem 0 0.2rem; }
.shield-card .detail { opacity: 0.85; }
.shield-card .pills { margin-top: 0.8rem; display: flex; flex-wrap: wrap; gap: 0.5rem; }
.shield-card .pill {
    font-size: 0.82rem; padding: 0.15rem 0.65rem; border-radius: 999px;
    border: 1px solid rgba(148, 163, 184, 0.35);
}
.shield-card .note { margin-top: 0.8rem; font-size: 0.82rem; opacity: 0.6; }
</style>
"""

HEADER = """
<div class="shield-hero"><div class="mark">🛡️</div><h1>SHIELD</h1></div>
<p class="shield-tagline">{tagline}</p>
"""

RED, TEAL, AMBER = "#F43F5E", "#14B8A6", "#F59E0B"


def inject_css() -> None:
    st.markdown(CSS, unsafe_allow_html=True)


def header(tagline: str) -> None:
    st.markdown(HEADER.format(tagline=escape(tagline)), unsafe_allow_html=True)


def pretty(name: str | None) -> str:
    """'memory_safety' -> 'Memory safety'."""
    return (name or "").replace("_", " ").capitalize()


def vulnerability_score(result: dict) -> float:
    """The API's confidence is about the answer it gave, so turn it back into P(vulnerable)."""
    confidence = float(result["confidence"])
    return confidence if result["vulnerable"] else 1.0 - confidence


def result_card(result: dict) -> None:
    """Show one scan result. Values come from the API, so every one is escaped."""
    version = escape(str(result.get("model_version", "unknown")))

    if result.get("model_version") == "stub":
        # The stub always answers "not vulnerable", so never show it as a real result.
        tone, eyebrow, headline = AMBER, "Demo model", "Not a real result"
        detail = "The real model is not installed, so this answer is a placeholder."
        pills = f'<span class="pill">Model {version}</span>'
    else:
        score = f"{vulnerability_score(result):.0%}"
        pills = (
            f'<span class="pill">Vulnerability score {score}</span>'
            f'<span class="pill">Model {version}</span>'
        )
        if result["vulnerable"]:
            tone, eyebrow = RED, "Possible vulnerability"
            headline = escape(pretty(result.get("cwe_family")) or "Vulnerability")
            detail = f"Most likely CWE: {escape(str(result.get('cwe') or 'unknown'))}"
        else:
            tone, eyebrow = TEAL, "Not flagged by the model"
            headline = "Nothing flagged"
            detail = "The model found nothing it is confident enough to flag."

    st.markdown(
        f"""
<div class="shield-card" style="--tone: {tone}">
  <div class="eyebrow">{eyebrow}</div>
  <div class="headline">{headline}</div>
  <div class="detail">{detail}</div>
  <div class="pills">{pills}</div>
  <div class="note">A statistical model: it can miss real vulnerabilities and flag safe code.</div>
</div>
""",
        unsafe_allow_html=True,
    )
