"""python -m paperfinder find INPUT -o OUTPUT [options]   |   python -m paperfinder merge STORE_A STORE_B"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .core import Config, find_papers
from .io import read_refs, write_results
from .keywords import SIMONS_CHECKS, search_result
from .models import Extent
from .store import Store


def _checks(args) -> dict:
    checks = dict(SIMONS_CHECKS) if args.simons else {}
    for spec in args.check or []:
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
                 file_names=args.file_names, publisher_pdf=args.publisher_pdf)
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
    checks = _checks(args)
    by_key = {r.key: search_result(r, checks) for r in ordered} if checks else None
    write_results(out, ordered, by_key)
    counts: dict = {}
    for r in ordered:
        counts[r.extent] = counts.get(r.extent, 0) + 1
    print("Done. " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) + f" -> {out}")


def cmd_merge(args) -> None:
    target = Store(args.target)
    changed = target.merge_from(args.other)
    print(f"Merged {args.other} into {args.target}: {changed} records added or improved.")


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
    f.set_defaults(fn=cmd_find)
    m = sub.add_parser("merge", help="merge store B into store A (keeps the better record per paper)")
    m.add_argument("target")
    m.add_argument("other")
    m.set_defaults(fn=cmd_merge)
    args = p.parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main()
