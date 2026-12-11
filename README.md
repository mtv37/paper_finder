# paperfinder

Find the text of scientific papers from title / authors / year / journal / identifiers, and report what was found
(extent, version, source, match confidence). Design: `paperfinder_spec.md`.

Mai-Anh Vu, November 2026, with Claude Sonnet 5.5

## Library
```python
from paperfinder import find_paper, find_papers, PaperRef, Config, search_result, SIMONS_CHECKS

cfg = Config(email="you@example.edu",          # or set PAPERFINDER_EMAIL; never hard-code it in code you share
             cache_dir="store", save_raw=True, save_pdf=True, network="MIT")
r = find_paper(PaperRef(title="...", authors=["Doe, Jane"], year=2020), want="full_text", config=cfg)
r.extent        # full_text | article_page | abstract_only | metadata_only | not_found
r.version       # published | preprint
r.text_source, r.doi, r.pmcid, r.verification, r.failure_reason, r.pdf_path
search_result(r, SIMONS_CHECKS)   # {"cites_SCSB": {"hit": 1 | 0 | None, "quote": ...}, ...}  (None = cannot tell)
```
`want`: `"acknowledgments"` (stop at the first funding/acknowledgment section), `"full_text"` (keep going past short
landing pages and partial sources until a source gives the whole paper; shorter hits are kept as fallbacks),
`"identify"` (resolve DOI / PMID / PMCID only).

`r.attempts` is the per-source log of what was tried, in order: `{source, outcome, url, ms, detail, via}` with outcome
`hit | partial | kept | no_text | no_candidate | skipped | error | timeout` (`via` = which identifier was being used).
With `save_pdf=True` and a `cache_dir`, when the text came from XML/HTML the library also asks Europe PMC (for papers with
a PMCID; PMC's own PDF links sit behind a browser check), Unpaywall, OpenAlex and Semantic Scholar for an open-access PDF, checks it is really a PDF of this paper (header + title words), and logs the
try as the `OA PDF` attempt. With `publisher_pdf=True` (`--publisher-pdf`) and no open-access PDF, it then downloads the
publisher's PDF using whatever access the network has (an institutional subscription, or the EZproxy if one is set): the
PDF link on the DOI landing page (`citation_pdf_url`, following Elsevier's redirect page), then the publisher's standard PDF
address for the DOI prefix. That try is logged as `Publisher PDF`. `pdf_source` records where the saved PDF came from:
`open_access`, `publisher`, or `text_source` (the source that gave the text was itself a PDF). PDF downloads get their own
time budget (`pdf_budget`, 90 s). Some publishers refuse scripted downloads even with access; those show as `Publisher PDF`
`no_text`. When the search found less than the full text but a PDF was downloaded, the PDF's text becomes the paper's
text (`text_source` `OA PDF` / `Publisher PDF`, `format` pdf).

## Command line
```
python -m paperfinder find papers.xlsx -o results.jsonl --want full_text --email you@example.edu --network MIT
python -m paperfinder find papers.csv  -o results.xlsx --simons --retry-not-found
python -m paperfinder find refs.bib -o results.xlsx --want full_text --save-pdf --publisher-pdf --file-names author_journal_year
python -m paperfinder find refs.bib -o results.xlsx --want full_text --save-pdf --publisher-pdf --file-names author_journal_year --retry-missing-pdf
                                                     # second pass: re-run only the papers that have no saved PDF yet
python -m paperfinder merge run_MIT_store run_BU_store      # keep the better record per paper
```
Input: .xlsx / .csv / .tsv / .jsonl / .bib / .ris / .txt (one DOI, PMID, PMCID or title per line). Column names are matched
case-insensitively (ARTICLE_TITLE, JOURNAL_NAME, ... are recognised). Runs are resumable: results are appended to
`<output>_store/results.jsonl` as they finish.
`--file-names author_journal_year` names saved files `FirstAuthorSurname_Journal_Year` (e.g.
`Bruneau_JournalExperimentalPsychologyGeneral_2018.pdf`) instead of by key. The names are recorded in
`<store>/file_names.json`: a re-run of the same paper reuses its name, and a different paper with the same name gets
`_2`, `_3`, ... so nothing is overwritten.

## Author affiliations
Which papers have an author from a given department? `affiliations.py` collects each author's affiliations from
OpenAlex (`raw_affiliation_strings`, 50 DOIs per request), merged with the publisher's landing-page meta tags
(`citation_author_institution`, which keep the secondary affiliations OpenAlex sometimes drops); Crossref is asked
only when neither has any. Checks are regexes tested against each affiliation string on its own; the result per paper
is 1 / 0 / blank (blank = no affiliation data, cannot tell) plus the matching authors. The `mit_bcs` preset gives
`MIT_BCS_dept` (Brain and Cognitive Sciences + MIT in the same affiliation, so Rochester's BCS does not count),
`MIT_McGovern`, `MIT_Picower` and `MIT_any`.
```
python affiliation_report.py papers.csv -o papers_MIT_BCS.csv --email you@example.edu          # prints the hits
                       # also writes papers_MIT_BCS_MIT_authors.csv: every paper with an MIT-affiliated author,
                       # columns DOI, Citation (APA style, from OpenAlex), BCS, Picower, McGovern (True/False)
python -m paperfinder affiliations papers.csv -o out.xlsx --affiliation-preset mit_bcs \
       --affiliation-check Harvard_Psych="Psychology.*Harvard"
python -m paperfinder find papers.csv -o out.jsonl --want full_text --affiliation-preset mit_bcs   # with the text search
```
In the library: `Config(affiliations=True)` fills `PaperResult.authors_affiliations` (`[{name, affiliations,
institutions, sources}]`) and `affiliation_sources`; `get_affiliations(doi)`, `get_affiliations_many(dois)` and
`check_affiliations(authors, checks)` work on their own. A DOI column may be called `doi`, `doi_url` or `paper_link`.

## Open-access report
After a run, `python oa_report.py <output>_store/results.jsonl --email you@example.edu` asks Unpaywall whether each
paper is open access and writes `oa_report.csv` (open access / not open access / unknown, OA type and host, PDF saved or
not and its `pdf_source`) next to the store, then prints the counts. A paper also counts as open access when it is in PubMed Central or an
open-access PDF was downloaded; a PDF from the publisher (`--publisher-pdf`) never counts. Papers without a DOI are `unknown` unless one of those applies.

## Layout
| file | role |
|---|---|
| `models.py`, `core.py` | `PaperRef` / `PaperResult`; `find_paper` / `find_papers`, `Config`, file saving |
| `pipeline.py` | the sources as small functions (PMC XML/HTML, PubMed grants, LinkOut, OpenAlex, Unpaywall, DSpace, DOI page, publisher pages, Europe PMC, Semantic Scholar, PubMed abstract, web search, investigator site, preprints), the attempt log, `want` handling, OA-PDF fetch |
| `_engine.py` | HTTP + settings, matching/verification, extractors and the lookup functions the sources call |
| `funding_cli.py` | the funding-keyword application: CLI, xlsx/csv writers, merge / reclassify / audit tools |
| `io.py`, `store.py`, `keywords.py` | readers/writers (csv, xlsx, jsonl, BibTeX, RIS), JSONL store, keyword checks |
| `affiliations.py`, `affiliation_report.py` | author affiliations (OpenAlex + landing page + Crossref), affiliation checks and presets, the report script |

## The funding project
`funding_keyword_search.py` launches `paperfinder/funding_cli.py`, which finds papers through the same source pipeline
(`tests/test_pipeline_equivalence.py` replays ~200 scripted scenarios through the original function and the new one and
requires identical results and call order). The email is no longer hard-coded: use `--email` or `PAPERFINDER_EMAIL`.

## Tests (all offline)
`python tests/test_paperfinder.py` (library), `python tests/test_pipeline_equivalence.py` (new pipeline == original),
`python tests/test_sources.py` (each source's parsing against canned responses), `python tests/test_affiliations.py`.

## Known limits
* Settings (email, timeout) are process-wide; run one `Config` per process.
* The lookup functions are still in one module (`_engine.py`) because the pipeline and the tests replace them by name;
  moving each into its own file is a mechanical follow-up.
* A source that raises is logged as `error` and the search moves on (the original script aborted that paper's search).
* A near-exact title (>=90% word overlap) with a matching year is accepted even if the first author differs.
