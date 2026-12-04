"""Thin HTTP client for the SHIELD API. Every Streamlit page talks to the API through this file.

No prediction logic lives here: the API calls shield_core.interface, and this module only sends
requests and turns failures into one error type (ApiError) that pages can show to the user.
"""

from __future__ import annotations

import os
from typing import Any

import requests

API_URL = os.environ.get("SHIELD_API_URL", "http://127.0.0.1:8000").rstrip("/")

# The first scan can be slow: the API may still be loading CodeBERT.
SCAN_TIMEOUT_S = 120
QUICK_TIMEOUT_S = 5


class ApiError(Exception):
    """A request to the API failed. `code` is the API error code, or a client-side code."""

    def __init__(self, code: str, message: str, status: int | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def _request(method: str, path: str, timeout: float, **kwargs: Any) -> dict[str, Any]:
    url = f"{API_URL}{path}"
    try:
        response = requests.request(method, url, timeout=timeout, **kwargs)
    except requests.ConnectionError as exc:
        raise ApiError("api_unreachable", f"Cannot reach the API at {API_URL}.") from exc
    except requests.Timeout as exc:
        raise ApiError("timeout", f"The API did not answer within {timeout:.0f} seconds.") from exc

    if response.ok:
        return response.json()

    # The API sends errors as {"error": {"code": ..., "message": ...}}.
    try:
        error = response.json()["error"]
        raise ApiError(error["code"], error["message"], response.status_code)
    except (ValueError, KeyError, TypeError):
        raise ApiError(
            "http_error",
            f"The API answered with HTTP {response.status_code}.",
            response.status_code,
        ) from None


def health() -> dict[str, Any]:
    return _request("GET", "/v1/health", QUICK_TIMEOUT_S)


def languages() -> list[dict[str, Any]]:
    """Enabled languages: [{"id": "python", "extensions": [...], "cwe_list": [...]}, ...]."""
    return _request("GET", "/v1/languages", QUICK_TIMEOUT_S)["languages"]


def model() -> dict[str, Any]:
    return _request("GET", "/v1/model", QUICK_TIMEOUT_S)


def scan(code: str, language: str) -> dict[str, Any]:
    """POST /v1/scan. Returns the result dict that the other pages read."""
    return _request("POST", "/v1/scan", SCAN_TIMEOUT_S, json={"code": code, "language": language})
