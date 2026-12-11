# paperfinder — design spec

Goal: a reusable library that, given paper information, finds where its text lives, fetches it, and reports
*what* was found and *how sure we are it is the right paper*. Keyword/funding searching is a separate layer on top.
Origin: the Simons funding-keyword project (`funding_keyword_search.py`), which becomes the first client.

## 1. Input: `PaperRef`
| field | notes |
|---|---|
| `key` | caller's own ID, carried through unchanged. If absent: hash of normalized title + year + first author |
| `title`, `authors`, `year`, `journal`, `publisher` | `authors` = list, or `"Surname, Given|Surname, Given"` string |
| `doi`, `pmid`, `pmcid`, `arxiv_id` | optional; any identifier skips the fuzzy title match |
| `pub_list_url` | optional investigator page to scrape as a late fallback |

Settings are **not** per-paper inputs: they live in `Config` (contact email, workers, per-paper timeout, source order,
cache dir, `save_raw`, `save_pdf`, `publisher_pdf`, `pdf_budget`, `file_names`, network label). The contact email comes from `Config.email` or the
`PAPERFINDER_EMAIL` environment variable; it is never hard-coded.

## 2. "What do you want" setting: `want`
| value | behaviour |
|---|---|
| `"acknowledgments"` | stop at the first source that yields a funding/acknowledgment section (current behaviour; fastest) |
| `"full_text"` | accept a source when it yields the paper's full text, even with no acknowledgments section; keep the text |
| `"identify"` | resolve identifiers (DOI/PMID/PMCID, OA links) only; no text fetched |

## 3. Output: `PaperResult` (one record per paper)
- **identity:** `key`, `resolved_id`, `doi`, `pmid`, `pmcid`, `matched_title`
- **extent** (how much we got): `full_text` · `article_page` (page text, may be a landing page that shows acknowledgments) ·
  `abstract_only` · `metadata_only` (grant IDs) · `not_found`
- **version:** `published` · `preprint` · `unknown`   **format:** `xml` · `html` · `pdf` · `metadata`
- **provenance:** `text_source`, `url`, `retrieved_at`, `network`, `hosts_tried`
- **match confidence:** `verification` = `by_identifier` · `title_year_author` · `title_only`;
  `match_notes`
- **`attempts`:** per-source log `{source, outcome, url, ms, detail, via}`
- **failure reason** (when `not_found`): `no_match` · `matched_no_text` · `timeout`
- **text:** `sections` (name -> text), `text_path` (full text file), `raw_path`, `pdf_path`, `pdf_status`,
  `pdf_source` (`open_access` · `publisher` · `text_source`: where the saved PDF came from; a publisher PDF obtained
  through institutional access is never counted as open access)
- **`can_prove_absence`:** True when the text is complete enough that "keyword not found" means absent
  (full text, or an acknowledgments section), False for metadata-only: the 1 / 0 / blank rule from the funding project.

## 4. Formats
- **Canonical:** JSONL, one `PaperResult` per line (append-only, resumable, nested fields), plus a store directory:
  `results.jsonl`, `texts/<key>.txt`, `raw/<key>.<ext>`, `pdfs/<key>.pdf`. With `file_names="author_journal_year"`
  the files are named `Surname_Journal_Year` instead; names are recorded per paper in `file_names.json`, so a re-run
  reuses a paper's name and a different paper with the same name gets `_2`, `_3`, ... (nothing is overwritten).
- **Merging runs** (e.g. MIT and BU networks): keep the better record per key (more text > higher-priority source >
  a saved PDF > newer). `--retry-missing-pdf` re-runs only papers without a saved PDF.
- **Citation keys** from BibTeX are the result keys: placeholder keys (empty, `nokey`) fall back to the title hash, and a
  real key reused by a different paper gets `-2`, `-3`, ...
- **Adapters:** read CSV / xlsx / JSONL / plain text (one DOI or title per line) with configurable column names;
  write JSONL / CSV / xlsx (flat). BibTeX / RIS readers included.

## 5. Keyword layer
`search_result(result, checks)` -> `{name: {"hit": 1 | 0 | None, "quote": ...}}`; `None` (blank) whenever
`can_prove_absence` is False. Tiered patterns (e.g. SCSB / Simons Foundation / other Simons) are just named checks.

## 6. Staging
- **Stage 1 (built first):** the package wraps the existing, field-tested engine (moved unchanged into
  `paperfinder/_engine.py`; `funding_keyword_search.py` becomes a thin launcher). New: models, `find_paper(s)`,
  extent/version classification, text + raw + PDF capture at the engine's three fetch points (PMC XML, HTML, PDF),
  JSONL store, adapters, keyword layer.
- **Stage 2 (built):** the sources are functions in `pipeline.py` (each returns a candidate or the reason it had none);
  `want` decides when the search stops (`full_text` keeps shorter hits as fallbacks and continues); an open-access PDF
  is requested separately when `save_pdf` is set and the text came from XML/HTML; every paper carries a per-source
  `attempts` log; BibTeX and RIS can be read; each source's parsing has fixture tests; the funding CLI moved to
  `funding_cli.py` and finds papers through the pipeline (equivalence-tested against the original).
- **Stage 3 (built, Dec 2026):** publisher PDF download (`publisher_pdf`, after the OA-PDF try; landing-page
  `citation_pdf_url` incl. Elsevier's redirect page, then DOI-prefix PDF addresses; own time budget), `pdf_source`,
  author_journal_year file names, unique BibTeX keys, Europe PMC PDF address for PMC papers, the downloaded PDF
  becoming the text when the search found less, `oa_report.py` (Unpaywall open-access status per paper + counts).
  Intended downstream use: gathering PDFs for computational reproducibility audits (mcfrank/claude-skills
  `reproducibility-audit`), which need the PDF itself and the paper's data/code/prereg links.
- **Author affiliations (built, Dec 2026):** `affiliations.py`: OpenAlex `raw_affiliation_strings` (batched, 50 DOIs
  per request) merged per author with the DOI landing page's `citation_author_institution` tags, Crossref as a fallback;
  `Config.affiliations` fills `PaperResult.authors_affiliations` / `affiliation_sources` (logged as an `Affiliations`
  attempt); affiliation checks (regex per affiliation string, 1 / 0 / None) with presets (`mit_bcs`: BCS department +
  MIT in one string, McGovern, Picower, any MIT); `python -m paperfinder affiliations` and `affiliation_report.py` for
  affiliation-only runs; a DOI column may be named `paper_link`, and notes after a DOI are dropped.
- **Still open:** scanning saved texts for data/code/preregistration links (OSF, GitHub, OpenNeuro, Dryad) to triage
  which papers can be audited; moving each lookup function out of `_engine.py` into its own module; per-run (not process-wide) settings.

## 7. Caveats
- PDFs are validated (`%PDF` header, not a login page) before saving. Paywalled PDFs only work from a network with access;
  storage is roughly 1-3 MB each, so saving is opt-in. Institutional-license PDFs are for personal research use.
- The engine's settings (email, timeout) are process-wide; run one `Config` per process.
- `failure_reason` comes from the attempt log (`timeout` if any source timed out, `matched_no_text` if a DOI/ID was resolved, else `no_match`); `verification` records how the title was matched (`title_year_author`, ...).
