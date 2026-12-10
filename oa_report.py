"""Open-access report for a paperfinder run.

Usage (after `python -m paperfinder find ...` has finished):
    python oa_report.py results_store/results.jsonl --email you@example.edu

For every paper it asks Unpaywall whether the paper is open access (is_oa / oa_status / where), combines that
with what paperfinder found (extent, source, PDF saved or not and whether it came from an open-access copy or the
publisher), writes oa_report.csv next to the store and
prints the counts. Papers without a DOI are reported as "no DOI" (Unpaywall needs a DOI).
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
from collections import Counter
from pathlib import Path
from urllib.parse import quote

import requests

PMC_SOURCES = ("PMC XML", "PMC HTML", "Europe PMC")


def unpaywall(doi: str, email: str) -> dict:
    url = f"https://api.unpaywall.org/v2/{quote(doi)}?email={quote(email)}"
    for attempt in range(3):
        try:
            r = requests.get(url, timeout=20)
            if r.status_code == 404:
                return {"error": "DOI not in Unpaywall"}
            r.raise_for_status()
            return r.json()
        except requests.RequestException as exc:
            if attempt == 2:
                return {"error": f"{type(exc).__name__}"}
            time.sleep(2 * (attempt + 1))
    return {"error": "failed"}


def _pdf_source(d: dict) -> str:
    """open_access | publisher | text_source (the text's own source was a PDF); older runs lack the field."""
    if d.get("pdf_status") != "saved":
        return ""
    if d.get("pdf_source"):
        return d["pdf_source"]
    hits = {x.get("source") for x in d.get("attempts") or [] if x.get("outcome") == "hit"}
    return "open_access" if "OA PDF" in hits else "publisher" if "Publisher PDF" in hits else "text_source"


def main(argv=None) -> None:
    p = argparse.ArgumentParser()
    p.add_argument("results", help="the run's results.jsonl (in <output>_store/)")
    p.add_argument("--email", default=os.environ.get("PAPERFINDER_EMAIL", ""))
    p.add_argument("-o", "--output", help="CSV to write (default: oa_report.csv next to results.jsonl)")
    a = p.parse_args(argv)
    if not a.email:
        sys.exit("Unpaywall needs a contact email: pass --email or set PAPERFINDER_EMAIL")

    path = Path(a.results)
    recs: dict = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            d = json.loads(line)
            recs[d["key"]] = d          # later lines (retries) replace earlier ones
    out_path = Path(a.output) if a.output else path.parent / "oa_report.csv"

    rows, counts = [], Counter()
    for i, (key, d) in enumerate(recs.items(), 1):
        doi = (d.get("doi") or "").strip()
        attempts = d.get("attempts") or []
        oa_pdf_hit = any(x.get("source") == "OA PDF" and x.get("outcome") == "hit" for x in attempts)
        in_pmc = bool(d.get("pmcid")) or d.get("text_source", "") in PMC_SOURCES
        if doi:
            u = unpaywall(doi, a.email)
            is_oa = u.get("is_oa")
            oa_status = u.get("oa_status", "") or u.get("error", "")
            best = u.get("best_oa_location") or {}
            host = best.get("host_type", "")
            oa_url = best.get("url_for_pdf") or best.get("url") or ""
        else:
            is_oa, oa_status, host, oa_url = None, "no DOI", "", ""
        if is_oa is True or in_pmc or oa_pdf_hit:
            verdict = "open access"
        elif is_oa is False:
            verdict = "not open access"
        else:
            verdict = "unknown"
        counts[verdict] += 1
        rows.append({
            "key": key, "title": d.get("matched_title", ""), "doi": doi, "pmcid": d.get("pmcid", ""),
            "open_access": verdict, "unpaywall_is_oa": "" if is_oa is None else is_oa, "oa_status": oa_status,
            "oa_host": host, "oa_url": oa_url, "extent": d.get("extent", ""), "text_source": d.get("text_source", ""),
            "pdf_status": d.get("pdf_status", ""), "pdf_source": _pdf_source(d), "pdf_path": d.get("pdf_path", ""),
        })
        print(f"[{i}/{len(recs)}] {verdict:<16} {oa_status:<8} {doi or key}", flush=True)
        time.sleep(0.1)

    with out_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()) if rows else ["key"])
        w.writeheader()
        w.writerows(rows)

    n = len(rows)
    status = Counter(r["oa_status"] for r in rows if r["open_access"] == "open access")
    pdfs = Counter(r["pdf_source"] for r in rows if r["pdf_status"] == "saved")
    print(f"\n{n} papers")
    for k in ("open access", "not open access", "unknown"):
        print(f"  {k:<16} {counts[k]:>4}  ({100 * counts[k] / n:.0f}%)" if n else "")
    if status:
        print("  open access by type: " + ", ".join(f"{k or 'PMC/other'}={v}" for k, v in status.most_common()))
    print(f"  PDFs saved: {sum(pdfs.values())}"
          + (" (" + ", ".join(f"{k}={v}" for k, v in pdfs.most_common()) + ")" if pdfs else ""))
    print("  (open access = Unpaywall says OA, or in PubMed Central, or an OA PDF was downloaded;"
          " a PDF obtained through the publisher with MIT access does not count)")
    print(f"Report: {out_path}")


if __name__ == "__main__":
    main()
