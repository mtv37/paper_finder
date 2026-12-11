"""Readers and writers: CSV / xlsx / JSONL / BibTeX / RIS / plain text in, JSONL / CSV / xlsx out."""
from __future__ import annotations

import csv
import json
import re
from pathlib import Path
from typing import Iterable, Optional

from . import _engine as E
from .models import PaperRef, PaperResult

# Accepted column names per PaperRef field (case-insensitive); override with `columns=`.
ALIASES = {
    "title": ["title", "article_title", "paper_title", "article title"],
    "authors": ["authors", "author", "author_list"],
    "year": ["year", "article_year", "pub_year", "publication_year"],
    "journal": ["journal", "journal_name", "venue", "source"],
    "publisher": ["publisher"],
    "doi": ["doi", "doi_url", "paper_link"],
    "pmid": ["pmid"],
    "pmcid": ["pmcid"],
    "arxiv_id": ["arxiv_id", "arxiv"],
    "pub_list_url": ["pub_list_url"],
    "key": ["key", "id", "paper_id"],
}


def _column_map(header: list[str], columns: Optional[dict]) -> dict[str, str]:
    low = {h.lower().strip(): h for h in header if h}
    out = {}
    for fld, names in ALIASES.items():
        want = [columns[fld]] if columns and fld in columns else names
        for n in want:
            if n.lower().strip() in low:
                out[fld] = low[n.lower().strip()]
                break
    return out


def _rows_to_refs(rows: list[dict], header: list[str], columns: Optional[dict]) -> list[PaperRef]:
    cmap = _column_map(header, columns)
    used = set(cmap.values())
    refs = []
    for row in rows:
        def g(f):
            v = row.get(cmap.get(f, ""), "")
            return "" if v is None or (isinstance(v, float) and v != v) else v
        kw = {f: g(f) for f in cmap}
        kw["extra"] = {k: v for k, v in row.items() if k not in used and k}
        if not (kw.get("title") or kw.get("doi") or kw.get("pmid") or kw.get("pmcid") or kw.get("arxiv_id")):
            continue
        refs.append(PaperRef(**kw))
    return refs

# --------------------------------------------------------------------------------------
# BibTeX and RIS (no third-party parser needed for the fields we use)
# --------------------------------------------------------------------------------------

_TEX_ACCENTS = {"\\'": "\u0301", "\\`": "\u0300", '\\"': "\u0308", "\\^": "\u0302", "\\~": "\u0303", "\\c": "\u0327"}


def _untex(s: str) -> str:
    """Light LaTeX clean-up: accents ({\\"o}, \\'e), protective braces, escaped symbols, whitespace."""
    import unicodedata
    s = re.sub(r"\\([ij])(?![A-Za-z])", r"\1", s)                  # dotless i / j
    s = re.sub(r"\\([\'`\"^~])\s*\{?([A-Za-z])\}?", lambda m: m.group(2) + _TEX_ACCENTS["\\" + m.group(1)], s)
    s = re.sub(r"\\c\s*\{?([A-Za-z])\}?", lambda m: m.group(1) + "\u0327", s)
    s = (s.replace("\\&", "&").replace("\\%", "%").replace("\\_", "_").replace("\\#", "#")
          .replace("---", "\u2014").replace("--", "\u2013").replace("~", " "))
    s = re.sub(r"\\[a-zA-Z]+\s*", "", s)
    s = s.replace("{", "").replace("}", "")
    return re.sub(r"\s+", " ", unicodedata.normalize("NFC", s)).strip()


def _bib_fields(body: str) -> dict:
    """Parse `name = {value}` / `"value"` / bare-number pairs from the inside of one entry (nested braces ok)."""
    out: dict = {}
    i, n = 0, len(body)
    while i < n:
        m = re.compile(r"\s*,?\s*([A-Za-z][\w\-]*)\s*=\s*").match(body, i)
        if not m:
            i += 1
            continue
        name, i = m.group(1).lower(), m.end()
        if i >= n:
            break
        if body[i] == "{":
            depth, j = 1, i + 1
            while j < n and depth:
                depth += (body[j] == "{") - (body[j] == "}")
                j += 1
            val, i = body[i + 1:j - 1], j
        elif body[i] == '"':
            j = i + 1
            while j < n and not (body[j] == '"' and body[j - 1] != "\\"):
                j += 1
            val, i = body[i + 1:j], j + 1
        else:
            m2 = re.compile(r"[^,}\n]+").match(body, i)
            val, i = (m2.group(0).strip() if m2 else ""), (m2.end() if m2 else i + 1)
        out[name] = val
    return out


def _bib_authors(raw: str) -> list[str]:
    names = []
    for a in re.split(r"\s+and\s+", _untex(raw)):
        a = a.strip()
        if not a:
            continue
        if "," not in a and " " in a:                      # "Jane Q. Doe" -> "Doe, Jane Q."
            parts = a.rsplit(" ", 1)
            a = f"{parts[1]}, {parts[0]}"
        names.append(a)
    return names


def read_bibtex(text: str) -> list[dict]:
    rows = []
    for m in re.finditer(r"@(\w+)\s*([{(])\s*([^,\s]*)\s*,", text):
        etype = m.group(1).lower()
        if etype in ("comment", "string", "preamble"):
            continue
        o, c = ("{", "}") if m.group(2) == "{" else ("(", ")")
        depth, j = 1, m.end()
        while j < len(text) and depth:
            depth += (text[j] == o) - (text[j] == c)
            j += 1
        f = _bib_fields(text[m.end():j - 1])
        doi = re.sub(r"^https?://(dx\.)?doi\.org/", "", _untex(f.get("doi", "")), flags=re.I)
        rows.append({"key": m.group(3), "title": _untex(f.get("title", "")),
                     "authors": "|".join(_bib_authors(f.get("author", ""))),
                     "year": (re.search(r"\d{4}", f.get("year", "") or f.get("date", "")) or [""])[0],
                     "journal": _untex(f.get("journal", "") or f.get("journaltitle", "") or f.get("booktitle", "")),
                     "publisher": _untex(f.get("publisher", "")), "doi": doi,
                     "pmid": f.get("pmid", ""), "pmcid": f.get("pmcid", ""),
                     "arxiv_id": f.get("eprint", "") if "arxiv" in f.get("archiveprefix", f.get("eprinttype", "")).lower() else ""})
    return _unique_bib_keys(rows)


_PLACEHOLDER_KEYS = {"", "nokey", "key", "citekey", "unknown"}


def _unique_bib_keys(rows: list[dict]) -> list[dict]:
    """Citation keys become result keys, so they must be unique. A placeholder key (empty, `nokey`, ...) is dropped so
    the paper gets the usual title/year/author hash; a real key used by a *different* paper gets `-2`, `-3`, ...
    The same paper listed twice under one key keeps the key (it is searched once)."""
    seen: dict = {}
    for r in rows:
        k = r["key"].strip()
        if k.lower() in _PLACEHOLDER_KEYS:
            r["key"] = ""
            continue
        ident = (r["doi"].lower() or " ".join(r["title"].lower().split()), r["year"])
        if k not in seen:
            seen[k] = [ident]
            continue
        if ident in seen[k]:
            continue
        seen[k].append(ident)
        r["key"] = f"{k}-{len(seen[k])}"
    return rows


def read_ris(text: str) -> list[dict]:
    rows, cur = [], None
    for line in text.splitlines():
        m = re.match(r"^([A-Z][A-Z0-9])  -\s?(.*)$", line)
        if not m:
            if cur is not None and line.strip() and cur.get("_last"):       # continuation of the previous tag
                cur[cur["_last"]][-1] += " " + line.strip()
            continue
        tag, val = m.group(1), m.group(2).strip()
        if tag == "TY":
            cur = {"_last": None}
        if cur is None:
            continue
        if tag == "ER":
            rows.append(cur)
            cur = None
            continue
        cur.setdefault(tag, []).append(val)
        cur["_last"] = tag
    out = []
    for c in rows:
        def first(*tags):
            for t in tags:
                if c.get(t):
                    return c[t][0]
            return ""
        authors = [a for t in ("AU", "A1") for a in c.get(t, [])]
        doi = first("DO", "DI")
        doi = re.sub(r"^https?://(dx\.)?doi\.org/", "", doi, flags=re.I)
        out.append({"key": first("ID"), "title": first("TI", "T1"), "authors": "|".join(authors),
                    "year": (re.search(r"\d{4}", first("PY", "Y1", "DA")) or [""])[0],
                    "journal": first("JO", "JF", "JA", "T2"), "publisher": first("PB"), "doi": doi,
                    "pmid": first("AN") if first("AN").isdigit() else "", "pmcid": "", "arxiv_id": ""})
    return out


def read_refs(path: str | Path, columns: Optional[dict] = None, sheet: Optional[str] = None) -> list[PaperRef]:
    """Read paper references. `columns` maps PaperRef fields to your column names, e.g. {"title": "ARTICLE_TITLE"}."""
    path = Path(path)
    ext = path.suffix.lower()
    if ext in (".xlsx", ".xlsm"):
        import pandas as pd
        xl = pd.ExcelFile(path)
        name = sheet or next((s for s in xl.sheet_names
                              if _column_map(list(xl.parse(s, nrows=0).columns), columns).get("title")), xl.sheet_names[0])
        df = xl.parse(name)
        rows = df.astype(object).where(df.notna(), None).to_dict("records")
        return _rows_to_refs(rows, list(df.columns), columns)
    if ext in (".csv", ".tsv"):
        with open(path, newline="", encoding="utf-8-sig") as f:
            rd = csv.DictReader(f, delimiter="\t" if ext == ".tsv" else ",")
            rows = list(rd)
            return _rows_to_refs(rows, rd.fieldnames or [], columns)
    if ext in (".jsonl", ".json"):
        with open(path, encoding="utf-8") as f:
            text = f.read().strip()
        rows = (json.loads(text) if text.startswith("[") else [json.loads(l) for l in text.splitlines() if l.strip()])
        header = list({k for r in rows for k in r})
        return _rows_to_refs(rows, header, columns)
    if ext in (".bib", ".bibtex", ".ris"):
        text = path.read_text(encoding="utf-8-sig", errors="replace")
        rows = read_bibtex(text) if ext != ".ris" else read_ris(text)
        return _rows_to_refs(rows, list(ALIASES), columns)
    # plain text: one DOI, PMID, PMCID or title per line
    refs = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        kind = E.detect_id_type(line)
        refs.append(PaperRef(**({"doi": E.DOI_RE.search(line).group(0)} if kind == "doi" else
                                {"pmcid": line} if kind == "pmcid" else
                                {"pmid": line} if kind == "pmid" else {"title": line})))
    return refs


FLAT_COLUMNS = ["key", "resolved_id", "doi", "pmid", "pmcid", "matched_title", "extent", "extent_basis", "version",
                "format", "text_source", "url", "verification", "failure_reason", "can_prove_absence", "text_chars",
                "text_path", "raw_path", "pdf_path", "pdf_status", "pdf_source", "network", "retrieved_at", "hosts_tried"]


def flatten(result: PaperResult, checks: Optional[dict] = None) -> dict:
    d = result.to_dict()
    row = {c: d.get(c, "") for c in FLAT_COLUMNS}
    row["hosts_tried"] = ", ".join(d.get("hosts_tried") or [])
    for f in ("title", "authors", "year", "journal", "publisher"):
        v = (d.get("ref") or {}).get(f, "")
        row[f"input_{f}"] = "|".join(v) if isinstance(v, list) else v
    if d.get("authors_affiliations"):
        from .affiliations import summarize
        row["affiliation_sources"] = ", ".join(d.get("affiliation_sources") or [])
        row["authors_affiliations"] = summarize(d["authors_affiliations"])
    row["sections_text"] = "\n\n".join(f"[{k}]\n{v}" for k, v in (d.get("sections") or {}).items())[:30000]
    for name, v in (checks or {}).items():
        row[name] = "" if v["hit"] is None else v["hit"]
        row[name + "_quote"] = v["quote"]
    return row


def write_results(path: str | Path, results: Iterable[PaperResult], checks_by_key: Optional[dict] = None) -> None:
    """Write JSONL (nested, lossless) or CSV / xlsx (flat) according to the file extension."""
    path = Path(path)
    results = list(results)
    ext = path.suffix.lower()
    if ext in (".jsonl", ".json"):
        with open(path, "w", encoding="utf-8") as f:
            for r in results:
                d = r.to_dict()
                if checks_by_key and r.key in checks_by_key:
                    d["checks"] = checks_by_key[r.key]
                f.write(json.dumps(d, ensure_ascii=False) + "\n")
        return
    rows = [flatten(r, (checks_by_key or {}).get(r.key)) for r in results]
    cols = list(dict.fromkeys(c for row in rows for c in row))
    if ext in (".xlsx", ".xlsm"):
        import pandas as pd
        pd.DataFrame(rows, columns=cols).to_excel(path, index=False)
    else:
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=cols)
            w.writeheader()
            w.writerows(rows)
