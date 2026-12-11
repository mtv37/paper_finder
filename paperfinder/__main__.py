"""python -m paperfinder find INPUT -o OUTPUT [options]   |   python -m paperfinder merge STORE_A STORE_B"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .core import Config, find_papers
from .io import read_refs, write_results
from .affiliations import AFFILIATION_PRESETS, check_affiliations, get_affiliations_many, summarize
from .keywords import SIMONS_CHECKS, search_result
from .models import Extent
from .store import Store


def _checks(args) -> dict:
    checks = dict(SIMONS_CHECKS) if args.simons else {}
    for spec in args.check or []:
        name, _, rx = spec.partition("=")
        checks[name.strip()] = [rx]
    return checks


def _aff_checks(args) -> dict:
    checks = {}
    for preset in args.affiliation_preset or []:
        checks.update(AFFILIATION_PRESETS[preset])
    for spec in args.affiliation_check or []:
        name, _, rx = spec.partition("=")
        checks[name.strip()] = [rx]
    return checks


def cmd_find(args) -> None:
    refs = read_refs(args.input)
    if args.limit:
        refs = refs[: args.limit]
    out = Path(args.output)
    store = Store(args.store or out.with_suffix("").as_posix() + "_store")
    cfg = Config(email=args.email or "", workers=args.workers, paper_timeout=args.paper_timeout,
                 cache_dir=str(store.root), save_raw=args.save_raw, save_pdf=args.save_pdf, network=args.network,
                 file_names=args.file_names, publisher_pdf=args.publisher_pdf,
                 affiliations=bool(args.affiliations or args.affiliation_check or args.affiliation_preset))
    retry = set()
    if args.retry_extent:
        retry |= set(args.retry_extent)
    skip = store.done_keys(retry_not_found=args.retry_not_found, retry_extents=retry,
                           retry_missing_pdf=args.retry_missing_pdf)
    keys = {r.key for r in refs}
    todo = [r for r in refs if r.key not in skip]
    print(f"{len(refs)} papers in input ({len(keys)} distinct); {len(keys & skip)} already done; "
          f"{len({r.key for r in todo})} to search. want={args.want}. Store: {store.root}", flush=True)
    n = [0]

    def on_result(r):
        store.append(r)
        n[0] += 1
        print(f"[{n[0]}] {r.key} {r.extent:<13} {r.text_source[:40]}", flush=True)

    find_papers(todo, want=args.want, config=cfg, skip_keys=skip, on_result=on_result)
    best = store.load()
    ordered, seen = [], set()
    for r in refs:
        if r.key in best and r.key not in seen:
            seen.add(r.key)
            ordered.append(best[r.key])
    checks, aff_checks = _checks(args), _aff_checks(args)
    by_key = None
    if checks or aff_checks:
        by_key = {r.key: (search_result(r, checks) if checks else {}) |
                         (check_affiliations(r.authors_affiliations, aff_checks) if aff_checks else {})
                  for r in ordered}
    write_results(out, ordered, by_key)
    counts: dict = {}
    for r in ordered:
        counts[r.extent] = counts.get(r.extent, 0) + 1
    print("Done. " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) + f" -> {out}")


def cmd_affiliations(args) -> None:
    """Fast path: affiliations only. Papers without a DOI are resolved first (want=identify)."""
    import csv, json
    from .core import find_paper
    refs = read_refs(args.input)
    if args.limit:
        refs = refs[: args.limit]
    cfg = Config(email=args.email or "", workers=args.workers)
    from .core import configure
    configure(cfg)
    for r in refs:
        if not r.doi:
            res = find_paper(r, want="identify", config=cfg)
            r.extra["_resolved_doi"] = res.doi
    doi_of = {r.key: (r.doi or r.extra.get("_resolved_doi", "")).lower() for r in refs}
    print(f"{len(refs)} papers; {sum(1 for d in doi_of.values() if d)} with a DOI. Looking up affiliations...", flush=True)
    n = [0]

    def progress(res):
        n[0] += 1
        if n[0] % 25 == 0:
            print(f"  {n[0]} done", flush=True)

    sources = tuple(s for s in ("openalex", "landing_page", "crossref") if s not in (args.skip_source or []))
    found = get_affiliations_many([d for d in doi_of.values() if d], sources, args.workers, progress)
    checks = _aff_checks(args)
    rows = []
    for r in refs:
        res = found.get(doi_of[r.key]) or {"authors": [], "sources_used": [], "title": ""}
        row = {k: ("|".join(v) if isinstance(v, list) else v) for k, v in r.__dict__.items()
               if k not in ("extra", "key", "pub_list_url", "arxiv_id") and v not in ("", None, [])}
        row.update({k: v for k, v in r.extra.items() if not k.startswith("_")})
        row["resolved_doi"] = doi_of[r.key]
        for cname, v in check_affiliations(res["authors"], checks).items():
            row[cname] = "" if v["hit"] is None else v["hit"]
            row[cname + "_authors"] = v["quote"]
        row["affiliation_sources"] = ", ".join(res["sources_used"])
        row["n_authors"] = len(res["authors"])
        row["authors_affiliations"] = summarize(res["authors"])
        row["_json"] = res["authors"]
        rows.append(row)
    out = Path(args.output)
    if out.suffix.lower() in (".jsonl", ".json"):
        with open(out, "w", encoding="utf-8") as f:
            for row in rows:
                row["authors_affiliations"] = row.pop("_json")
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
    else:
        for row in rows:
            row.pop("_json")
        cols = list(dict.fromkeys(c for row in rows for c in row))
        if out.suffix.lower() in (".xlsx", ".xlsm"):
            import pandas as pd
            pd.DataFrame(rows, columns=cols).to_excel(out, index=False)
        else:
            with open(out, "w", newline="", encoding="utf-8-sig") as f:
                w = csv.DictWriter(f, fieldnames=cols)
                w.writeheader()
                w.writerows(rows)
    for cname in checks:
        hits = sum(1 for row in rows if row[cname] == 1)
        unknown = sum(1 for row in rows if row[cname] == "")
        print(f"{cname}: {hits} papers" + (f" ({unknown} with no affiliation data)" if unknown else ""))
    print(f"-> {out}")


def cmd_merge(args) -> None:
    target = Store(args.target)
    changed = target.merge_from(args.other)
    print(f"Merged {args.other} into {args.target}: {changed} records added or improved.")


def _aff_args(p) -> None:
    p.add_argument("--affiliation-check", action="append", metavar="NAME=REGEX",
                   help="flag papers with an author whose affiliation matches REGEX (repeatable)")
    p.add_argument("--affiliation-preset", action="append", choices=sorted(AFFILIATION_PRESETS),
                   help="named set of affiliation checks, e.g. mit_bcs")


def main(argv=None) -> None:
    p = argparse.ArgumentParser(prog="paperfinder")
    sub = p.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("find", help="find papers listed in a CSV/xlsx/JSONL/text file")
    f.add_argument("input")
    f.add_argument("-o", "--output", required=True, help=".jsonl (lossless), .csv or .xlsx")
    f.add_argument("--want", choices=["acknowledgments", "full_text", "identify"], default="acknowledgments")
    f.add_argument("--email", help="contact email (or set PAPERFINDER_EMAIL)")
    f.add_argument("--workers", type=int, default=3)
    f.add_argument("--paper-timeout", type=float, default=150.0)
    f.add_argument("--store", help="store directory (default: <output>_store); makes runs resumable")
    f.add_argument("--save-raw", action="store_true", help="keep the raw XML/HTML source")
    f.add_argument("--save-pdf", action="store_true", help="keep the PDF when the source was a PDF")
    f.add_argument("--network", default="", help="label for where this ran, e.g. MIT or BU")
    f.add_argument("--publisher-pdf", action="store_true",
                   help="with --save-pdf: when there is no open-access PDF, download the publisher's PDF using this "
                        "network's access (e.g. an institutional subscription); recorded as pdf_source=publisher")
    f.add_argument("--file-names", choices=["key", "author_journal_year"], default="key",
                   help="name saved PDFs/texts by paper key (default) or FirstAuthorSurname_Journal_Year "
                        "(a clash with a different paper gets _2, _3, ...; nothing is overwritten)")
    f.add_argument("--retry-not-found", action="store_true")
    f.add_argument("--retry-missing-pdf", action="store_true",
                   help="also re-run papers that have no saved PDF (e.g. a second pass with --publisher-pdf)")
    f.add_argument("--retry-extent", action="append", choices=[e.value for e in Extent],
                   help="also re-run papers whose result had this extent (repeatable)")
    f.add_argument("--check", action="append", metavar="NAME=REGEX", help="keyword check to run on the text")
    f.add_argument("--simons", action="store_true", help="add the SCSB / Simons Foundation checks")
    f.add_argument("--limit", type=int)
    _aff_args(f)
    f.add_argument("--affiliations", action="store_true",
                   help="also collect author affiliations (OpenAlex + DOI landing page; Crossref fallback)")
    f.set_defaults(fn=cmd_find)
    a = sub.add_parser("affiliations", help="author affiliations only (fast: no text search)")
    a.add_argument("input")
    a.add_argument("-o", "--output", required=True, help=".csv, .xlsx or .jsonl")
    a.add_argument("--email", help="contact email (or set PAPERFINDER_EMAIL)")
    a.add_argument("--workers", type=int, default=4)
    a.add_argument("--skip-source", action="append", choices=["openalex", "landing_page", "crossref"])
    a.add_argument("--limit", type=int)
    _aff_args(a)
    a.set_defaults(fn=cmd_affiliations)
    m = sub.add_parser("merge", help="merge store B into store A (keeps the better record per paper)")
    m.add_argument("target")
    m.add_argument("other")
    m.set_defaults(fn=cmd_merge)
    args = p.parse_args(argv)
    for name in ("input", "output", "target", "other"):     # a quoted "~/..." is not expanded by the shell
        if getattr(args, name, None):
            setattr(args, name, str(Path(getattr(args, name)).expanduser()))
    args.fn(args)


if __name__ == "__main__":
    main()
