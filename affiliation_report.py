"""Which papers in a list have authors from a given department? (default: MIT Brain and Cognitive Sciences)

    python affiliation_report.py seeded_in_paper.csv -o seeded_in_paper_MIT_BCS.csv --email you@example.edu
    python affiliation_report.py refs.bib -o out.xlsx --check Harvard_Psych="Psychology.*Harvard"

Reads any input paperfinder reads (csv / xlsx / jsonl / bib / ris / txt; a DOI column may be called doi, doi_url or
paper_link). Papers without a DOI are resolved first. Affiliations come from OpenAlex (50 DOIs per request) merged
with the publisher's landing-page meta tags, with Crossref as a fallback. Writes the input columns plus, for each
check, a 0/1 column (blank = no affiliation data, cannot tell) and the matching authors, and prints the hits.
With the mit_bcs preset it also writes <output>_MIT_authors.csv: one row per paper with an MIT-affiliated author,
columns DOI, Citation (APA style), BCS, Picower, McGovern (True/False).
Needs network access to api.openalex.org, doi.org + publisher sites, and api.crossref.org.
"""
from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path

from paperfinder import Config, find_paper, read_refs
from paperfinder.affiliations import (AFFILIATION_PRESETS, check_affiliations, format_citation, get_affiliations_many,
                                      summarize)
from paperfinder.core import configure


def main(argv=None) -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("input")
    p.add_argument("-o", "--output", required=True, help=".csv, .xlsx or .jsonl")
    p.add_argument("--email", default="", help="contact email for the APIs' polite pool (or PAPERFINDER_EMAIL)")
    p.add_argument("--preset", default="mit_bcs", choices=sorted(AFFILIATION_PRESETS) + ["none"])
    p.add_argument("--check", action="append", default=[], metavar="NAME=REGEX", help="extra affiliation check")
    p.add_argument("--no-landing-page", action="store_true", help="OpenAlex (+ Crossref) only: faster, may miss "
                                                                  "secondary affiliations")
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--mit-table", default=None, metavar="PATH",
                   help="with the mit_bcs preset: table of the papers with MIT-affiliated authors (DOI, citation, "
                        "BCS / Picower / McGovern), default <output>_MIT_authors.csv")
    args = p.parse_args(argv)
    args.input = str(Path(args.input).expanduser())          # a quoted "~/..." is not expanded by the shell
    args.output = str(Path(args.output).expanduser())

    checks = dict(AFFILIATION_PRESETS.get(args.preset, {}))
    for spec in args.check:
        name, _, rx = spec.partition("=")
        checks[name.strip()] = [rx]

    cfg = Config(email=args.email)
    configure(cfg)
    refs = read_refs(args.input)

    # 1. a DOI for every paper (resolve the ones without one)
    doi_of = {}
    for r in refs:
        doi = r.doi
        if not doi:
            doi = find_paper(r, want="identify", config=cfg).doi or ""
        doi_of[r.key] = doi.lower()
    print(f"{len(refs)} papers, {sum(1 for d in doi_of.values() if d)} with a DOI", flush=True)

    # 2. affiliations
    sources = ("openalex", "crossref") if args.no_landing_page else ("openalex", "landing_page", "crossref")
    done = [0]

    def progress(_):
        done[0] += 1
        if done[0] % 50 == 0:
            print(f"  {done[0]} papers looked up", flush=True)

    found = get_affiliations_many([d for d in doi_of.values() if d], sources, args.workers, progress)

    # 3. one row per input paper
    rows = []
    for r in refs:
        res = found.get(doi_of[r.key]) or {"authors": [], "sources_used": []}
        row = {"title": r.title, "year": r.year or "", "journal": r.journal, "doi": doi_of[r.key]}
        row.update(r.extra)
        for name, v in check_affiliations(res["authors"], checks).items():
            row[name] = "" if v["hit"] is None else v["hit"]
            row[name + "_authors"] = v["quote"]
        row["affiliation_sources"] = ", ".join(res["sources_used"])
        row["authors_affiliations"] = summarize(res["authors"])
        row["_citation"] = format_citation(res.get("biblio") or {"title": r.title, "year": r.year, "journal": r.journal},
                                           doi_of[r.key], [a["name"] for a in res["authors"]])
        rows.append((row, res["authors"]))

    out = Path(args.output)
    citations = {id(row): row.pop("_citation") for row, _ in rows}
    if out.suffix.lower() in (".jsonl", ".json"):
        with open(out, "w", encoding="utf-8") as f:
            for row, authors in rows:
                f.write(json.dumps(dict(row, authors_affiliations=authors), ensure_ascii=False) + "\n")
    else:
        flat = [row for row, _ in rows]
        cols = list(dict.fromkeys(c for row in flat for c in row))
        if out.suffix.lower() in (".xlsx", ".xlsm"):
            import pandas as pd
            pd.DataFrame(flat, columns=cols).to_excel(out, index=False)
        else:
            with open(out, "w", newline="", encoding="utf-8-sig") as f:
                w = csv.DictWriter(f, fieldnames=cols)
                w.writeheader()
                w.writerows(flat)

    # 4. summary
    for name in checks:
        hits = [row for row, _ in rows if row[name] == 1]
        unknown = sum(1 for row, _ in rows if row[name] == "")
        print(f"\n{name}: {len(hits)} papers" + (f"  ({unknown} with no affiliation data)" if unknown else ""))
        for row in hits:
            print(f"  {row['doi']}  {row['title'][:70]}\n      {row[name + '_authors'][:200]}")
    print(f"\n-> {out}")

    # 5. MIT table: every paper with an MIT-affiliated author (BCS / Picower / McGovern count as MIT)
    if args.preset == "mit_bcs":
        cols = {"BCS": "MIT_BCS_dept", "Picower": "MIT_Picower", "McGovern": "MIT_McGovern"}
        mit = [(row, citations[id(row)]) for row, _ in rows
               if any(row.get(c) == 1 for c in ["MIT_any", *cols.values()])]
        table = [{"DOI": row["doi"], "Citation": cit, **{k: row[c] == 1 for k, c in cols.items()}} for row, cit in mit]
        tpath = Path(args.mit_table).expanduser() if args.mit_table else out.with_name(out.stem + "_MIT_authors.csv")
        if tpath.suffix.lower() in (".xlsx", ".xlsm"):
            import pandas as pd
            pd.DataFrame(table, columns=["DOI", "Citation", *cols]).to_excel(tpath, index=False)
        else:
            with open(tpath, "w", newline="", encoding="utf-8-sig") as f:
                w = csv.DictWriter(f, fieldnames=["DOI", "Citation", *cols])
                w.writeheader()
                w.writerows(table)
        print(f"{len(table)} papers with MIT-affiliated authors -> {tpath}")


if __name__ == "__main__":
    main()
