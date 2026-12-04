#!/usr/bin/env python3
"""
funding_keyword_search.py  (paperfinder/funding_cli.py)
--------------------------
Given a list of paper identifiers and a set of keywords, searches for those
keywords in funding-related sections (Acknowledgments, Funding, Grants, etc.)
of each paper's full text.

INPUT
-----
Papers can be supplied as:
  --papers FILE   Plain text file, one identifier per line.
                  Each line may be a DOI, PMID, PMCID, or free-text title.
  --xlsx FILE     Excel spreadsheet with paper metadata. By default expects
                  columns ARTICLE_TITLE and AUTHORS (override with
                  --title-col / --authors-col). The AUTHORS column improves
                  Crossref title matching but is optional.

Use --sample N to randomly draw N papers from the input (useful for testing).

FULL-TEXT RESOLUTION
--------------------
Title -> DOI via Crossref (OpenAlex fallback), then sources are tried in order.
A source yielding the acknowledgments/funding text ends the search; sources that
only yield structured grant IDs ("partial") are remembered as a fallback while the
search continues, and a miss from them is left blank rather than recorded as 0.
  1. PMC XML full text (eFetch), then the PMC HTML page
  2. PubMed grant metadata                        [partial]
  3. PubMed LinkOut publisher links
  4. OpenAlex open-access URL
  5. Unpaywall open-access URL
  6. MIT DSpace (DSpace 7 discovery API)
  7. doi.org landing page, then publisher-specific full-text URLs
  8. Europe PMC full text (grant list only = partial)
  9. Semantic Scholar open-access PDF
 10. PubMed abstract-page "Grant support"          [partial]
 11. Web search (DuckDuckGo)
 12. Investigator site (AUTHORS sheet URL, OpenAlex profile, DuckDuckGo)
 13. Preprint servers (last: acknowledgments are often less complete) —
     bioRxiv, medRxiv, arXiv, ACL Anthology, chemRxiv, OSF Preprints
  -> otherwise the partial fallback, otherwise "not found".

MULTI-PASS RUNS (--xlsx without --sample writes results back into the xlsx)
--------------------------------------------------------------------------
  * A new result replaces an existing one only if it is at least as good: more
    affirmative citation columns, then higher-priority text source, then newer.
  * --retry-not-found / --retry-zero-citations re-attempt rows on later passes.
  * --merge-from OTHER.xlsx merges two result files with the same rules.
  * The xlsx is saved atomically; a one-time <name>.bak.xlsx is kept per run.

SECTION DETECTION
-----------------
Funding-related sections are identified by heading keywords:
  Acknowledgments, Funding, Grants, Support, Financial Disclosure,
  Conflict of Interest, Competing Interests, Declaration, Sponsor.

DEDICATED CHECKS (always run, appear as their own columns)
----------------------------------------------------------
  cites_SCSB               — 1 if "Simons Center for the Social Brain", "SCSB" or
                              "MIT Simons Center" appears in the funding sections; else 0
  cites_Simons_Foundation  — 1 if "Simons Foundation" appears (tier 1); else 0
  cites_Simons_other       — tier 2: any OTHER "Simons"/"SFARI" mention (Simons
                              Investigator, Simons Institute, bare "Simons"...);
                              cites_Simons_other_type says which

  Values: 1 = cited | 0 = not found | NaN/blank = paper not accessible

OPTIONAL KEYWORD SEARCH
-----------------------
  --keywords "NIH,NSF,R01"      Comma-separated list
  --keywords-file kw.txt        One keyword per line
  For each keyword a column is added with matched context snippets (or blank).

OUTPUT
------
CSV file (default: funding_results.csv) with columns:
  identifier, resolved_id, doi, title,
  text_source      — where funding text was found (PMC, PubMed grant metadata,
                     OpenAlex, Unpaywall, bioRxiv/medRxiv/arXiv/psyArXiv,
                     Investigator site <url>), or "not found"
  cites_SCSB               — 1 / 0 / blank(NaN)
  cites_SCSB_quote         — sentence containing the match, or blank
  cites_Simons_Foundation  — 1 / 0 / blank(NaN)
  cites_Simons_Foundation_quote
  cites_Simons_other / _quote / _type   (tier 2, see above)
  matched_title            — title of the record the lookup matched (audit)
  funding_sections_found   — section headings where text was found
  [one column per extra --keyword with matched snippets],
  funding_text_excerpt     — first 500 chars of extracted funding text

Optionally also save full results as JSON with --json FILE.

USAGE EXAMPLES
--------------
  # Point directly at the spreadsheet, test on 10 random papers
  python funding_keyword_search.py \\
      --xlsx Simons_Publications.xlsx --sample 10 --verbose

  # Plain text list with extra keywords
  python funding_keyword_search.py \\
      --papers papers.txt --keywords "NIH,NSF,R01" --output results.csv

  # Full spreadsheet run, also save JSON
  python funding_keyword_search.py \\
      --xlsx Simons_Publications.xlsx --output results.csv --json results.json

REQUIREMENTS
------------
  pip install requests lxml beautifulsoup4 pandas openpyxl
"""

# The paper-finding engine (sources, extractors, matching) lives in paperfinder/_engine.py and the per-source
# pipeline in paperfinder/pipeline.py. This module is only the funding-keyword application on top of them:
# the CLI, the xlsx/csv writers, and the merge / reclassify / audit tools.
import argparse
import csv
import json
import os
import re
import shutil
import sys
import threading
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Optional
from urllib.parse import quote_plus, urlencode

import requests
from bs4 import BeautifulSoup

from . import _engine as _E
from . import pipeline as _P

# Everything the engine defines is available here by name (read-only copies: settings that can change at run time
# -- resolve_and_fetch, _http_get, CONTACT_EMAIL, PAPER_TIMEOUT, NCBI_API_KEY -- are always read as _E.<name>).
globals().update({k: v for k, v in vars(_E).items() if not k.startswith("__") and k not in globals()})

# Find papers through the source pipeline (same results as the original; see tests/test_pipeline_equivalence.py).
_E.resolve_and_fetch = _P.resolve_and_fetch_compat

# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def run(papers_input: list[str], keywords: list[str],
        authors_map: dict[str, str] = None,
        pub_list_map: dict[str, str] = None,
        publisher_map: dict[str, str] = None,
        year_map: dict = None,
        output_path: Optional[str] = None,
        verbose: bool = False,
        checkpoint_xlsx: Optional[Path] = None,
        checkpoint_every: int = 100,
        title_col: str = "ARTICLE_TITLE",
        workers: int = 3) -> list[PaperResult]:
    """
    papers_input: list of identifier strings (titles, DOIs, PMIDs, PMCIDs)
    keywords: list of keyword strings to search for
    authors_map: optional dict mapping identifier -> author string (improves Crossref matching)
    pub_list_map: optional dict mapping investigator last name (upper) -> publications page URL,
                  loaded from the AUTHORS sheet of the input xlsx
    publisher_map: optional dict mapping normalized title -> publisher name
    workers: number of parallel threads (default 3; keep ≤10 to respect NCBI rate limits)
    """
    import threading
    from concurrent.futures import ThreadPoolExecutor, as_completed

    authors_map = authors_map or {}
    pub_list_map = pub_list_map or {}
    publisher_map = publisher_map or {}
    year_map = year_map or {}
    total = len(papers_input)

    # results list keeps input order; pre-fill with None, fill by index as done
    results: list[Optional[PaperResult]] = [None] * total
    completed_count = 0
    print_lock = threading.Lock()
    ckpt_lock = threading.Lock()

    in_flight: dict = {}          # idx -> (title, start time)
    stop_heartbeat = threading.Event()

    def _heartbeat():
        while not stop_heartbeat.wait(60):
            now = time.monotonic()
            with print_lock:
                snap = sorted(((now - t0, ttl) for ttl, t0 in list(in_flight.values())), reverse=True)
                if snap:
                    print(f"  … still working: {len(snap)} in progress, longest "
                          f"{int(snap[0][0])}s ({snap[0][1][:50]})", flush=True)

    def _process_one(idx: int, identifier: str) -> tuple[int, PaperResult]:
        identifier = identifier.strip()
        in_flight[idx] = (identifier, time.monotonic())
        _tls.deadline = time.monotonic() + _E.PAPER_TIMEOUT if _E.PAPER_TIMEOUT > 0 else None
        try:
            return _process_one_inner(idx, identifier)
        finally:
            _tls.deadline = None
            in_flight.pop(idx, None)

    def _process_one_inner(idx: int, identifier: str) -> tuple[int, PaperResult]:
        authors = authors_map.get(identifier, "")

        pub_list_url = ""
        if pub_list_map and authors:
            for author_field in authors.split("|"):
                surname = author_field.strip().split(",")[0].strip().upper()
                if surname in pub_list_map:
                    pub_list_url = pub_list_map[surname]
                    break

        publisher = publisher_map.get(identifier, "")
        result = _E.resolve_and_fetch(identifier, authors=authors,
                                   pub_list_url=pub_list_url,
                                   publisher=publisher,
                                   year=year_map.get(identifier))

        if result.funding_text:
            result.keyword_hits = find_keywords_in_text(result.funding_text, keywords)
            result.dedicated_checks = run_dedicated_checks(result.funding_text)
            if _is_partial_source(result.text_source):
                # Grant IDs only (no acknowledgments prose): a miss is not
                # evidence of absence, so leave it blank (NaN) rather than 0.
                result.dedicated_checks = {
                    c: v for c, v in result.dedicated_checks.items() if v["hit"] == 1
                }
        elif result.text_source and result.text_source != "not found":
            result.dedicated_checks = {
                col: {"hit": 0, "quote": ""} for col, _ in DEDICATED_CHECKS
            }

        return idx, result

    # Filter out blank/comment lines, keep original indices for progress display
    work_items = [
        (i, identifier)
        for i, identifier in enumerate(papers_input)
        if identifier.strip() and not identifier.strip().startswith("#")
    ]

    threading.Thread(target=_heartbeat, daemon=True).start()
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {executor.submit(_process_one, i, identifier): i
                   for i, identifier in work_items}

        for future in as_completed(futures):
            nonlocal_idx = futures[future]
            try:
                idx, result = future.result()
            except Exception as exc:
                identifier = papers_input[nonlocal_idx]
                result = PaperResult(identifier=identifier)
                result.text_source = "not found"
                idx = nonlocal_idx
                with print_lock:
                    print(f"  ⚠  Error processing [{idx+1}/{total}] "
                          f"{identifier[:60]}: {exc}", flush=True)

            results[idx] = result
            completed_count_local = sum(1 for r in results if r is not None)

            with print_lock:
                label = "[not found]" if result.text_source == "not found" else f"[{result.text_source[:40]}]"
                print(f"[{completed_count_local}/{total}] {result.identifier[:70]}  {label}", flush=True)
                if verbose and result.funding_text:
                    print(f"       ✓  Sections: {result.funding_sections_found}")
                    if keywords:
                        print(f"       ✓  Keywords: {list(result.keyword_hits.keys())}")

            # Checkpoint: count completed so far; write when we hit a multiple
            if checkpoint_xlsx and checkpoint_every > 0:
                if completed_count_local % checkpoint_every == 0:
                    done_so_far = [r for r in results if r is not None]
                    with ckpt_lock:
                        with print_lock:
                            print(f"  → Checkpoint: writing {len(done_so_far)} results …", flush=True)
                        try:
                            _write_xlsx_inplace(done_so_far, keywords, checkpoint_xlsx, title_col)
                        except Exception as e:
                            print(f"  ⚠  Checkpoint write failed: {e}", file=sys.stderr)

    stop_heartbeat.set()
    # Strip any None placeholders (shouldn't happen, but be safe)
    results = [r for r in results if r is not None]

    # -- Final checkpoint ------------------------------------------------------
    if checkpoint_xlsx:
        with print_lock:
            print(f"  → Final checkpoint: writing {len(results)} results …", flush=True)
        try:
            _write_xlsx_inplace(results, keywords, checkpoint_xlsx, title_col)
        except Exception as e:
            print(f"  ⚠  Final checkpoint write failed: {e}", file=sys.stderr)

    # -- Output ---------------------------------------------------------------
    if output_path:
        _write_csv(results, keywords, output_path)
        print(f"\nResults saved to {output_path}")

    _print_summary(results, keywords)
    return results


def _write_csv(results: list[PaperResult], keywords: list[str], path: str):
    with open(path, "w", newline="", encoding="utf-8") as f:
        kw_cols = [f"kw_{re.sub(r'[^a-zA-Z0-9]', '_', kw)}" for kw in keywords]
        dedicated_cols = [col for col, _ in DEDICATED_CHECKS]
        # Interleave each check with its quote column: col, col_quote, ...
        dedicated_col_pairs = []
        for col in dedicated_cols:
            dedicated_col_pairs += [col, f"{col}_quote"]
        fieldnames = [
            "identifier", "resolved_id", "doi", "title", "text_source",
        ] + dedicated_col_pairs + [
            "cites_Simons_other_type",
            "funding_sections_found",
        ] + kw_cols + ["funding_text_excerpt"]

        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()

        for r in results:
            row = {
                "identifier": r.identifier,
                "resolved_id": r.resolved_id,
                "doi": r.doi,
                "title": r.title,
                "cites_Simons_other_type": (r.dedicated_checks.get("cites_Simons_other") or {}).get("type", ""),
                "text_source": r.text_source,
                "funding_sections_found": "; ".join(r.funding_sections_found),
                "funding_text_excerpt": r.funding_text[:500].replace("\n", " ") if r.funding_text else "",
            }
            for col in dedicated_cols:
                check = r.dedicated_checks.get(col)
                if check is None:
                    # Paper not accessible → NaN for both
                    row[col] = ""
                    row[f"{col}_quote"] = ""
                else:
                    row[col] = check["hit"]
                    row[f"{col}_quote"] = check["quote"]
            for kw, col in zip(keywords, kw_cols):
                snippets = r.keyword_hits.get(kw, [])
                row[col] = " | ".join(snippets[:3]) if snippets else ""
            writer.writerow(row)


def _write_xlsx_inplace(results: list[PaperResult], keywords: list[str],
                        xlsx_path: Path, title_col: str):
    """
    Write result columns back into the original xlsx as new columns on the
    first (data) sheet, matched by paper title.  Preserves all existing
    sheets and formatting; only adds/overwrites the result columns.
    """
    import pandas as pd
    import openpyxl
    from openpyxl.utils import get_column_letter

    # Build a lookup: normalised title → PaperResult
    # Must apply _normalize_title first (strips garbled non-ASCII from xlsx)
    # then further normalize punctuation/case for fuzzy matching.
    def _norm(s: str) -> str:
        return re.sub(r"[^\w\s]", "", _normalize_title(s)).lower().strip()

    result_map = {_norm(r.identifier): r for r in results}

    wb = openpyxl.load_workbook(xlsx_path)
    # Use the first sheet that isn't AUTHORS
    sheet_names = [s for s in wb.sheetnames if s.upper() != "AUTHORS"]
    ws = wb[sheet_names[0]]

    # Find the title column index (1-based)
    header_row = [cell.value for cell in ws[1]]
    try:
        title_idx = next(i for i, h in enumerate(header_row)
                         if str(h or "").strip() == title_col) + 1  # 1-based
    except StopIteration:
        print(f"WARNING: column '{title_col}' not found in sheet '{ws.title}'; "
              f"skipping xlsx write.", file=sys.stderr)
        return

    # Determine which new columns to add and where they start
    dedicated_cols = [col for col, _ in DEDICATED_CHECKS]
    dedicated_col_pairs = []
    for col in dedicated_cols:
        dedicated_col_pairs += [col, f"{col}_quote"]
    kw_cols = [f"kw_{re.sub(r'[^a-zA-Z0-9]', '_', kw)}" for kw in keywords]
    new_col_names = (["resolved_id", "doi", "matched_title", "text_source"] +
                     dedicated_col_pairs + ["cites_Simons_other_type"] +
                     kw_cols + ["funding_text_excerpt"])

    # Find or create each new column in the header row
    col_indices: dict[str, int] = {}  # col_name → 1-based column index
    max_col = ws.max_column
    for name in new_col_names:
        # Check if it already exists
        existing = next((i + 1 for i, h in enumerate(header_row)
                         if str(h or "").strip() == name), None)
        if existing:
            col_indices[name] = existing
        else:
            max_col += 1
            ws.cell(row=1, column=max_col, value=name)
            col_indices[name] = max_col

    # Write result rows. An existing result is only replaced if the new one is at
    # least as good (more affirmative citation columns, then higher-priority
    # source, then newer) — so a later pass that hits a transient failure or a
    # weaker source can never wipe out something found earlier.
    ts_col = col_indices["text_source"]
    excerpt_col = col_indices["funding_text_excerpt"]
    written = kept = 0
    for row_idx in range(2, ws.max_row + 1):
        title_cell = ws.cell(row=row_idx, column=title_idx).value
        if not title_cell:
            continue
        key = _norm(str(title_cell))
        r = result_map.get(key)
        if r is None:
            continue

        new_excerpt = r.funding_text[:500].replace("\n", " ") if r.funding_text else ""
        new_q = _result_quality(
            r.text_source,
            r.dedicated_checks.get("cites_SCSB", {}).get("hit"),
            r.dedicated_checks.get("cites_Simons_Foundation", {}).get("hit"),
            new_excerpt,
            r.dedicated_checks.get("cites_Simons_other", {}).get("hit"),
        )
        old_q = _result_quality(
            ws.cell(row=row_idx, column=ts_col).value,
            ws.cell(row=row_idx, column=col_indices["cites_SCSB"]).value,
            ws.cell(row=row_idx, column=col_indices["cites_Simons_Foundation"]).value,
            ws.cell(row=row_idx, column=excerpt_col).value,
            ws.cell(row=row_idx, column=col_indices["cites_Simons_other"]).value,
        )
        # A "not found" marker may still be written over an empty row (so the row
        # reads as processed), but never over an existing real result.
        if new_q[0]:
            replace = (not old_q[0]) or _is_better(new_q, old_q)
        else:
            replace = not old_q[0]
        if not replace:
            kept += 1
            continue

        ws.cell(row=row_idx, column=col_indices["resolved_id"]).value = r.resolved_id
        ws.cell(row=row_idx, column=col_indices["doi"]).value = r.doi
        ws.cell(row=row_idx, column=col_indices["matched_title"]).value = r.title or None
        ws.cell(row=row_idx, column=col_indices["cites_Simons_other_type"]).value = (
            r.dedicated_checks.get("cites_Simons_other", {}).get("type") or None)
        ws.cell(row=row_idx, column=ts_col).value = r.text_source

        for col in dedicated_cols:
            check = r.dedicated_checks.get(col, {})
            hit = check.get("hit")
            quote = check.get("quote", "")
            ws.cell(row=row_idx, column=col_indices[col]).value = (
                hit if hit is not None else None
            )
            ws.cell(row=row_idx, column=col_indices[f"{col}_quote"]).value = quote or None

        for kw in keywords:
            kw_col = f"kw_{re.sub(r'[^a-zA-Z0-9]', '_', kw)}"
            snippets = r.keyword_hits.get(kw, [])
            ws.cell(row=row_idx, column=col_indices[kw_col]).value = (
                " | ".join(snippets[:3]) if snippets else None
            )

        ws.cell(row=row_idx, column=excerpt_col).value = new_excerpt
        written += 1

    _save_xlsx_atomic(wb, xlsx_path)
    msg = (f"\nResults written back to {xlsx_path}  ({written} rows updated, "
           f"{len(new_col_names)} columns)")
    if kept:
        msg += f"; kept the existing, better result on {kept} rows"
    print(msg)


_backup_done: set = set()


def _save_xlsx_atomic(wb, xlsx_path: Path):
    """
    Save via a temp file + os.replace so an interrupted write can't corrupt the
    spreadsheet. A one-time backup (<name>.bak.xlsx) is made per run before the
    first overwrite.
    """
    xlsx_path = Path(xlsx_path)
    if str(xlsx_path) not in _backup_done and xlsx_path.exists():
        try:
            shutil.copy2(xlsx_path, xlsx_path.with_name(xlsx_path.stem + ".bak.xlsx"))
        except Exception as e:
            print(f"  WARNING: could not create backup of {xlsx_path.name}: {e}",
                  file=sys.stderr)
        _backup_done.add(str(xlsx_path))
    tmp = xlsx_path.with_name(xlsx_path.stem + ".tmp.xlsx")
    wb.save(tmp)
    os.replace(tmp, xlsx_path)


def merge_xlsx_results(target: Path, other: Path, title_col: str):
    """
    Merge the result columns of `other` into `target` (both produced by this
    script, e.g. from runs on different networks), row by row, using the same
    rules as the writer: more affirmative citation columns wins; then the
    higher-priority text source; on a full tie `other` is treated as the newer
    result and wins. Rows whose "result" is page chrome are reset to "not found"
    so they can be retried.
    """
    import openpyxl

    def sheet_of(wb):
        names = [s for s in wb.sheetnames if s.upper() != "AUTHORS"]
        return wb[names[0]]

    def norm(s) -> str:
        return re.sub(r"[^\w\s]", "", _normalize_title(str(s or ""))).lower().strip()

    wb_o = openpyxl.load_workbook(other, read_only=True, data_only=True)
    ws_o = sheet_of(wb_o)
    header_o = [str(c.value or "").strip() for c in next(ws_o.iter_rows(min_row=1, max_row=1))]
    rows_o = list(ws_o.iter_rows(min_row=2, values_only=True))
    wb_o.close()

    wb_t = openpyxl.load_workbook(target)
    ws_t = sheet_of(wb_t)
    header_t = [str(c.value or "").strip() for c in ws_t[1]]

    for need, hdr, name in ((title_col, header_t, target.name), (title_col, header_o, other.name),
                            ("text_source", header_o, other.name)):
        if need not in hdr:
            print(f"ERROR: column '{need}' not found in {name}", file=sys.stderr)
            sys.exit(1)

    result_cols = [c for c in header_o
                   if c in ("resolved_id", "doi", "matched_title", "text_source", "cites_SCSB",
                            "cites_SCSB_quote", "cites_Simons_Foundation",
                            "cites_Simons_Foundation_quote", "cites_Simons_other",
                            "cites_Simons_other_quote", "cites_Simons_other_type",
                            "funding_text_excerpt")
                   or c.startswith("kw_")]
    col_t = {}
    for name in result_cols:                       # create any missing columns in target
        if name in header_t:
            col_t[name] = header_t.index(name) + 1
        else:
            header_t.append(name)
            col_t[name] = len(header_t)
            ws_t.cell(row=1, column=col_t[name], value=name)

    def getv(row, name):
        return row[header_o.index(name)] if name in header_o else None

    best_o: dict[str, tuple] = {}                  # best row of `other` per title
    for row in rows_o:
        t = getv(row, title_col)
        if not t:
            continue
        k = norm(t)
        q = _result_quality(getv(row, "text_source"), getv(row, "cites_SCSB"),
                            getv(row, "cites_Simons_Foundation"),
                            getv(row, "funding_text_excerpt"), getv(row, "cites_Simons_other"))
        if k not in best_o or _is_better(q, best_o[k][0]):
            best_o[k] = (q, row)

    def tv(r_idx: int, name: str):
        return ws_t.cell(row=r_idx, column=col_t[name]).value if name in col_t else None

    title_idx = header_t.index(title_col) + 1
    replaced = reset = 0
    for r_idx in range(2, ws_t.max_row + 1):
        t = ws_t.cell(row=r_idx, column=title_idx).value
        if not t:
            continue
        old_ts = tv(r_idx, "text_source")
        old_q = _result_quality(old_ts, tv(r_idx, "cites_SCSB"),
                                tv(r_idx, "cites_Simons_Foundation"),
                                tv(r_idx, "funding_text_excerpt"), tv(r_idx, "cites_Simons_other"))
        hit = best_o.get(norm(t))
        if (hit and _is_better(hit[0], old_q)
                and (hit[0] != old_q or str(getv(hit[1], "text_source") or "") != str(old_ts or ""))):
            for name in result_cols:
                ws_t.cell(row=r_idx, column=col_t[name]).value = getv(hit[1], name)
            replaced += 1
        elif (not old_q[0]) and str(old_ts or "").strip() not in ("", "nan", "not found"):
            # existing "result" is page chrome and nothing better exists → not a result
            for name in result_cols:
                if name not in ("resolved_id", "doi", "matched_title"):
                    ws_t.cell(row=r_idx, column=col_t[name]).value = None
            ws_t.cell(row=r_idx, column=col_t["text_source"]).value = "not found"
            reset += 1

    _save_xlsx_atomic(wb_t, target)
    print(f"Merged {other.name} into {target.name}: {replaced} rows replaced with a better "
          f"result; {reset} chrome-only rows reset to 'not found'.")


def _find_data_sheet(wb, title_col: str):
    for w in wb.worksheets:
        if title_col in [str(c.value or "").strip() for c in w[1]]:
            return w
    return wb.active


def reclassify_xlsx(path: Path, title_col: str = "ARTICLE_TITLE"):
    """
    Offline migration (no network) of an xlsx produced before the tiering change.
    Uses the stored quote sentences, which are exact for these cases:
      * Foundation=1 whose quote lacks "Simons Foundation" was a bare-"Simons"
        match -> Foundation=0, other=1 (+type from the quote).
      * Foundation=0 on a full-text source -> other=0 (the old check included
        bare "Simons", so there is none).
      * Foundation=1 with a real "Simons Foundation" quote -> other is not
        derivable (the quote is only the first match) and stays blank.
      * SCSB not 1 but the stored quotes/excerpt contain "MIT Simons Center" -> 1.
    """
    import openpyxl
    wb = openpyxl.load_workbook(path)
    ws = _find_data_sheet(wb, title_col)
    header = [str(c.value or "").strip() for c in ws[1]]
    col = {}
    for name in ("text_source", "cites_SCSB", "cites_SCSB_quote", "cites_Simons_Foundation",
                 "cites_Simons_Foundation_quote", "cites_Simons_other",
                 "cites_Simons_other_quote", "cites_Simons_other_type", "funding_text_excerpt"):
        if name in header:
            col[name] = header.index(name) + 1
        else:
            header.append(name)
            col[name] = len(header)
            ws.cell(row=1, column=col[name], value=name)

    def g(r, n):
        return ws.cell(row=r, column=col[n]).value

    def st(r, n, v):
        ws.cell(row=r, column=col[n]).value = v

    n_bare = n_zero = n_scsb = 0
    mit_re = re.compile(DEDICATED_CHECKS[0][1][2], re.IGNORECASE)
    for r in range(2, ws.max_row + 1):
        ts = str(g(r, "text_source") or "").strip()
        if ts in ("", "nan", "not found") or g(r, "cites_Simons_Foundation") is None:
            continue
        if _looks_like_chrome(str(g(r, "funding_text_excerpt") or "")):
            continue
        sf = g(r, "cites_Simons_Foundation")
        q = str(g(r, "cites_Simons_Foundation_quote") or "")
        if _cell_is_one(sf) and not re.search(r"Simons\s+Foundation", q, re.IGNORECASE):
            om = _simons_other_match(q)
            st(r, "cites_Simons_Foundation", 0)
            st(r, "cites_Simons_Foundation_quote", None)
            if om:
                st(r, "cites_Simons_other", 1)
                st(r, "cites_Simons_other_quote", q)
                st(r, "cites_Simons_other_type", om[1])
            # else: the old bare match was part of an SCSB phrase ("Simons Center
            # for the Social Brain"), i.e. not tier 2; other stays unknown (blank).
            n_bare += 1 if om else 0
        elif (not _cell_is_one(sf) and not _is_partial_source(ts)
              and g(r, "cites_Simons_other") is None):
            st(r, "cites_Simons_other", 0)
            n_zero += 1
        if not _cell_is_one(g(r, "cites_SCSB")) and not _is_partial_source(ts):
            blob = (f"{g(r, 'cites_Simons_Foundation_quote') or ''} "
                    f"{g(r, 'cites_Simons_other_quote') or ''} "
                    f"{g(r, 'funding_text_excerpt') or ''}")
            m = mit_re.search(blob)
            if m:
                st(r, "cites_SCSB", 1)
                st(r, "cites_SCSB_quote", _extract_sentence(blob, m))
                n_scsb += 1
    _save_xlsx_atomic(wb, path)
    print(f"Reclassified {path.name}: {n_bare} bare-'Simons' rows moved to tier 2, "
          f"{n_zero} rows set other=0, {n_scsb} rows upgraded to SCSB via 'MIT Simons Center'.")


def audit_matches(path: Path, title_col: str = "ARTICLE_TITLE", year_col: str = "ARTICLE_YEAR",
                  authors_col: str = "AUTHORS", reset: bool = False,
                  only_mismatch: bool = False, reset_reasons=None):
    """
    Re-verify, from Crossref metadata only (one cheap call per distinct DOI, no
    full-text fetching), that each stored DOI belongs to the paper in the row:
    same year (+/-2) and the row's first author among the DOI's authors.
    Adds a 'match_check' column (ok / MISMATCH / unchecked). With reset=True,
    mismatching rows are set back to 'not found' so --retry-not-found re-runs
    them with the verified lookup.
    """
    import openpyxl
    wb = openpyxl.load_workbook(path)
    ws = _find_data_sheet(wb, title_col)
    header = [str(c.value or "").strip() for c in ws[1]]
    for need in ("doi", "text_source", title_col):
        if need not in header:
            print(f"ERROR: column '{need}' missing; run the search first.", file=sys.stderr)
            return
    ci = {n: header.index(n) + 1 for n in header if n}
    for extra in ("match_check", "match_detail"):
        if extra not in ci:
            ci[extra] = max(ci.values()) + 1
            ws.cell(row=1, column=ci[extra], value=extra)
    cache: dict = {}

    def crossref_meta(doi: str):
        if doi in cache:
            return cache[doi]
        meta = None
        try:
            r = _E._http_get(f"{CROSSREF_API}/{quote_plus(doi)}",
                          headers={**HEADERS, "User-Agent":
                                   f"FundingKeywordSearch/1.0 (mailto:{_E.CONTACT_EMAIL})"},
                          timeout=15)
            if r.status_code == 200:
                m = r.json().get("message", {})
                yrs = []
                for k in ("issued", "published-print", "published-online"):
                    try:
                        yrs.append(m[k]["date-parts"][0][0])
                    except (KeyError, IndexError, TypeError):
                        pass
                meta = ([y for y in yrs if y], [a.get("family", "") for a in m.get("author", [])],
                        (m.get("title") or [""])[0], m.get("type", ""))
        except Exception:
            pass
        cache[doi] = meta
        return meta

    ok = bad = unk = 0
    by_reason: dict = {}
    for r in range(2, ws.max_row + 1):
        doi = str(ws.cell(row=r, column=ci["doi"]).value or "").strip()
        ts = str(ws.cell(row=r, column=ci["text_source"]).value or "").strip()
        if not doi or ts in ("", "nan"):
            continue
        if only_mismatch and str(ws.cell(row=r, column=ci["match_check"]).value or "") != "MISMATCH":
            continue
        meta = crossref_meta(doi)
        if meta is None:
            ws.cell(row=r, column=ci["match_check"]).value = "unchecked"
            unk += 1
            continue
        year = ws.cell(row=r, column=ci[year_col]).value if year_col in ci else None
        authors = str(ws.cell(row=r, column=ci[authors_col]).value or "") if authors_col in ci else ""
        # The title was already matched when the DOI was chosen, so only year and
        # first author decide here (overlap 0.5 = no near-exact-title leniency).
        reason = _verify_reason(0.5, meta[0], meta[1], year, authors)
        if _is_non_article_doi(doi) or meta[3] in _NON_ARTICLE_TYPES:
            reason = "non-article DOI"
        detail = (f"{reason}: Crossref says '{meta[2][:80]}' {meta[0][:2]} "
                  f"by {', '.join(meta[1][:2])} ({meta[3]})") if reason else ""
        ws.cell(row=r, column=ci["match_detail"]).value = detail or None
        if not reason:
            ws.cell(row=r, column=ci["match_check"]).value = "ok"
            ok += 1
        else:
            ws.cell(row=r, column=ci["match_check"]).value = "MISMATCH"
            bad += 1
            by_reason[reason] = by_reason.get(reason, 0) + 1
            if reset and (reset_reasons is None or reason in reset_reasons):
                ws.cell(row=r, column=ci["text_source"]).value = "not found"
                for n in ("cites_SCSB", "cites_SCSB_quote", "cites_Simons_Foundation",
                          "cites_Simons_Foundation_quote", "cites_Simons_other",
                          "cites_Simons_other_quote", "cites_Simons_other_type",
                          "funding_text_excerpt", "doi", "resolved_id", "matched_title"):
                    if n in ci:
                        ws.cell(row=r, column=ci[n]).value = None
    _save_xlsx_atomic(wb, path)
    print(f"Audit of {path.name}: {ok} ok, {bad} MISMATCH{' (reset to not found)' if reset else ''}, "
          f"{unk} could not be checked ({len(cache)} distinct DOIs queried).")
    if by_reason:
        print("  MISMATCH by reason: " + ", ".join(f"{k}={v}" for k, v in sorted(by_reason.items())))


def _print_summary(results: list[PaperResult], keywords: list[str]):
    total      = len(results)
    fetched    = sum(1 for r in results if r.text_source and r.text_source != "not found")
    not_found  = sum(1 for r in results if r.text_source == "not found")

    print("\n" + "="*60)
    print(f"SUMMARY: {total} papers | {fetched} with funding text | {not_found} not found")
    print("="*60)

    for col, _ in DEDICATED_CHECKS:
        cited  = sum(1 for r in results if r.dedicated_checks.get(col, {}).get("hit") == 1)
        no_hit = sum(1 for r in results if r.dedicated_checks.get(col, {}).get("hit") == 0)
        na     = sum(1 for r in results if col not in r.dedicated_checks)
        print(f"  {col}: {cited} cited | {no_hit} not found | {na} inaccessible (N/A)")

    if keywords:
        kw_counts = {kw: sum(1 for r in results if kw in r.keyword_hits) for kw in keywords}
        for kw, cnt in kw_counts.items():
            print(f"  Keyword '{kw}': found in {cnt}/{fetched} papers with full text")


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Search funding/acknowledgment sections of papers for keywords."
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--papers", "-p",
        help="Text file with one paper identifier per line (DOI, PMID, PMCID, or title).")
    group.add_argument("--xlsx", "-x",
        help="Excel spreadsheet with paper metadata (expects ARTICLE_TITLE and optionally AUTHORS columns).")
    parser.add_argument("--title-col", default="ARTICLE_TITLE",
        help="Column name for paper titles in --xlsx (default: ARTICLE_TITLE).")
    parser.add_argument("--authors-col", default="AUTHORS",
        help="Column name for authors in --xlsx (default: AUTHORS).")
    parser.add_argument("--sample", type=int, default=0,
        help="If > 0, randomly sample this many papers from the input (useful for testing).")
    parser.add_argument("--keywords", "-k",
        help="Comma-separated list of keywords to search for.")
    parser.add_argument("--keywords-file", "-K",
        help="Text file with one keyword per line.")
    parser.add_argument("--output", "-o", default="funding_results.csv",
        help="Output CSV file path (default: funding_results.csv).")
    parser.add_argument("--verbose", "-v", action="store_true",
        help="Print per-paper detail during processing.")
    parser.add_argument("--checkpoint", "-c", type=int, default=100,
        help="Write results back to xlsx every N papers (default: 100). Use 0 to disable.")
    parser.add_argument("--workers", "-w", type=int, default=3,
        help="Number of parallel threads (default: 3). Keep ≤10 to respect NCBI rate limits.")
    parser.add_argument("--email", default=None,
        help="Contact email for API requests (Unpaywall, OpenAlex, Crossref). "
             "Default: the PAPERFINDER_EMAIL environment variable. Required by Unpaywall.")
    parser.add_argument("--retry-not-found", action="store_true",
        help="Re-attempt papers previously marked 'not found' (useful when retrying on a new network).")
    parser.add_argument("--retry-zero-citations", action="store_true",
        help="Re-attempt found papers where both cites_SCSB and cites_Simons_Foundation are 0, "
             "in case a higher-priority source finds the citations.")
    parser.add_argument("--ncbi-api-key", default=None,
        help="NCBI API key (raises the E-utilities limit from 3 to 10 requests/s). "
             "Can also be set via the NCBI_API_KEY environment variable.")
    parser.add_argument(
        "--reclassify", action="store_true",
        help="Offline migration of an older xlsx to the tiered columns "
             "(cites_Simons_other etc.). Requires --xlsx. No network.")
    parser.add_argument(
        "--audit-matches", action="store_true",
        help="Verify each stored DOI against Crossref (year +/-2, first author) and "
             "add a match_check column. Requires --xlsx.")
    parser.add_argument(
        "--audit-reset", action="store_true",
        help="With --audit-matches: reset MISMATCH rows to 'not found' so "
             "--retry-not-found re-runs them.")
    parser.add_argument(
        "--audit-recheck", action="store_true",
        help="With --audit-matches: only re-check rows already marked MISMATCH (fast); "
             "fills match_detail with the reason and what Crossref says.")
    parser.add_argument(
        "--audit-reset-reasons", metavar="LIST", default=None,
        help="With --audit-reset: only reset mismatches of these reasons, comma-separated "
             "(non-article DOI, year, author). Default: all.")
    parser.add_argument(
        "--paper-timeout", type=float, default=150.0, metavar="SECONDS",
        help="Max seconds spent on one paper (default 150; 0 = no limit). A paper that "
             "runs out of time is recorded as 'not found' and retried by --retry-not-found.")
    parser.add_argument(
        "--retry-preprint", action="store_true",
        help="Re-attempt rows whose full text came from a preprint server, so a "
             "published full-text version is used if one can now be found.")
    parser.add_argument(
        "--retry-partial", action="store_true",
        help="Re-attempt rows whose only source is partial (PubMed / Europe PMC grant "
             "IDs or PubMed abstract), in case full text can now be found.")
    parser.add_argument(
        "--retry-no-scsb", action="store_true",
        help="Re-attempt found rows where cites_SCSB is not 1 (use after the SCSB "
             "pattern was broadened or PDF footnote scanning was added).")
    parser.add_argument("--merge-from", metavar="OTHER_XLSX", default=None,
        help="Don't search; merge the results in OTHER_XLSX into --xlsx instead "
             "(e.g. combine runs done on different networks). Per row: more affirmative "
             "citation columns wins, then the higher-priority text source, then OTHER "
             "(treated as the newer file).")
    parser.add_argument("--ezproxy", nargs="+", metavar="BASE_URL",
        help="One or more EZproxy base URLs to retry through when a publisher blocks access. "
             "MIT: https://libproxy.mit.edu/login?url=  "
             "BU:  https://ezproxy.bu.edu/login?url=  "
             "Example: --ezproxy https://libproxy.mit.edu/login?url=")
    parser.add_argument("--json", "-j",
        help="Also save full results as JSON to this path.")
    args = parser.parse_args()
    _E.PAPER_TIMEOUT = args.paper_timeout
    if args.ncbi_api_key:
        _E.NCBI_API_KEY = args.ncbi_api_key

    if args.reclassify or args.audit_matches:
        if not args.xlsx:
            print("ERROR: --reclassify / --audit-matches require --xlsx.", file=sys.stderr)
            sys.exit(1)
        if args.email:
            _E.CONTACT_EMAIL = args.email
            HEADERS["User-Agent"] = f"FundingKeywordSearch/1.0 (mailto:{_E.CONTACT_EMAIL}; research tool)"
        if args.reclassify:
            reclassify_xlsx(Path(args.xlsx), args.title_col)
        if args.audit_matches:
            audit_matches(Path(args.xlsx), args.title_col, reset=args.audit_reset,
                          only_mismatch=args.audit_recheck,
                          reset_reasons=([x.strip() for x in args.audit_reset_reasons.split(",")]
                                         if args.audit_reset_reasons else None))
        return

    if args.merge_from:
        if not args.xlsx:
            print("ERROR: --merge-from requires --xlsx (the file to merge into).", file=sys.stderr)
            sys.exit(1)
        merge_xlsx_results(Path(args.xlsx), Path(args.merge_from), args.title_col)
        return

    # Load papers
    papers: list[str] = []
    authors_map: dict[str, str] = {}
    pub_list_map: dict[str, str] = {}
    publisher_map: dict[str, str] = {}
    year_map: dict = {}

    if args.papers:
        papers_path = Path(args.papers)
        if not papers_path.exists():
            print(f"ERROR: papers file not found: {papers_path}", file=sys.stderr)
            sys.exit(1)
        papers = [l.strip() for l in papers_path.read_text().splitlines() if l.strip()]

    elif args.xlsx:
        try:
            import pandas as pd
        except ImportError:
            print("ERROR: pandas required for --xlsx. Run: pip install pandas openpyxl", file=sys.stderr)
            sys.exit(1)
        xlsx_path = Path(args.xlsx)
        if not xlsx_path.exists():
            print(f"ERROR: xlsx file not found: {xlsx_path}", file=sys.stderr)
            sys.exit(1)
        df = pd.read_excel(xlsx_path)
        if args.title_col not in df.columns:
            print(f"ERROR: column '{args.title_col}' not found. Available: {list(df.columns)}", file=sys.stderr)
            sys.exit(1)
        df = df.dropna(subset=[args.title_col])
        norm_titles = [_normalize_title(str(t)) for t in df[args.title_col].tolist()]
        # One lookup per distinct title (the sheet has one row per paper/author
        # pair, so titles repeat); results are written back to every matching row.
        papers = list(dict.fromkeys(norm_titles))
        # Key the maps by the NORMALIZED title — that is the identifier the
        # pipeline looks them up with. (Keying by the raw title silently dropped
        # AUTHORS for every title that normalization changes.)
        if args.authors_col in df.columns:
            for nt, a in zip(norm_titles, df[args.authors_col].fillna("").tolist()):
                if a and not authors_map.get(nt):
                    authors_map[nt] = a
        if "ARTICLE_YEAR" in df.columns:
            for nt, y in zip(norm_titles, df["ARTICLE_YEAR"].tolist()):
                if pd.notna(y) and nt not in year_map:
                    year_map[nt] = y
        if "PUBLISHER" in df.columns:
            for nt, pub in zip(norm_titles, df["PUBLISHER"].fillna("").tolist()):
                if pub and not publisher_map.get(nt):
                    publisher_map[nt] = pub

        # Resume support: skip papers already processed in a previous run.
        #   (default)                 skip everything that has a result or "not found"
        #   --retry-not-found         also re-attempt "not found" rows (and "found" rows
        #                             whose text was really page chrome — see _looks_like_chrome)
        #   --retry-zero-citations    also re-attempt found rows with no affirmative
        #                             citation (blank counts: partial sources leave it blank)
        # Rows are per paper/author pair, so a title shared by several rows is
        # re-attempted if ANY of its rows qualifies.
        if not args.sample and "text_source" in df.columns:
            has_cites_cols = all(c in df.columns
                                 for c in ("cites_SCSB", "cites_Simons_Foundation"))
            done_titles: set[str] = set()
            retry_nf: set[str] = set()
            retry_zero: set[str] = set()

            for _, row in df.iterrows():
                ts = row.get("text_source", "")
                ts_str = str(ts).strip() if ts is not None else ""
                norm_title = _normalize_title(str(row[args.title_col]))

                if ts_str in ("", "nan"):
                    continue  # unprocessed — always run

                excerpt = str(row.get("funding_text_excerpt", "") or "")
                if ts_str == "not found" or _looks_like_chrome(excerpt):
                    (retry_nf if args.retry_not_found else done_titles).add(norm_title)
                elif args.retry_preprint and _is_preprint_source(ts_str):
                    retry_zero.add(norm_title)
                elif args.retry_partial and _is_partial_source(ts_str):
                    retry_zero.add(norm_title)
                elif (args.retry_no_scsb and has_cites_cols
                      and not _cell_is_one(row.get("cites_SCSB"))):
                    retry_zero.add(norm_title)
                elif (args.retry_zero_citations and has_cites_cols
                      and not (_cell_is_one(row.get("cites_SCSB"))
                               or _cell_is_one(row.get("cites_Simons_Foundation")))):
                    retry_zero.add(norm_title)
                else:
                    done_titles.add(norm_title)

            already_done = done_titles - retry_nf - retry_zero
            if already_done:
                papers = [p for p in papers if p not in already_done]
                parts = []
                if retry_nf:
                    parts.append(f"retrying {len(retry_nf)} 'not found' papers")
                if retry_zero:
                    parts.append(f"retrying {len(retry_zero)} papers with no citation found")
                retry_msg = (", " + ", ".join(parts)) if parts else ""
                print(f"Resume: skipping {len(already_done)} already-processed papers"
                      f"{retry_msg}, {len(papers)} remaining.")

        # Load investigator pub-list URLs from the AUTHORS sheet if present
        pub_list_map: dict[str, str] = {}
        try:
            xl = pd.ExcelFile(xlsx_path)
            if "AUTHORS" in xl.sheet_names:
                df_authors = xl.parse("AUTHORS")
                for _, row in df_authors.iterrows():
                    name = str(row.get("FULL_NAME", "") or "").strip()
                    url  = str(row.get("INVESTIGATOR_SITE_PUB_LIST", "") or "").strip()
                    if name and url and url.lower() not in ("nan", "none", ""):
                        # Key by last name only (everything before the first comma)
                        last = name.split(",")[0].strip().upper()
                        if last:
                            pub_list_map[last] = url
                if pub_list_map:
                    print(f"Loaded {len(pub_list_map)} investigator pub-list URLs from AUTHORS sheet.")
        except Exception as e:
            print(f"Warning: could not load AUTHORS sheet: {e}", file=sys.stderr)

    if args.sample and args.sample < len(papers):
        import random
        papers = random.sample(papers, args.sample)
        print(f"Sampled {args.sample} papers.")

    # Override contact email if supplied
    if args.email:
        _E.CONTACT_EMAIL = args.email
        HEADERS["User-Agent"] = f"FundingKeywordSearch/1.0 (mailto:{_E.CONTACT_EMAIL}; research tool)"
        print(f"Using contact email: {_E.CONTACT_EMAIL}")
    elif not _E.CONTACT_EMAIL:
        print("WARNING: no contact email set (use --email or the PAPERFINDER_EMAIL "
              "environment variable). Unpaywall will refuse requests without one.")

    # Configure EZproxy bases (global, used by try_fetch_html / fetch_pdf_bytes)
    if args.ezproxy:
        _EZPROXY_BASES.extend(args.ezproxy)
        print(f"EZproxy bases configured: {_EZPROXY_BASES}")

    # Load keywords
    keywords = []
    if args.keywords:
        keywords = [k.strip() for k in args.keywords.split(",") if k.strip()]
    if args.keywords_file:
        kf = Path(args.keywords_file)
        if kf.exists():
            keywords += [l.strip() for l in kf.read_text().splitlines() if l.strip()]
    keywords = list(dict.fromkeys(keywords))  # deduplicate, preserve order
    dedicated_labels = [col for col, _ in DEDICATED_CHECKS]
    print(f"Papers: {len(papers)}  |  Dedicated checks: {dedicated_labels}  |  Extra keywords: {keywords or '(none)'}")

    # Checkpointing only applies to full xlsx runs (not --sample)
    ckpt_xlsx = Path(args.xlsx) if (args.xlsx and not args.sample) else None

    results = run(papers, keywords, authors_map=authors_map,
                  pub_list_map=pub_list_map,
                  publisher_map=publisher_map,
                  year_map=year_map,
                  output_path=args.output if args.sample else None,
                  verbose=args.verbose,
                  checkpoint_xlsx=ckpt_xlsx,
                  checkpoint_every=args.checkpoint,
                  title_col=args.title_col,
                  workers=args.workers)

    # When running on the full spreadsheet (no --sample), final write is already
    # handled by the final checkpoint inside run(). Skip duplicate write.
    if args.xlsx and not args.sample and args.checkpoint == 0:
        # Checkpointing was disabled — do a single write at the end
        _write_xlsx_inplace(results, keywords, Path(args.xlsx), args.title_col)
    elif args.sample:
        # Sample run: write to the CSV output as before
        _write_csv(results, keywords, args.output)
        print(f"\nResults saved to {args.output}")

    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump([asdict(r) for r in results], f, indent=2)
        print(f"JSON saved to {args.json}")



if __name__ == "__main__":
    main()
