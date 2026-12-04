"""Keyword layer on top of PaperResult: tri-state hits (1 / 0 / None)."""
from __future__ import annotations

import re
from typing import Optional

from .models import PaperResult


def _sentence(text: str, m: re.Match, width: int = 300) -> str:
    start = max(text.rfind(". ", 0, m.start()) + 2, m.start() - width)
    end_dot = text.find(". ", m.end())
    end = min(end_dot + 1 if end_dot != -1 else len(text), m.end() + width)
    return text[max(start, 0):end].strip()


def result_text(result: PaperResult) -> str:
    """Best available text: the full text file if saved, else the extracted sections."""
    if result.text_path:
        try:
            return open(result.text_path, encoding="utf-8").read()
        except OSError:
            pass
    return "\n\n".join(f"[{k}]\n{v}" for k, v in result.sections.items())


def search_text(text: str, checks: dict[str, list[str]]) -> dict[str, dict]:
    """checks = {name: [regex, ...]} -> {name: {"hit": 1|0, "quote": str}} (case-insensitive)."""
    out = {}
    for name, patterns in checks.items():
        m = next((mm for p in patterns if (mm := re.search(p, text, re.I))), None)
        out[name] = {"hit": 1 if m else 0, "quote": _sentence(text, m) if m else ""}
    return out


def search_result(result: PaperResult, checks: dict[str, list[str]], text: Optional[str] = None) -> dict[str, dict]:
    """Tri-state: a miss is reported as hit=None (unknown, not 0) when the text cannot prove absence
    (metadata-only, abstract-only, not found). A hit is always reported as 1."""
    text = text if text is not None else result_text(result)
    found = search_text(text, checks) if text else {n: {"hit": 0, "quote": ""} for n in checks}
    for v in found.values():
        if v["hit"] == 0 and not result.can_prove_absence:
            v["hit"] = None
    return found


# The funding project's checks, as named tiers.
SIMONS_CHECKS = {
    "cites_SCSB": [r"Simons\s+Center\s+for\s+(?:the\s+)?Social\s+Brain", r"\bSCSB\b",
                   r"\bMIT(?:['’]s)?[\s\-–]+Simons\s+Center\b"],
    "cites_Simons_Foundation": [r"Simons\s+Foundation"],
}
