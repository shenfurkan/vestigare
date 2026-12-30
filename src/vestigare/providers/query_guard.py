"""Query guards and Sciverse result helpers shared across layers."""

from __future__ import annotations

import math
import re

REVIEW_MAX_QUERY_CHARS = 4096

_LOCAL_PATH = re.compile(
    r"(?:^|[\s(\"'])(?:~?/|\.{1,2}/|[A-Za-z]:[\\/]|file://"
    r"|(?:candidate|literature|scratch|notes|src|paper)/)\S+",
    re.IGNORECASE,
)
_SOURCE_CODE = re.compile(
    r"(?m)^\s*(?:def\s+\w+\s*\([^\n]*\)|class\s+\w+(?:\([^\n]*\))?)\s*:\s*$"
)


def _public_query(query) -> str:
    """Accept a literal research question, not a local path or pasted code."""
    if not isinstance(query, str) or not query.strip():
        raise ValueError("Review query must not be empty")
    if _LOCAL_PATH.search(query) or "```" in query or _SOURCE_CODE.search(query):
        raise ValueError("Refusing to send local paths or code; provide a literature question instead")
    query = " ".join(query.split())
    if len(query) > REVIEW_MAX_QUERY_CHARS:
        raise ValueError(f"Review query must be at most {REVIEW_MAX_QUERY_CHARS} characters")
    return query


def _empty_result(exc: BaseException) -> bool:
    """The service reports "no matches" as HTTP 400 EMPTY_RESULT, not as zero hits."""
    response = getattr(exc, "response", None)
    if getattr(response, "status_code", None) != 400:
        return False
    try:
        return response.json().get("code") == "EMPTY_RESULT"
    except (AttributeError, ValueError):
        return False


def _score(hit):
    if not isinstance(hit, dict):
        raise ValueError("Sciverse hit must be an object")
    value = hit.get("score")
    if value is None:
        return None  # Account permissions can omit optional metadata.
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("Sciverse hit has an invalid score")
    return float(value)
