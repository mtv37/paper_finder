#!/usr/bin/env python3
"""paperfinder engine: HTTP/settings, matching and verification, section extractors, and the per-source lookup
functions used by paperfinder.pipeline. The funding-keyword application on top of it is paperfinder/funding_cli.py."""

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

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# Contact email for the "polite pool" of Crossref / OpenAlex / Unpaywall. Never hard-code
# one here: pass --email, or set the PAPERFINDER_EMAIL environment variable.
CONTACT_EMAIL = os.environ.get("PAPERFINDER_EMAIL", "")

HEADERS = {
    "User-Agent": f"FundingKeywordSearch/1.0 (mailto:{CONTACT_EMAIL}; research tool)",
    "Accept": "application/json, text/html, application/xml",
}

# NCBI E-utilities allow ~3 requests/s without an API key and ~10/s with one.
# Set via --ncbi-api-key or the NCBI_API_KEY environment variable.
NCBI_API_KEY = os.environ.get("NCBI_API_KEY", "")

# ---------------------------------------------------------------------------
# HTTP helpers: per-thread Session with automatic retry/backoff
# ---------------------------------------------------------------------------
# Without retries, a rate-limit (429) or transient 5xx from any API is silently
# swallowed and the paper ends up recorded as "not found" — indistinguishable
# from a paper that genuinely has no accessible text.

_tls = threading.local()


def _session() -> requests.Session:
    s = getattr(_tls, "session", None)
    if s is None:
        from requests.adapters import HTTPAdapter
        from urllib3.util.retry import Retry
        # Retry-After is NOT honoured: some publishers answer 429 with a wait of
        # minutes, which stalled whole workers. Short exponential backoff instead.
        kwargs = dict(total=2, connect=2, read=1, backoff_factor=1.0,
                      status_forcelist=(429, 500, 502, 503, 504),
                      respect_retry_after_header=False, raise_on_status=False)
        try:
            retry = Retry(allowed_methods=frozenset(["GET", "POST"]), **kwargs)
        except TypeError:  # urllib3 < 1.26
            retry = Retry(method_whitelist=frozenset(["GET", "POST"]), **kwargs)
        adapter = HTTPAdapter(max_retries=retry, pool_connections=10, pool_maxsize=10)
        s = requests.Session()
        s.mount("https://", adapter)
        s.mount("http://", adapter)
        _tls.session = s
    return s


# Per-paper time budget: run() sets _tls.deadline for each paper; once it has
# passed, further requests fail immediately so one slow paper cannot stall a
# worker for many minutes (the paper then ends as "not found" and is picked up
# by the next --retry-not-found pass).
PAPER_TIMEOUT = 150.0


def _apply_deadline(kwargs: dict) -> dict:
    deadline = getattr(_tls, "deadline", None)
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise requests.exceptions.Timeout("per-paper time budget exhausted")
        t = kwargs.get("timeout")
        if isinstance(t, (int, float)):
            kwargs["timeout"] = max(1.0, min(t, remaining))
    return kwargs


def _http_get(url, **kwargs):
    return _session().get(url, **_apply_deadline(kwargs))


def _http_post(url, **kwargs):
    return _session().post(url, **_apply_deadline(kwargs))


_ncbi_lock = threading.Lock()
_ncbi_last = 0.0


def _ncbi_throttle() -> dict:
    """
    Block until an NCBI request is allowed (global across threads) and return
    extra query params (the API key, if any) to merge into the request.
    """
    global _ncbi_last
    interval = 0.11 if NCBI_API_KEY else 0.36
    with _ncbi_lock:
        wait = _ncbi_last + interval - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _ncbi_last = time.monotonic()
    return {"api_key": NCBI_API_KEY} if NCBI_API_KEY else {}


# EZproxy base URLs — set via --ezproxy flag at runtime.
# When set, failed/blocked publisher fetches are retried through the proxy.
# NOTE: these only help if the proxy accepts the request without an interactive
# SSO login; otherwise the proxy returns a login page and the retry is wasted.
# MIT:  https://libproxy.mit.edu/login?url=
# BU:   https://ezproxy.bu.edu/login?url=
_EZPROXY_BASES: list[str] = []

# Patterns that indicate we landed on a login/proxy wall rather than the paper
_PAYWALL_RE = re.compile(
    r"(log\s*in|sign\s*in|institutional\s*access|access\s*denied|"
    r"subscribe|purchase\s*access|full.text\s*access|ezproxy|shibboleth|"
    r"please\s*log\s*in|not\s*have\s*access|proxy\..*\.edu)",
    re.IGNORECASE,
)

# Section heading patterns that likely indicate funding / acknowledgment text
FUNDING_SECTION_PATTERNS = [
    r"acknowledg",
    r"funding",
    r"grant",
    r"support",
    r"financial\s+disclosure",
    r"conflict\s+of\s+interest",
    r"competing\s+interest",
    r"declaration",
    r"sponsor",
    r"financial\s+support",
]

FUNDING_HEADING_RE = re.compile(
    "|".join(FUNDING_SECTION_PATTERNS), re.IGNORECASE
)

# Stricter pattern for element id/class/aria-label attributes. The loose
# heading pattern above ("support", "grant", "declaration"...) matches page
# chrome such as "Help and support" footers, so it must not be used on attributes.
_ACK_ATTR_RE = re.compile(r"acknowledg|funding|financial[-_ ]?support", re.IGNORECASE)

# Longest plausible acknowledgment/funding section. Anything longer is almost
# certainly a wrapper element (or a PDF body running into the references).
_MAX_SECTION_CHARS = 5000

# Page "chrome" (nav bars, cookie banners, footers) mistakenly captured as a
# funding section. Text is treated as chrome when it contains these phrases
# and none of the usual acknowledgment wording.
_CHROME_RE = re.compile(
    r"cookie|skip to|sign in|log in|javascript|menu|navigation|subscribe|"
    r"privacy policy|terms of use|terms and conditions|help center|contact us",
    re.IGNORECASE,
)
_ACK_WORDS_RE = re.compile(
    r"acknowledg|funded|supported by|grant|funding|fellowship|thank", re.IGNORECASE
)


def _looks_like_chrome(text: str) -> bool:
    head = (text or "")[:500]
    return bool(_CHROME_RE.search(head)) and not _ACK_WORDS_RE.search(head)


# ---------------------------------------------------------------------------
# Text-source ranking (used when deciding whether a new result may replace an
# existing one, and when merging result files)
# ---------------------------------------------------------------------------

# Full-text sources, best → worst; mirrors the order of the pipeline.
SOURCE_PRIORITY = [
    "PMC (", "PMC HTML", "PubMed LinkOut", "OpenAlex", "Unpaywall", "MIT DSpace",
    "DOI page", "Publisher page", "Europe PMC", "Semantic Scholar", "Web",
    "Investigator site", "ACL Anthology", "arXiv", "bioRxiv", "medRxiv",
    "psyArXiv", "chemRxiv", "OSF Preprints", "Preprint",
]

# Sources that only yield structured grant IDs, never the acknowledgments prose.
# A "0" computed from these is not evidence of absence, so it is left blank.
_PARTIAL_PREFIXES = ("PubMed grant metadata", "PubMed abstract", "Europe PMC grants")


def _is_partial_source(text_source) -> bool:
    return str(text_source or "").startswith(_PARTIAL_PREFIXES)


_PREPRINT_PREFIXES = ("arXiv", "bioRxiv", "medRxiv", "psyArXiv", "chemRxiv",
                      "OSF Preprints", "Preprint", "ACL Anthology")


def _is_preprint_source(text_source) -> bool:
    return str(text_source or "").strip().startswith(_PREPRINT_PREFIXES)


def _source_rank(text_source) -> int:
    """Lower is better. Partial sources rank below every full-text source."""
    ts = str(text_source or "").strip()
    if not ts or ts in ("nan", "not found"):
        return 1000
    if _is_partial_source(ts):
        return 500
    for i, prefix in enumerate(SOURCE_PRIORITY):
        if ts.startswith(prefix):
            return i
    return 100


def _cell_is_one(v) -> bool:
    try:
        return float(v) == 1.0
    except (TypeError, ValueError):
        return False


def _result_quality(text_source, scsb, sf, excerpt, other=None) -> tuple[bool, int, int]:
    """(has_result, citation score, source rank). Tier-1 columns (SCSB, Simons
    Foundation) count 2 each; the weaker tier-2 'other Simons' column counts 1."""
    ts = str(text_source or "").strip()
    has = bool(ts) and ts not in ("nan", "not found") and not _looks_like_chrome(
        str(excerpt or ""))
    cites = 2 * int(_cell_is_one(scsb)) + 2 * int(_cell_is_one(sf)) + int(_cell_is_one(other))
    return has, cites, _source_rank(ts)


def _is_better(new_q: tuple, old_q: tuple) -> bool:
    """
    Should a new result replace an existing one? Rules: more affirmative
    citation columns wins; then the higher-priority text source; otherwise the
    newer result wins.
    """
    new_has, new_c, new_r = new_q
    old_has, old_c, old_r = old_q
    if not new_has:
        return False
    if not old_has:
        return True
    if new_c != old_c:
        return new_c > old_c
    if new_r != old_r:
        return new_r < old_r
    return True

# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

@dataclass
class PaperResult:
    identifier: str                      # original input
    resolved_id: str = ""                # DOI / PMID / PMCID after lookup
    doi: str = ""                        # DOI if resolved
    title: str = ""
    source: str = ""                     # where full text came from
    funding_sections_found: list = field(default_factory=list)
    funding_text: str = ""               # concatenated funding section text
    keyword_hits: dict = field(default_factory=dict)  # keyword -> [matched snippets]
    dedicated_checks: dict = field(default_factory=dict)  # col_name -> {"hit": 1/0, "quote": str}
    text_source: str = ""   # where funding text was found, or "not found"


# ---------------------------------------------------------------------------
# ID detection helpers
# ---------------------------------------------------------------------------

DOI_RE     = re.compile(r"10\.\d{4,9}/\S+", re.IGNORECASE)
PMID_RE    = re.compile(r"^\s*\d{5,9}\s*$")
PMCID_RE   = re.compile(r"PMC\d+", re.IGNORECASE)


def detect_id_type(identifier: str) -> str:
    identifier = identifier.strip()
    if DOI_RE.search(identifier):
        return "doi"
    if PMCID_RE.match(identifier):
        return "pmcid"
    if PMID_RE.match(identifier):
        return "pmid"
    return "title"


# ---------------------------------------------------------------------------
# Candidate verification (year + first author)
# ---------------------------------------------------------------------------
# A title-overlap score alone accepts different papers with similar titles.
# These helpers add two independent checks. Each check only REJECTS when both
# sides are known and disagree; unknown data never rejects.

def _fix_mojibake(s: str) -> str:
    """Repair UTF-8 text that was mis-decoded as Mac Roman ("Gr√§ff" -> "Gräff",
    "Dall‚ÄôAgnese" -> "Dall’Agnese"); this is what the sheet's AUTHORS/titles contain."""
    if not s or not re.search(r"[^\x00-\x7f]", s):
        return s
    try:
        return s.encode("mac_roman").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return s


def _ascii_fold(s: str) -> str:
    import unicodedata
    s = _fix_mojibake(s)
    return unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()


def _surname_key(name: str) -> str:
    """Lowercase ASCII surname, no punctuation/spaces ('van der Berg' -> 'vanderberg')."""
    import html
    name = html.unescape(name or "")
    return re.sub(r"[^a-z]", "", _ascii_fold(name))


def _first_author_surname(authors: str) -> str:
    """First surname from the sheet's 'Surname, Given|Surname, Given' AUTHORS string."""
    if not authors:
        return ""
    return _surname_key(authors.split("|")[0].split(",")[0])


def _author_surnames(authors: str) -> set:
    return {k for k in (_surname_key(a.split(",")[0]) for a in authors.split("|")) if k}


# DOI prefixes that identify records ABOUT a paper rather than the paper itself.
# 10.3410 = Faculty Opinions / F1000Prime recommendations (same title as the
# paper, but a different DOI and no full text); the rest are data repositories.
NON_ARTICLE_DOI_PREFIXES = ("10.3410/", "10.6019/", "10.5061/", "10.7910/", "10.17632/")
_NON_ARTICLE_TYPES = {"peer-review", "dataset", "component", "grant"}


def _is_non_article_doi(doi: str) -> bool:
    return str(doi or "").lower().startswith(NON_ARTICLE_DOI_PREFIXES)


def _verify_reason(overlap: float, cand_year, cand_surnames: list,
                   year=None, authors: str = "") -> str:
    """
    "" if a candidate passes the year / first-author checks, else "year" or "author".
      year      : expected publication year from the sheet (int-like or None)
      cand_year : candidate's year(s); an int or list of ints (print vs online)
    Year tolerance is +/-2 (online-first vs. print issue dates).
    The sheet's first author must appear among the candidate's authors
    (any position: author order differs between databases). A near-exact title
    (overlap >= 0.9) with a matching year is accepted even if author names
    can't be compared (consortia, transliteration differences).
    """
    try:
        y = int(float(year)) if year not in (None, "", "nan") else None
    except (TypeError, ValueError):
        y = None
    years = [cand_year] if isinstance(cand_year, int) else list(cand_year or [])
    years = [int(v) for v in years if v]
    year_known = y is not None and bool(years)
    year_ok = (not year_known) or any(abs(v - y) <= 2 for v in years)
    if not year_ok:
        return "year"

    want = _first_author_surname(authors)
    have = {k for k in (_surname_key(c) for c in (cand_surnames or [])) if k}
    if want and have and want not in have:
        # allow compound-surname differences (e.g. "Norman-Haignere" vs "Haignere")
        if not any(want in h or h in want for h in have if len(h) >= 4):
            if not (overlap >= 0.9 and year_known and year_ok):
                return "author"
    return ""


def _verify_candidate(overlap: float, cand_year, cand_surnames: list,
                      year=None, authors: str = "") -> bool:
    return _verify_reason(overlap, cand_year, cand_surnames, year, authors) == ""


# ---------------------------------------------------------------------------
# Crossref DOI lookup (title → DOI)
# ---------------------------------------------------------------------------

CROSSREF_API = "https://api.crossref.org/works"

def title_to_doi(title: str, authors: str = "", year=None) -> Optional[tuple[str, str]]:
    """
    Query Crossref to find the best DOI match for a paper title.
    Returns (doi, matched_title) or None.

    Uses the Crossref /works?query.bibliographic endpoint which accepts a
    free-text query combining title + authors.  The top result is accepted
    when its title similarity score (simple token overlap) is ≥ 0.5.
    """
    query = title
    if authors:
        # Include first author surname to sharpen the match
        first_author = _fix_mojibake(authors.split("|")[0].split(",")[0].strip())
        query = f"{title} {first_author}"

    try:
        r = _http_get(
            CROSSREF_API,
            params={
                "query.bibliographic": query,
                "rows": 5,
                "select": "DOI,title,author,score,issued,published-print,published-online,type",
            },
            headers={**HEADERS, "User-Agent": f"FundingKeywordSearch/1.0 (mailto:{CONTACT_EMAIL})"},
            timeout=15,
        )
        r.raise_for_status()
        items = r.json().get("message", {}).get("items", [])
    except Exception:
        return None

    if not items:
        return None

    # Score each result by title token overlap
    input_tokens = set(re.sub(r"[^\w\s]", "", title).lower().split())

    best_doi, best_title, best_score = None, None, 0.0
    for item in items:
        candidate_titles = item.get("title", [])
        if not candidate_titles:
            continue
        if _is_non_article_doi(item.get("DOI", "")) or item.get("type") in _NON_ARTICLE_TYPES:
            continue
        candidate = candidate_titles[0]
        cand_tokens = set(re.sub(r"[^\w\s]", "", candidate).lower().split())
        if not input_tokens:
            continue
        overlap = len(input_tokens & cand_tokens) / len(input_tokens)
        yrs = []
        for k in ("issued", "published-print", "published-online"):
            try:
                yrs.append(item[k]["date-parts"][0][0])
            except (KeyError, IndexError, TypeError):
                pass
        surnames = [a.get("family", "") for a in item.get("author", [])]
        if overlap >= 0.5 and not _verify_candidate(overlap, yrs, surnames, year, authors):
            continue
        if overlap > best_score:
            best_score = overlap
            best_doi = item.get("DOI", "")
            best_title = candidate

    if best_score >= 0.5 and best_doi:
        return best_doi, best_title
    return None


# ---------------------------------------------------------------------------
# PubMed / PMC lookup
# ---------------------------------------------------------------------------

ENTREZ_BASE = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"

def _entrez_get(endpoint: str, params: dict, verbose: bool = False) -> Optional[dict]:
    params["retmode"] = "json"
    params.update(_ncbi_throttle())
    try:
        r = _http_get(f"{ENTREZ_BASE}/{endpoint}", params=params,
                         headers=HEADERS, timeout=20)
        r.raise_for_status()
        return r.json()
    except Exception as e:
        if verbose:
            print(f"       [NCBI] {endpoint} failed: {e}", file=sys.stderr)
        return None


def search_pubmed(query: str) -> Optional[str]:
    """Return first PMID for a PubMed search query."""
    data = _entrez_get("esearch.fcgi", {"db": "pubmed", "term": query, "retmax": "1"})
    if data:
        ids = data.get("esearchresult", {}).get("idlist", [])
        return ids[0] if ids else None
    return None


def search_pubmed_fuzzy(title: str) -> Optional[str]:
    """
    Free-text PubMed search for a title, returning the PMID whose title has
    the best token overlap with the input (threshold ≥ 0.7).
    Used as a fallback when the exact [Title] field search returns nothing.
    """
    data = _entrez_get("esearch.fcgi", {
        "db": "pubmed",
        "term": title,
        "retmax": "5",
        "usehistory": "n",
    })
    if not data:
        return None
    pmids = data.get("esearchresult", {}).get("idlist", [])
    if not pmids:
        return None

    # Fetch titles for the candidates via esummary
    summary = _entrez_get("esummary.fcgi", {"db": "pubmed", "id": ",".join(pmids)})
    if not summary:
        return pmids[0]  # can't verify, return top hit

    input_tokens = set(re.sub(r"[^\w\s]", "", title).lower().split())
    best_pmid, best_score = None, 0.0
    for pmid, record in summary.get("result", {}).items():
        if pmid == "uids":
            continue
        candidate_title = record.get("title", "")
        cand_tokens = set(re.sub(r"[^\w\s]", "", candidate_title).lower().split())
        if not input_tokens:
            continue
        overlap = len(input_tokens & cand_tokens) / len(input_tokens)
        if overlap > best_score:
            best_score = overlap
            best_pmid = pmid

    return best_pmid if best_score >= 0.7 else None


def search_pubmed_verified(title: str, year=None, authors: str = "") -> Optional[str]:
    """
    Title search with verification: try the exact [Title] field, then free text;
    candidates are checked through esummary (title overlap >= 0.7, year within
    +/-2, first author present). Returns a PMID or None.
    """
    input_tokens = set(re.sub(r"[^\w\s]", "", title).lower().split())
    if not input_tokens:
        return None
    for term in (f"{title}[Title]", title):
        data = _entrez_get("esearch.fcgi", {"db": "pubmed", "term": term,
                                            "retmax": "5", "usehistory": "n"})
        pmids = (data or {}).get("esearchresult", {}).get("idlist", [])
        if not pmids:
            continue
        summary = _entrez_get("esummary.fcgi", {"db": "pubmed", "id": ",".join(pmids)})
        if not summary:
            continue
        best, best_score = None, 0.0
        for pmid in pmids:
            rec = (summary.get("result") or {}).get(pmid)
            if not rec:
                continue
            cand_tokens = set(re.sub(r"[^\w\s]", "", rec.get("title", "")).lower().split())
            overlap = len(input_tokens & cand_tokens) / len(input_tokens)
            if overlap < 0.7:
                continue
            yrs = [int(m) for m in re.findall(r"\b(19\d\d|20\d\d)\b",
                                              f"{rec.get('pubdate','')} {rec.get('epubdate','')}")]
            surnames = [a.get("name", "").split(" ")[0] for a in rec.get("authors", [])]
            if not _verify_candidate(overlap, yrs, surnames, year, authors):
                continue
            if overlap > best_score:
                best, best_score = pmid, overlap
        if best:
            return best
    return None


def pmid_to_pmcid(pmid: str) -> Optional[str]:
    """Convert PMID to PMCID via elink."""
    data = _entrez_get("elink.fcgi", {
        "dbfrom": "pubmed", "db": "pmc",
        "id": pmid, "linkname": "pubmed_pmc"
    })
    if not data:
        return None
    try:
        ids = data["linksets"][0]["linksetdbs"][0]["links"]
        return f"PMC{ids[0]}" if ids else None
    except (KeyError, IndexError):
        return None


def doi_to_pmcid(doi: str) -> Optional[str]:
    """Try to get PMCID from DOI via PMC ID converter."""
    try:
        r = _http_get(
            "https://www.ncbi.nlm.nih.gov/pmc/utils/idconv/v1/",
            params={"ids": doi, "format": "json", **_ncbi_throttle()},
            headers=HEADERS, timeout=15
        )
        r.raise_for_status()
        data = r.json()
        for rec in data.get("records", []):
            if "pmcid" in rec:
                return rec["pmcid"]
    except Exception:
        pass
    return None


def fetch_pmc_full_text(pmcid: str) -> Optional[str]:
    """Fetch PMC XML full text; return raw XML string."""
    pmcid_num = re.sub(r"[^\d]", "", pmcid)
    try:
        r = _http_get(
            f"{ENTREZ_BASE}/efetch.fcgi",
            params={"db": "pmc", "id": pmcid_num, "rettype": "xml", "retmode": "xml",
                    **_ncbi_throttle()},
            headers=HEADERS, timeout=30
        )
        r.raise_for_status()
        return r.text
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Full-text section extraction
# ---------------------------------------------------------------------------

def extract_funding_sections_from_pmc_xml(xml_text: str) -> dict[str, str]:
    """
    Parse PMC XML and extract text from sections whose titles match
    funding / acknowledgment patterns.
    Returns {section_title: section_text}.
    """
    soup = BeautifulSoup(xml_text, "lxml-xml")
    sections: dict[str, str] = {}

    # 1. Dedicated <ack> element
    for ack in soup.find_all("ack"):
        title_el = ack.find("title")
        heading = title_el.get_text(strip=True) if title_el else "Acknowledgments"
        text = ack.get_text(separator=" ", strip=True)
        sections[heading] = text

    # 2. <sec> elements with matching title
    for sec in soup.find_all("sec"):
        title_el = sec.find("title")
        if not title_el:
            continue
        heading = title_el.get_text(strip=True)
        if FUNDING_HEADING_RE.search(heading):
            text = sec.get_text(separator=" ", strip=True)
            sections[heading] = text

    # 3. <funding-group> (JATS standard)
    for fg in soup.find_all("funding-group"):
        text = fg.get_text(separator=" ", strip=True)
        if text:
            sections.setdefault("Funding Group (JATS)", text)

    # 4. <fn-group> footnotes that mention funding
    for fn in soup.find_all("fn"):
        label = fn.find("label")
        text = fn.get_text(separator=" ", strip=True)
        if FUNDING_HEADING_RE.search(text[:100]):
            lbl = label.get_text(strip=True) if label else "Footnote"
            sections[f"Footnote: {lbl}"] = text

    return sections


def extract_funding_sections_from_html(html: str) -> dict[str, str]:
    """
    Heuristically extract funding sections from HTML full text.
    Handles generic heading-based structure plus publisher-specific layouts
    (ACM DL, Wiley, Elsevier, Springer, APS, Taylor & Francis).
    """
    soup = BeautifulSoup(html, "html.parser")
    sections: dict[str, str] = {}

    # --- Publisher-specific extractors ---------------------------------------

    # ACM Digital Library: sections in <div class="article-section__content">
    # preceded by <h2 class="article-section__title"> or <div role="heading">
    for heading_div in soup.find_all(
        lambda t: t.name in ("h2", "h3", "h4", "div")
        and FUNDING_HEADING_RE.search(t.get_text(strip=True))
        and any(c in t.get("class", []) for c in (
            "article-section__title", "NLM_sec_title",
            "section-heading", "titled-section__title",
        ))
    ):
        heading_text = heading_div.get_text(strip=True)
        # Content is usually a sibling div with class article-section__content
        # or the next sibling element
        content_el = heading_div.find_next_sibling(
            lambda t: "content" in " ".join(t.get("class", []))
        ) or heading_div.find_next_sibling()
        if content_el:
            sections[heading_text] = content_el.get_text(separator=" ", strip=True)

    # ACM DL also wraps acknowledgments in <section id="ACK"> or <div id="ACK">
    for ack_el in soup.find_all(
        lambda t: t.get("id", "").upper() in ("ACK", "ACKNOWLEDGMENTS",
                                               "ACKNOWLEDGEMENTS", "FUNDING",
                                               "FUNDING-INFORMATION")
    ):
        # When the id sits on the heading itself (<h2 id="Ack">), the body is in
        # the enclosing block, so use that.
        if ack_el.name in ("h1", "h2", "h3", "h4", "h5", "h6") and ack_el.parent is not None:
            ack_el = ack_el.parent
        text = ack_el.get_text(separator=" ", strip=True)
        if text and len(text) <= _MAX_SECTION_CHARS:
            sections.setdefault("Acknowledgments", text)

    # Elsevier/ScienceDirect: <section class="section" id="ack0001">
    for sec in soup.find_all("section", class_="section"):
        sec_id = sec.get("id", "")
        title_el = sec.find(["h2", "h3", "h4", "span"], class_=re.compile(r"title|heading", re.I))
        heading_text = title_el.get_text(strip=True) if title_el else sec_id
        if FUNDING_HEADING_RE.search(heading_text) or re.match(r"ack|fund", sec_id, re.I):
            text = sec.get_text(separator=" ", strip=True)
            if text:
                sections.setdefault(heading_text or sec_id, text)

    # Wiley Online Library: <section class="article-section__content" aria-labelledby="...">
    for sec in soup.find_all("section"):
        aria_label = sec.get("aria-label", "") or sec.get("aria-labelledby", "")
        if _ACK_ATTR_RE.search(aria_label) and not sec.find_parent(["footer", "nav", "header"]):
            text = sec.get_text(separator=" ", strip=True)
            if text and len(text) <= _MAX_SECTION_CHARS:
                sections.setdefault(aria_label, text)

    # Frontiers (frontiersin.org / kids.frontiersin.org):
    # acknowledgments in <div class="ArticleLayout_acknowledgments__..."> or
    # <div id="acknowledgments"> or <section id="acknowledgments">
    for el in soup.find_all(
        lambda t: t.name in ("div", "section")
        and _ACK_ATTR_RE.search(
            (t.get("id") or "") + " " + " ".join(t.get("class", []))
        )
    ):
        if el.find_parent(["footer", "nav", "header", "aside"]):
            continue
        text = el.get_text(separator=" ", strip=True)
        if text and len(text) <= _MAX_SECTION_CHARS:
            heading = el.get("id") or " ".join(el.get("class", [])) or "Acknowledgments"
            sections.setdefault(heading, text)

    # Frontiers also puts funding info in <div class="article-section"> blocks
    # with a preceding <h2> inside — handled by generic extractor below,
    # but catch the "conflict of interest" / "author contributions" wrapper too
    for div in soup.find_all("div", class_=re.compile(r"article-section|ArticleSection", re.I)):
        heading_el = div.find(["h2", "h3", "h4"])
        if heading_el and FUNDING_HEADING_RE.search(heading_el.get_text(strip=True)):
            text = div.get_text(separator=" ", strip=True)
            if text:
                sections.setdefault(heading_el.get_text(strip=True), text)

    sections = _drop_chrome_sections(sections)

    # If publisher-specific extraction already found something, return early
    if sections:
        return sections

    # --- Generic heading-based extraction ------------------------------------
    # Only real heading elements are tested. (Testing <section> elements by
    # their full text matched any footer containing the word "support" and
    # recorded the whole footer as an acknowledgment.)
    heading_tags = ["h1", "h2", "h3", "h4", "h5", "h6"]

    for tag in soup.find_all(heading_tags):
        heading_text = tag.get_text(separator=" ", strip=True)
        if len(heading_text) > 120 or not FUNDING_HEADING_RE.search(heading_text):
            continue
        if tag.find_parent(["footer", "nav"]):
            continue

        # Collect sibling text until next heading
        content_parts = []
        for sibling in tag.next_siblings:
            if getattr(sibling, "name", None) in heading_tags:
                break
            if hasattr(sibling, "get_text"):
                content_parts.append(sibling.get_text(separator=" ", strip=True))
            elif isinstance(sibling, str):
                content_parts.append(sibling.strip())

        # Heading wrapped in its own element (<div><h2>..</h2></div><div>body</div>):
        # the body is then a sibling of the wrapper rather than of the heading.
        if not any(content_parts) and tag.parent is not None:
            nxt = tag.parent.find_next_sibling()
            if nxt is not None and not nxt.find(heading_tags):
                content_parts.append(nxt.get_text(separator=" ", strip=True))

        body = " ".join(p for p in content_parts if p)[:_MAX_SECTION_CHARS]
        if body:
            sections[heading_text] = f"{heading_text} {body}"

    return _drop_chrome_sections(sections)


def _drop_chrome_sections(sections: dict[str, str]) -> dict[str, str]:
    """Discard 'sections' that are really navigation/cookie/footer text."""
    return {k: v[:_MAX_SECTION_CHARS] for k, v in sections.items()
            if not _looks_like_chrome(v) and not _looks_like_chrome(k)}


# ---------------------------------------------------------------------------
# Keyword matching
# ---------------------------------------------------------------------------

def find_keywords_in_text(text: str, keywords: list[str]) -> dict[str, list[str]]:
    """
    For each keyword, return a list of short context snippets where it appears.
    Case-insensitive matching. Returns only keywords with at least one hit.
    """
    hits: dict[str, list[str]] = {}
    for kw in keywords:
        pattern = re.compile(re.escape(kw), re.IGNORECASE)
        snippets = []
        for m in pattern.finditer(text):
            start = max(0, m.start() - 60)
            end   = min(len(text), m.end() + 60)
            snippet = "..." + text[start:end].replace("\n", " ").strip() + "..."
            snippets.append(snippet)
        if snippets:
            hits[kw] = snippets
    return hits


# Dedicated multi-term checks ------------------------------------------------

# Each entry: (column_name, [list of alternative patterns — ANY match = True])
DEDICATED_CHECKS: list[tuple[str, list[str]]] = [
    (
        "cites_SCSB",
        [
            r"Simons\s+Center\s+for\s+(?:the\s+)?Social\s+Brain",
            r"\bSCSB\b",
            # "MIT Simons Center" / "MIT's Simons Center". Deliberately NOT a bare
            # "Simons Center": the NSF-Simons Center at Harvard, the Simons Center
            # for Quantitative Biology (CSHL) etc. are different institutions.
            r"\bMIT(?:['\u2019]s)?[\s\-\u2013]+Simons\s+Center\b",
        ],
    ),
    # Tier 1: the foundation named explicitly (this includes "Simons Foundation
    # Autism Research Initiative").
    (
        "cites_Simons_Foundation",
        [r"Simons\s+Foundation"],
    ),
    # Tier 2: weaker evidence — any other "Simons"/"SFARI" mention that is not
    # part of a tier-1 phrase (Simons Investigator, Simons Institute, Simons
    # Collaboration, a person named Simons...). cites_Simons_other_type says
    # which kind it was so these can be filtered.
    (
        "cites_Simons_other",
        [r"\bSimons\b", r"\bSFARI\b"],
    ),
]

# Phrases that, when they follow/precede a bare "Simons", identify the program.
_SIMONS_TYPE_RULES = [
    (r"Simons\s+(?:Foundation\s+)?Investigator", "Simons Investigator"),
    (r"Simons\s+Collaboration", "Simons Collaboration"),
    (r"Simons\s+Institute", "Simons Institute"),
    (r"Simons\s+(?:Simplex|VIP|Searchlight)|Simons\s+Variation|SPARK", "Simons autism cohort"),
    (r"\bSFARI\b", "SFARI"),
    (r"Simons\s+(?:Postdoctoral|Junior|Fellow|Graduate|Society)|Simons\s+\w*\s*Fellow", "Simons fellowship"),
    (r"Simons\s+(?:Global|Center|Foundation)", "Simons program (other)"),
]


def _simons_other_match(text: str):
    """First tier-2 match not inside a tier-1 phrase; returns (match, type) or None."""
    tier1 = [m.span() for col, pats in DEDICATED_CHECKS if col != "cites_Simons_other"
             for p in pats for m in re.finditer(p, text, re.IGNORECASE)]
    for p in DEDICATED_CHECKS[2][1]:
        for m in re.finditer(p, text, re.IGNORECASE):
            if any(a <= m.start() < b for a, b in tier1):
                continue
            # "(SFARI)" right after "Simons Foundation Autism Research Initiative"
            if m.group(0).upper() == "SFARI" and any(0 <= m.start() - b <= 80 for a, b in tier1):
                continue
            ctx = text[max(0, m.start() - 15): m.end() + 40]
            typ = next((label for pat, label in _SIMONS_TYPE_RULES
                        if re.search(pat, ctx, re.IGNORECASE)), "Simons (bare mention)")
            return m, typ
    return None


def _extract_sentence(text: str, match: re.Match) -> str:
    """Return the sentence containing the match, cleaned up."""
    # Walk back to previous sentence boundary
    start = match.start()
    for ch in reversed(text[:start]):
        if ch in ".!?\n":
            break
        start -= 1
    # Walk forward to next sentence boundary
    end = match.end()
    for ch in text[end:]:
        end += 1
        if ch in ".!?\n":
            break
    sentence = text[start:end].strip().replace("\n", " ")
    # Collapse runs of whitespace
    sentence = re.sub(r"\s{2,}", " ", sentence)
    return sentence


def run_dedicated_checks(text: str) -> dict[str, dict]:
    """
    Return {col_name: {"hit": 1/0, "quote": str}} for each dedicated check.
    "quote" is the sentence containing the first match, or "" if no match.
    cites_Simons_other also carries "type" (see _SIMONS_TYPE_RULES).
    """
    results = {}
    for col, patterns in DEDICATED_CHECKS:
        if col == "cites_Simons_other":
            om = _simons_other_match(text)
            results[col] = {
                "hit": 1 if om else 0,
                "quote": _extract_sentence(text, om[0]) if om else "",
                "type": om[1] if om else "",
            }
            continue
        hit_match = None
        for p in patterns:
            m = re.search(p, text, re.IGNORECASE)
            if m:
                hit_match = m
                break
        results[col] = {
            "hit": 1 if hit_match else 0,
            "quote": _extract_sentence(text, hit_match) if hit_match else "",
        }
    return results


# ---------------------------------------------------------------------------
# Main resolution + search pipeline
# ---------------------------------------------------------------------------

def _normalize_title(title: str) -> str:
    """
    Normalize a paper title for use in API queries.
    - NFC Unicode normalization (fixes many copy-paste encoding glitches)
    - Replace runs of non-ASCII, non-printable chars with a space
      (handles garbled Greek/math symbols like ≈í¬∫ for μ)
    - Collapse whitespace
    """
    import unicodedata
    # NFC normalization fixes many composed/decomposed character mismatches
    title = unicodedata.normalize("NFC", title)
    # Replace sequences of non-ASCII junk (likely encoding corruption) with space
    title = re.sub(r"[^\x00-\x7F]+", " ", title)
    # Collapse whitespace
    title = re.sub(r"\s+", " ", title).strip()
    return title


def _crossref_pii(doi: str) -> Optional[str]:
    """
    Elsevier/Cell Press article page URLs are keyed by PII, which is NOT the DOI
    suffix. Crossref lists it under "alternative-id" (e.g. "S0896-6273(19)30001-7").
    """
    try:
        r = _http_get(f"https://api.crossref.org/works/{quote_plus(doi)}",
                      params={"select": "alternative-id"},
                      headers={**HEADERS, "User-Agent":
                               f"FundingKeywordSearch/1.0 (mailto:{CONTACT_EMAIL})"},
                      timeout=15)
        if r.status_code != 200:
            return None
        for alt in r.json().get("message", {}).get("alternative-id", []) or []:
            pii = re.sub(r"[^0-9A-Za-z]", "", str(alt))
            if re.fullmatch(r"S\d{15}[\dXx]", pii):
                return pii
    except Exception:
        pass
    return None


def _publisher_specific_urls(doi: str, publisher: str) -> list[str]:
    """
    Return publisher-specific URLs to try for a given DOI, based on the
    publisher name from the spreadsheet. These are full-text variants that the
    generic doi.org redirect (Step 6c) would not land on.

    Publisher names are matched on whole words: a substring test such as
    "oup" in p also matches "Optica Publishing Group" and "Nature Group".
    URLs that cannot be built reliably from the DOI alone (IEEE Xplore document
    numbers, OUP/Cell article IDs) are intentionally not guessed — a wrong guess
    can land on a *different paper* and attribute its acknowledgments to this one.
    """
    urls: list[str] = []
    p = (publisher or "").lower()
    if not doi:
        return urls

    def has(*words: str) -> bool:
        return any(re.search(rf"\b{re.escape(w)}\b", p) for w in words)

    suffix = doi.split("/", 1)[-1]

    if has("nature", "springer"):
        if doi.startswith("10.1038/"):
            urls.append(f"https://www.nature.com/articles/{suffix}")
        urls.append(f"https://link.springer.com/article/{doi}")

    if has("elsevier", "sciencedirect", "cell"):
        pii = _crossref_pii(doi)
        if pii:
            urls.append(f"https://www.sciencedirect.com/science/article/pii/{pii}")

    if has("pnas") or "proceedings of the national academy" in p:
        urls.append(f"https://www.pnas.org/doi/full/{doi}")

    if has("wiley"):
        urls.append(f"https://onlinelibrary.wiley.com/doi/full/{doi}")

    if has("acs") or "american chemical" in p:
        urls.append(f"https://pubs.acs.org/doi/full/{doi}")

    if "rockefeller" in p:
        urls.append(f"https://rupress.org/doi/{doi}")

    if "society for neuroscience" in p:
        urls.append(f"https://www.jneurosci.org/lookup/doi/{doi}")

    return urls


def resolve_and_fetch(identifier: str, authors: str = "",
                      pub_list_url: str = "",
                      publisher: str = "",
                      year=None) -> PaperResult:
    result = PaperResult(identifier=identifier)
    id_type = detect_id_type(identifier)
    # Normalize title for API searches (fixes encoding corruption from xlsx/PDF)
    if id_type == "title":
        identifier = _normalize_title(identifier)
    pmcid: Optional[str] = None
    doi: Optional[str] = None

    # -- Step 1: resolve title → DOI ------------------------------------------
    openalex_work: Optional[dict] = None

    if id_type == "doi":
        doi_match = DOI_RE.search(identifier)
        doi = doi_match.group(0) if doi_match else identifier
        result.resolved_id = doi
        result.doi = doi

    elif id_type == "title":
        # 1a. Crossref
        cr = title_to_doi(identifier, authors, year)
        if cr:
            doi, matched_title = cr
            result.doi = doi
            result.resolved_id = doi
            result.title = matched_title

        # 1b. OpenAlex (also gives us an OA URL for later)
        if not doi:
            openalex_work = openalex_lookup(identifier, authors, year)
            if openalex_work:
                raw_doi = openalex_work.get("doi", "") or ""
                doi = DOI_RE.search(raw_doi).group(0) if DOI_RE.search(raw_doi) else None
                if doi:
                    result.doi = doi
                    result.resolved_id = doi
                if not result.title:
                    result.title = openalex_work.get("title", "")

    # -- Step 2: get a PMCID --------------------------------------------------
    if id_type == "pmcid":
        pmcid = identifier.strip().upper()
        result.resolved_id = pmcid

    elif id_type == "pmid":
        result.resolved_id = identifier.strip()
        pmcid = pmid_to_pmcid(identifier.strip())

    elif doi:
        pmcid = doi_to_pmcid(doi)
        if not pmcid:
            pmid = search_pubmed(f"{doi}[doi]")
            if pmid:
                if not result.resolved_id:
                    result.resolved_id = f"PMID:{pmid}"
                pmcid = pmid_to_pmcid(pmid)

    if not pmcid and id_type == "title":
        # PubMed title search — exact match first, then fuzzy fallback
        pmid = search_pubmed_verified(identifier, year, authors)
        if pmid:
            if not result.resolved_id:
                result.resolved_id = f"PMID:{pmid}"
            pmcid = pmid_to_pmcid(pmid)

    # -- Step 3: PMC full text (best quality — structured XML) ----------------
    if pmcid:
        xml_text = fetch_pmc_full_text(pmcid)  # rate-limited via _ncbi_throttle()
        if xml_text and len(xml_text) > 500:
            sections = extract_funding_sections_from_pmc_xml(xml_text)
            if sections:
                result.text_source = f"PMC ({pmcid})"
                result.funding_sections_found = list(sections.keys())
                result.funding_text = "\n\n".join(
                    f"[{k}]\n{v}" for k, v in sections.items()
                )
                return result
            # XML fetched but no funding sections found in it — eFetch sometimes
            # returns metadata-only XML even when full text is on the PMC website.
            # Fall through to the PMC HTML page as a backup.
            pmcid_num = re.sub(r"[^\d]", "", pmcid)
            pmc_html_url = f"https://pmc.ncbi.nlm.nih.gov/articles/PMC{pmcid_num}/"
            html = try_fetch_html(pmc_html_url)
            if html:
                sections = extract_funding_sections_from_html(html)
                if sections:
                    result.text_source = f"PMC HTML ({pmcid})"
                    result.funding_sections_found = list(sections.keys())
                    result.funding_text = "\n\n".join(
                        f"[{k}]\n{v}" for k, v in sections.items()
                    )
                    return result

    # -- Step 4: PubMed grant metadata ----------------------------------------
    # Even without full text, PubMed stores structured grant/agency metadata.
    # This is a PARTIAL source — it only has grant IDs, not prose acknowledgments.
    # Save as fallback and continue searching for full text.
    _fallback_source: Optional[str] = None
    _fallback_sections: Optional[list] = None
    _fallback_text: Optional[str] = None

    if not result.text_source:
        pmid_for_grants = None
        if id_type == "pmid":
            pmid_for_grants = identifier.strip()
        elif result.resolved_id.startswith("PMID:"):
            pmid_for_grants = result.resolved_id[5:]
        elif doi:
            pmid_for_grants = search_pubmed(f"{doi}[doi]")
        if pmid_for_grants:
            grant_text = fetch_pubmed_grant_metadata(pmid_for_grants)
            if grant_text:
                # Save as fallback — keep searching for full text
                _fallback_source = f"PubMed grant metadata (PMID:{pmid_for_grants})"
                _fallback_sections = ["PubMed Grants"]
                _fallback_text = grant_text

    # -- Step 4b: PubMed LinkOut URLs -----------------------------------------
    # NCBI elink exposes publisher-provided full-text links (e.g. Annual Reviews,
    # APS, Wiley) that may be freely accessible even when PMC has no entry.
    if not result.text_source:
        pmid_for_linkout = None
        if id_type == "pmid":
            pmid_for_linkout = identifier.strip()
        elif result.resolved_id.startswith("PMID:"):
            pmid_for_linkout = result.resolved_id[5:]
        if pmid_for_linkout:
            for lo_url in fetch_pubmed_linkout_urls(pmid_for_linkout):
                sections = _fetch_and_extract(lo_url)
                if sections:
                    result.text_source = f"PubMed LinkOut ({lo_url[:60]})"
                    result.funding_sections_found = list(sections.keys())
                    result.funding_text = "\n\n".join(
                        f"[{k}]\n{v}" for k, v in sections.items()
                    )
                    return result

    # -- Step 5: OpenAlex OA URL ----------------------------------------------
    if not result.text_source:
        if openalex_work is None and (doi or id_type == "title"):
            openalex_work = openalex_lookup(identifier, authors, year) if id_type == "title" else None
        if openalex_work:
            oa_url = openalex_oa_url(openalex_work)
            if oa_url:
                sections = _fetch_and_extract(oa_url)
                if sections is not None:
                    result.text_source = f"OpenAlex ({oa_url[:60]})"
                    result.funding_sections_found = list(sections.keys())
                    result.funding_text = "\n\n".join(
                        f"[{k}]\n{v}" for k, v in sections.items()
                    )
                    return result

    # -- Step 6: Unpaywall OA URL ---------------------------------------------
    if not result.text_source and doi:
        oa_url = unpaywall_oa_url(doi)
        if oa_url:
            sections = _fetch_and_extract(oa_url)
            if sections is not None:
                result.text_source = f"Unpaywall ({oa_url[:60]})"
                result.funding_sections_found = list(sections.keys())
                result.funding_text = "\n\n".join(
                    f"[{k}]\n{v}" for k, v in sections.items()
                )
                return result

    # -- Step 6b: Institutional repositories (DSpace) -------------------------
    # MIT DSpace (DSpace 7) indexes many MIT-affiliated papers.
    # Use the discovery search API, querying by DOI or title.
    if not result.text_source:
        dspace_query = doi or (identifier if id_type == "title" else "")
        if dspace_query:
            dspace_url = None
            try:
                # DSpace 7: /server/api/discover/search/objects
                r = _http_get(
                    "https://dspace.mit.edu/server/api/discover/search/objects",
                    params={"query": dspace_query[:200], "scope": "", "size": 3},
                    headers=HEADERS, timeout=15,
                )
                if r.status_code == 200:
                    data = r.json()
                    items = (data.get("_embedded", {})
                                 .get("searchResult", {})
                                 .get("_embedded", {})
                                 .get("objects", []))
                    input_tokens = set(re.sub(r"[^\w\s]", "",
                                              dspace_query).lower().split())
                    for obj in items:
                        iobj = obj.get("_embedded", {}).get("indexableObject", {})
                        handle = iobj.get("handle", "")
                        if not handle:
                            continue
                        # Verify title match when searching by title
                        if id_type == "title" and not doi:
                            candidate_title = iobj.get("name", "") or ""
                            cand_tokens = set(re.sub(r"[^\w\s]", "",
                                                     candidate_title).lower().split())
                            if input_tokens and len(input_tokens & cand_tokens) / len(input_tokens) < 0.5:
                                continue
                        dspace_url = f"https://dspace.mit.edu/handle/{handle}"
                        break
            except Exception:
                pass
            if dspace_url:
                sections = _fetch_and_extract(dspace_url)
                if sections:
                    result.text_source = f"MIT DSpace ({dspace_url[:60]})"
                    result.funding_sections_found = list(sections.keys())
                    result.funding_text = "\n\n".join(
                        f"[{k}]\n{v}" for k, v in sections.items()
                    )
                    return result

    # -- Step 6c: DOI direct fetch --------------------------------------------
    # For open-access publishers (Frontiers, MDPI, PLoS, PNAS, etc.) whose
    # landing page IS the full-text HTML, try doi.org/{doi} directly.
    if not result.text_source and doi:
        doi_url = f"https://doi.org/{doi}"
        sections = _fetch_and_extract(doi_url)
        if sections:
            result.text_source = f"DOI page ({doi_url[:60]})"
            result.funding_sections_found = list(sections.keys())
            result.funding_text = "\n\n".join(
                f"[{k}]\n{v}" for k, v in sections.items()
            )
            return result

    # -- Step 6d: Publisher-specific URLs ------------------------------------
    # For known publishers, try targeted full-text or article HTML pages that
    # are more likely to include acknowledgments than a generic DOI redirect.
    if not result.text_source and doi and publisher:
        for pub_url in _publisher_specific_urls(doi, publisher):
            sections = _fetch_and_extract(pub_url)
            if sections:
                result.text_source = f"Publisher page ({pub_url[:60]})"
                result.funding_sections_found = list(sections.keys())
                result.funding_text = "\n\n".join(
                    f"[{k}]\n{v}" for k, v in sections.items()
                )
                return result

    # -- Step 7: Europe PMC ---------------------------------------------------
    # Broader than PubMed/PMC; covers Elsevier, Springer, Wiley journals and
    # has its own full-text XML for many PMC-deposited articles.
    if not result.text_source:
        _epmc_title = identifier if id_type == "title" else result.title or ""
        sections, epmc_partial = europepmc_sections(doi=doi or "", title=_epmc_title, year=year, authors=authors)
        if sections and not epmc_partial:
            result.text_source = f"Europe PMC"
            result.funding_sections_found = list(sections.keys())
            result.funding_text = "\n\n".join(
                f"[{k}]\n{v}" for k, v in sections.items()
            )
            return result
        if sections and epmc_partial and not _fallback_source:
            # Grant IDs only — keep searching for the acknowledgments text
            _fallback_source = "Europe PMC grants (partial)"
            _fallback_sections = list(sections.keys())
            _fallback_text = "\n\n".join(f"[{k}]\n{v}" for k, v in sections.items())

    # -- Step 8: Semantic Scholar open-access PDF -----------------------------
    # Returns direct PDF URLs not always in Unpaywall; strong on IEEE/CS papers.
    if not result.text_source:
        _ss_title = identifier if id_type == "title" else result.title or ""
        ss_work = semantic_scholar_lookup(doi=doi or "", title=_ss_title, year=year, authors=authors)
        if ss_work:
            ss_url = semantic_scholar_oa_url(ss_work)
            if ss_url:
                sections = _fetch_and_extract(ss_url)
                if sections:
                    result.text_source = f"Semantic Scholar ({ss_url[:60]})"
                    result.funding_sections_found = list(sections.keys())
                    result.funding_text = "\n\n".join(
                        f"[{k}]\n{v}" for k, v in sections.items()
                    )
                    return result

    # -- Step 9: PubMed abstract HTML (Grant Support section) ----------------
    # Also partial — only the structured grant fields, not prose acknowledgments.
    # Save as fallback if nothing better has been found yet.
    if not result.text_source:
        pmid_for_abstract = None
        if id_type == "pmid":
            pmid_for_abstract = identifier.strip()
        elif result.resolved_id.startswith("PMID:"):
            pmid_for_abstract = result.resolved_id[5:]
        elif doi:
            pmid_for_abstract = search_pubmed(f"{doi}[doi]")
        if pmid_for_abstract:
            grant_text = pubmed_abstract_html_grants(pmid_for_abstract)
            if grant_text and not _fallback_source:
                # Only save if we don't already have a PubMed grant fallback
                _fallback_source = f"PubMed abstract (PMID:{pmid_for_abstract})"
                _fallback_sections = ["PubMed Grant Support"]
                _fallback_text = grant_text

    # -- Step 10: Web search for publisher / open-access page ----------------
    if not result.text_source and id_type == "title":
        web_url = _web_search_paper_url(identifier)
        if web_url:
            sections = _fetch_and_extract(web_url)
            if sections:
                result.text_source = f"Web ({web_url[:60]})"
                result.funding_sections_found = list(sections.keys())
                result.funding_text = "\n\n".join(
                    f"[{k}]\n{v}" for k, v in sections.items()
                )
                return result

    # -- Step 11: Investigator website PDF -----------------------------------
    if not result.text_source and id_type == "title":
        pdf_url = find_investigator_pdf(identifier, authors,
                                        known_pub_list_url=pub_list_url)
        if pdf_url:
            pdf_bytes = fetch_pdf_bytes(pdf_url)
            if pdf_bytes:
                sections = extract_funding_sections_from_pdf(pdf_bytes)
                if sections:
                    result.text_source = f"Investigator site ({pdf_url[:60]})"
                    result.funding_sections_found = list(sections.keys())
                    result.funding_text = "\n\n".join(
                        f"[{k}]\n{v}" for k, v in sections.items()
                    )
                    return result

    # -- Step 12: Preprint servers (last resort — acknowledgments may be less
    # complete than the published version) -----------------------------------
    # bioRxiv, medRxiv, arXiv, psyArXiv, chemRxiv, OSF Preprints, ACL Anthology
    if not result.text_source and (doi or id_type == "title"):
        _preprint_title = identifier if id_type == "title" else result.title or ""
        preprint_url = find_preprint_url(doi or identifier, id_type,
                                         title=_preprint_title)
        if preprint_url:
            sections = _fetch_and_extract(preprint_url)
            if sections is not None:
                server = _preprint_server_name(preprint_url)
                result.text_source = f"{server} ({preprint_url[:60]})"
                result.funding_sections_found = list(sections.keys())
                result.funding_text = "\n\n".join(
                    f"[{k}]\n{v}" for k, v in sections.items()
                )
                return result

    # -- Commit partial fallback (PubMed grant metadata / abstract HTML) ------
    # Only used if no full-text source was found above.
    if not result.text_source and _fallback_source:
        result.text_source = _fallback_source
        result.funding_sections_found = _fallback_sections or []
        result.funding_text = _fallback_text or ""
        return result

    if not result.text_source:
        result.text_source = "not found"
    return result


def _fetch_and_extract(url: str) -> Optional[dict[str, str]]:
    """
    Helper: given a URL, fetch it as HTML or PDF and extract funding sections.
    Returns the sections dict, or None if nothing useful was retrieved.
    """
    # Try as PDF first if URL looks like one
    if url.lower().endswith(".pdf") or "pdf" in url.lower():
        pdf_bytes = fetch_pdf_bytes(url)
        if pdf_bytes:
            sections = extract_funding_sections_from_pdf(pdf_bytes)
            if sections:
                return sections

    # ACM DL: also try the direct PDF URL (dl.acm.org/doi/pdf/<doi>)
    acm_m = re.search(r"dl\.acm\.org/doi/(?:abs/|full/)?(\S+?)(?:\?|$)", url)
    if acm_m:
        pdf_url = f"https://dl.acm.org/doi/pdf/{acm_m.group(1)}"
        pdf_bytes = fetch_pdf_bytes(pdf_url)
        if pdf_bytes:
            sections = extract_funding_sections_from_pdf(pdf_bytes)
            if sections:
                return sections

    # ACL Anthology: https://aclanthology.org/{id} → PDF at {id}.pdf
    acl_m = re.search(r"aclanthology\.org/([A-Za-z0-9.\-]+?)(?:\.pdf)?(?:\?|#|$)", url)
    if acl_m:
        pdf_url = f"https://aclanthology.org/{acl_m.group(1)}.pdf"
        pdf_bytes = fetch_pdf_bytes(pdf_url)
        if pdf_bytes:
            sections = extract_funding_sections_from_pdf(pdf_bytes)
            if sections:
                return sections

    # DSpace institutional repositories (MIT, Harvard, etc.):
    # scrape the item/entity page for a /bitstreams/.../download PDF link.
    if re.search(r"dspace\.|hdl\.handle\.net|handle\.net", url, re.IGNORECASE):
        html = try_fetch_html(url)
        if html:
            dsp_soup = BeautifulSoup(html, "html.parser")
            for a in dsp_soup.find_all("a", href=True):
                href = a["href"]
                if re.search(r"/bitstreams?/.*download|/bitstream/", href, re.IGNORECASE):
                    if not href.startswith("http"):
                        from urllib.parse import urljoin
                        href = urljoin(url, href)
                    pdf_bytes = fetch_pdf_bytes(href)
                    if pdf_bytes:
                        sections = extract_funding_sections_from_pdf(pdf_bytes)
                        if sections:
                            return sections

    # academia.edu: page body is a login wall — hunt for the PDF link in
    # <a href>, <meta content>, or og:url/citation_pdf_url meta tags.
    if "academia.edu" in url.lower():
        html = try_fetch_html(url)
        if html:
            ac_soup = BeautifulSoup(html, "html.parser")
            pdf_candidates = []
            # <meta name="citation_pdf_url"> or og:url pointing to a PDF
            for meta in ac_soup.find_all("meta"):
                name = meta.get("name", "") or meta.get("property", "")
                content = meta.get("content", "")
                if re.search(r"pdf_url|citation_pdf", name, re.IGNORECASE) and content:
                    pdf_candidates.append(content)
            # <a href> links to .pdf or /download
            for a in ac_soup.find_all("a", href=True):
                href = a["href"]
                if re.search(r"\.pdf(\?|$)|/download\b|attachments.*download",
                             href, re.IGNORECASE):
                    pdf_candidates.append(href)
            for href in pdf_candidates:
                if not href.startswith("http"):
                    from urllib.parse import urljoin
                    href = urljoin(url, href)
                pdf_bytes = fetch_pdf_bytes(href)
                if pdf_bytes:
                    sections = extract_funding_sections_from_pdf(pdf_bytes)
                    if sections:
                        return sections
        return None  # Don't try generic HTML extraction on academia.edu

    # Try as HTML
    html = try_fetch_html(url)
    if html:
        sections = extract_funding_sections_from_html(html)
        if sections:
            return sections

    # Last try: download as PDF even if URL doesn't say .pdf
    if not url.lower().endswith(".pdf"):
        pdf_bytes = fetch_pdf_bytes(url)
        if pdf_bytes:
            return extract_funding_sections_from_pdf(pdf_bytes) or None

    return None


def fetch_pubmed_grant_metadata(pmid: str) -> Optional[str]:
    """
    Fetch structured grant/funding metadata from PubMed via efetch (XML).
    Returns a plain-text summary of grant IDs, agencies, and countries, or None.
    """
    # (_entrez_get parses JSON, so XML needs this raw fetch.)
    try:
        r = _http_get(
            f"{ENTREZ_BASE}/efetch.fcgi",
            params={"db": "pubmed", "id": pmid, "rettype": "xml", "retmode": "xml",
                    **_ncbi_throttle()},
            headers=HEADERS, timeout=20,
        )
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "lxml-xml")
    except Exception:
        return None

    parts = []
    # Grant list
    for grant in soup.find_all("Grant"):
        gid_el   = grant.find("GrantID")
        agency_el = grant.find("Agency")
        country_el = grant.find("Country")
        gid      = gid_el.get_text(strip=True) if gid_el else ""
        agency   = agency_el.get_text(strip=True) if agency_el else ""
        country  = country_el.get_text(strip=True) if country_el else ""
        if gid or agency:
            parts.append(" ".join(filter(None, [gid, agency, country])))
    # Abstract funding statements sometimes included
    for afs in soup.find_all("AbstractText", {"Label": re.compile("fund|support|acknowledg", re.I)}):
        parts.append(afs.get_text(strip=True))

    return "PubMed Grants: " + "; ".join(parts) if parts else None


def fetch_pubmed_linkout_urls(pmid: str) -> list[str]:
    """
    Query NCBI elink with cmd=llinks to get publisher/provider LinkOut URLs
    for a given PMID.  Returns a list of URLs (may be empty).
    Annual Reviews, Wiley, APS, etc. often provide free-access PDFs this way.
    """
    try:
        r = _http_get(
            f"{ENTREZ_BASE}/elink.fcgi",
            params={"dbfrom": "pubmed", "id": pmid, "cmd": "llinks",
                    "retmode": "xml", **_ncbi_throttle()},
            headers=HEADERS, timeout=20,
        )
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "lxml-xml")
    except Exception:
        return []

    urls = []
    for url_tag in soup.find_all("Url"):
        u = url_tag.get_text(strip=True)
        if u.startswith("http"):
            urls.append(u)
    return urls


# ---------------------------------------------------------------------------
# Preprint server lookup
# ---------------------------------------------------------------------------

PREPRINT_HOSTS = re.compile(
    r"(biorxiv\.org|medrxiv\.org|arxiv\.org|psyarxiv\.com|osf\.io|aclanthology\.org)",
    re.IGNORECASE,
)


def _preprint_server_name(url: str) -> str:
    if "biorxiv" in url.lower():        return "bioRxiv"
    if "medrxiv" in url.lower():        return "medRxiv"
    if "arxiv" in url.lower():          return "arXiv"
    if "psyarxiv" in url.lower():       return "psyArXiv"
    if "chemrxiv" in url.lower():       return "chemRxiv"
    if "osf.io" in url.lower():         return "OSF Preprints"
    if "aclanthology" in url.lower():   return "ACL Anthology"
    return "Preprint"


def find_preprint_url(query: str, id_type: str,
                      title: str = "") -> Optional[str]:
    """
    Try to find a preprint for the paper on bioRxiv/medRxiv/arXiv/psyArXiv.

    query    — the identifier passed in (DOI, title, PMID, etc.)
    id_type  — "doi" | "title" | "pmid" | "pmcid"
    title    — original paper title (always pass this so arXiv/bioRxiv can
               search by title even when a DOI was resolved from Crossref)
    Returns a landing page or PDF URL, or None.
    """
    # 1. DOI might already be a preprint DOI (10.1101 = bioRxiv/medRxiv)
    if id_type == "doi" and "10.1101" in query:
        return f"https://www.biorxiv.org/content/{query}v1"

    # 2. Determine the search term to use for title-based preprint searches.
    # Prefer the explicit title arg; fall back to query when id_type == "title".
    search_term = title.strip() if title.strip() else (query if id_type == "title" else "")
    if not search_term:
        return None

    # Use the content search endpoint
    for server_url, server_name in [
        ("https://www.biorxiv.org", "bioRxiv"),
        ("https://www.medrxiv.org", "medRxiv"),
    ]:
        try:
            r = _http_get(
                f"{server_url}/search/{quote_plus(search_term[:100])}",
                headers=HEADERS, timeout=15,
            )
            if r.status_code != 200:
                continue
            soup = BeautifulSoup(r.text, "html.parser")
            input_tokens = set(re.sub(r"[^\w\s]", "", search_term).lower().split())
            # Try known Highwire selectors first, then fall back to any <a> whose
            # href contains /content/ (covers updated biorxiv/medrxiv markup)
            candidates = soup.select("a.highwire-cite-linked-title, span.highwire-cite-title")
            if not candidates:
                candidates = [a for a in soup.find_all("a", href=True)
                              if "/content/" in a.get("href", "")]
            for a in candidates:
                link_text = a.get_text(strip=True)
                link_tokens = set(re.sub(r"[^\w\s]", "", link_text).lower().split())
                overlap = len(input_tokens & link_tokens) / max(len(input_tokens), 1)
                if overlap >= 0.5:
                    href = a.get("href", "")
                    if href:
                        if href.startswith("/"):
                            href = server_url + href
                        return href
        except Exception:
            continue

    # arXiv API search (export.arxiv.org/api/query — current, returns Atom XML)
    # Strip punctuation that arXiv treats as operators (?, *, +, etc.) and
    # quote the term so it's treated as a phrase.
    try:
        arxiv_term = re.sub(r"[^\w\s]", " ", search_term).strip()[:200]
        r = _http_get(
            "https://export.arxiv.org/api/query",
            params={
                "search_query": f'ti:"{arxiv_term}"',
                "max_results": 5,
            },
            headers=HEADERS, timeout=15,
        )
        def _arxiv_match(response_text: str) -> Optional[str]:
            ax_soup = BeautifulSoup(response_text, "lxml-xml")
            input_tokens = set(re.sub(r"[^\w\s]", "", search_term).lower().split())
            for entry in ax_soup.find_all("entry"):
                title_el = entry.find("title")
                link_el  = entry.find("link", rel="alternate") or entry.find("id")
                if not title_el:
                    continue
                link_text   = title_el.get_text(strip=True)
                link_tokens = set(re.sub(r"[^\w\s]", "", link_text).lower().split())
                overlap = len(input_tokens & link_tokens) / max(len(input_tokens), 1)
                if overlap >= 0.5:
                    if link_el:
                        href = (link_el.get("href") or link_el.get_text(strip=True) or "")
                        if href:
                            return href
            return None

        if r.status_code == 200:
            hit = _arxiv_match(r.text)
            if hit:
                return hit
            # Phrase search returned nothing — retry without quotes (keyword mode)
            r2 = _http_get(
                "https://export.arxiv.org/api/query",
                params={"search_query": f"ti:{arxiv_term}", "max_results": 5},
                headers=HEADERS, timeout=15,
            )
            if r2.status_code == 200:
                hit = _arxiv_match(r2.text)
                if hit:
                    return hit
            # Last resort: search all fields (catches subtitle/abstract-only matches)
            r3 = _http_get(
                "https://export.arxiv.org/api/query",
                params={"search_query": f"all:{arxiv_term[:100]}", "max_results": 5},
                headers=HEADERS, timeout=15,
            )
            if r3.status_code == 200:
                hit = _arxiv_match(r3.text)
                if hit:
                    return hit
    except Exception:
        pass

    # ACL Anthology search (NLP/CL papers)
    if search_term:
        try:
            r = _http_get(
                "https://aclanthology.org/search/",
                params={"q": search_term[:150]},
                headers=HEADERS, timeout=15,
            )
            if r.status_code == 200:
                soup = BeautifulSoup(r.text, "html.parser")
                input_tokens = set(re.sub(r"[^\w\s]", "", search_term).lower().split())
                for a in soup.find_all("a", href=True):
                    href = a.get("href", "")
                    if not re.search(r"/\d{4}\.", href):
                        continue
                    link_text = a.get_text(strip=True)
                    link_tokens = set(re.sub(r"[^\w\s]", "", link_text).lower().split())
                    overlap = len(input_tokens & link_tokens) / max(len(input_tokens), 1)
                    if overlap >= 0.5:
                        if href.startswith("/"):
                            href = "https://aclanthology.org" + href
                        return href
        except Exception:
            pass

    # chemRxiv (chemistry preprints — Figshare-based API)
    if search_term:
        try:
            r = _http_post(
                "https://chemrxiv.org/engage/chemrxiv/public-api/v1/items",
                json={"term": search_term[:150], "skip": 0, "limit": 3},
                headers={**HEADERS, "Content-Type": "application/json"},
                timeout=15,
            )
            if r.status_code == 200:
                items = r.json().get("itemHits", [])
                input_tokens = set(re.sub(r"[^\w\s]", "", search_term).lower().split())
                for hit in items:
                    item = hit.get("item", {})
                    cand = (item.get("title") or "")
                    cand_tokens = set(re.sub(r"[^\w\s]", "", cand).lower().split())
                    overlap = len(input_tokens & cand_tokens) / max(len(input_tokens), 1)
                    if overlap >= 0.5:
                        slug = item.get("slug", "") or item.get("id", "")
                        if slug:
                            return f"https://chemrxiv.org/engage/chemrxiv/article-details/{slug}"
        except Exception:
            pass

    # OSF Preprints (psychology, social science, interdisciplinary)
    if search_term:
        try:
            r = _http_get(
                "https://api.osf.io/v2/preprints/",
                params={"filter[title]": search_term[:150], "page[size]": 3},
                headers=HEADERS, timeout=15,
            )
            if r.status_code == 200:
                items = r.json().get("data", [])
                input_tokens = set(re.sub(r"[^\w\s]", "", search_term).lower().split())
                for item in items:
                    attrs = item.get("attributes", {})
                    cand = (attrs.get("title") or "")
                    cand_tokens = set(re.sub(r"[^\w\s]", "", cand).lower().split())
                    overlap = len(input_tokens & cand_tokens) / max(len(input_tokens), 1)
                    if overlap >= 0.5:
                        links = item.get("links", {})
                        url = links.get("preprint_doi") or links.get("html") or ""
                        if url:
                            return url
        except Exception:
            pass

    return None


# ---------------------------------------------------------------------------
# Europe PMC
# ---------------------------------------------------------------------------

def europepmc_lookup(doi: str = "", title: str = "", year=None, authors: str = "") -> Optional[dict]:
    """Search Europe PMC by DOI or title. Returns the best matching result or None."""
    try:
        query = f"DOI:{doi}" if doi else f'TITLE:"{title[:150]}"'
        r = _http_get(
            "https://www.ebi.ac.uk/europepmc/webservices/rest/search",
            params={"query": query, "format": "json", "pageSize": 3,
                    "resultType": "core"},
            headers=HEADERS, timeout=15,
        )
        if r.status_code != 200:
            return None
        results = r.json().get("resultList", {}).get("result", [])
        if not results:
            return None
        if doi:
            return results[0]
        # Title search — verify overlap
        input_tokens = set(re.sub(r"[^\w\s]", "", title).lower().split())
        for item in results:
            cand = (item.get("title") or "")
            cand_tokens = set(re.sub(r"[^\w\s]", "", cand).lower().split())
            if input_tokens:
                ov = len(input_tokens & cand_tokens) / len(input_tokens)
                if ov >= 0.5:
                    names = [a.strip().split(" ")[0] for a in (item.get("authorString") or "").split(",")]
                    yr = [int(item["pubYear"])] if str(item.get("pubYear", "")).isdigit() else []
                    if _verify_candidate(ov, yr, names, year, authors):
                        return item
    except Exception:
        pass
    return None


def europepmc_full_text(pmcid: str = "", epmc_id: str = "", source: str = "MED") -> Optional[str]:
    """Fetch full-text XML from Europe PMC. Returns XML string or None."""
    try:
        # Europe PMC uses its own IDs; pmcid like PMC1234567 → id=1234567, source=PMC
        if pmcid:
            num = re.sub(r"[^\d]", "", pmcid)
            r = _http_get(
                f"https://www.ebi.ac.uk/europepmc/webservices/rest/PMC{num}/fullTextXML",
                headers=HEADERS, timeout=20,
            )
        else:
            r = _http_get(
                f"https://www.ebi.ac.uk/europepmc/webservices/rest/{source}/{epmc_id}/fullTextXML",
                headers=HEADERS, timeout=20,
            )
        if r.status_code == 200 and len(r.text) > 500:
            return r.text
    except Exception:
        pass
    return None


def europepmc_sections(doi: str = "", title: str = "",
                        pmcid: str = "", year=None, authors: str = "") -> tuple[Optional[dict[str, str]], bool]:
    """
    Try Europe PMC for a paper. Returns (sections, is_partial).
    Tries full-text XML first; falls back to the structured grant list, which
    is flagged partial (grant IDs only — no acknowledgments prose).
    """
    work = europepmc_lookup(doi=doi, title=title, year=year, authors=authors)
    if not work:
        return None, False

    epmc_pmcid = work.get("pmcid", "")  # e.g. "PMC1234567"
    epmc_id    = work.get("id", "")
    epmc_src   = work.get("source", "MED")

    # 1. Full-text XML via Europe PMC (PMC-deposited articles)
    xml_text = None
    if epmc_pmcid:
        xml_text = europepmc_full_text(pmcid=epmc_pmcid)
    if not xml_text and epmc_id:
        xml_text = europepmc_full_text(epmc_id=epmc_id, source=epmc_src)
    if xml_text:
        sections = extract_funding_sections_from_pmc_xml(xml_text)
        if sections:
            return sections, False

    # 2. Grant / funding metadata from the search result (partial)
    grants = (work.get("grantsList") or {}).get("grant", [])
    if grants:
        lines = []
        for g in grants:
            agency  = g.get("agency", "")
            gid     = g.get("grantId", "")
            acronym = g.get("acronym", "")
            if agency or gid:
                lines.append(f"{agency} {gid} {acronym}".strip())
        if lines:
            return {"Europe PMC Grants": "; ".join(lines)}, True

    return None, False


# ---------------------------------------------------------------------------
# Semantic Scholar
# ---------------------------------------------------------------------------

def semantic_scholar_lookup(doi: str = "", title: str = "", year=None, authors: str = "") -> Optional[dict]:
    """Query Semantic Scholar for a paper. Returns the work dict or None."""
    try:
        fields = "title,externalIds,openAccessPdf,tldr,year,authors.name"
        if doi:
            r = _http_get(
                f"https://api.semanticscholar.org/graph/v1/paper/DOI:{quote_plus(doi)}",
                params={"fields": fields},
                headers=HEADERS, timeout=15,
            )
            if r.status_code == 200:
                return r.json()
        if title:
            r = _http_get(
                "https://api.semanticscholar.org/graph/v1/paper/search",
                params={"query": title[:200], "fields": fields, "limit": 3},
                headers=HEADERS, timeout=15,
            )
            if r.status_code == 200:
                items = r.json().get("data", [])
                input_tokens = set(re.sub(r"[^\w\s]", "", title).lower().split())
                for item in items:
                    cand = (item.get("title") or "")
                    cand_tokens = set(re.sub(r"[^\w\s]", "", cand).lower().split())
                    if input_tokens:
                        ov = len(input_tokens & cand_tokens) / len(input_tokens)
                        if ov >= 0.5:
                            names = [(a.get("name") or "").split(" ")[-1] for a in item.get("authors") or []]
                            if _verify_candidate(ov, item.get("year") or [], names, year, authors):
                                return item
    except Exception:
        pass
    return None


def semantic_scholar_oa_url(work: dict) -> Optional[str]:
    """Extract open-access PDF URL from a Semantic Scholar work dict."""
    oa = work.get("openAccessPdf") or {}
    return oa.get("url")


# ---------------------------------------------------------------------------
# PubMed abstract HTML (Grant Support section)
# ---------------------------------------------------------------------------

def pubmed_abstract_html_grants(pmid: str) -> Optional[str]:
    """
    Fetch the PubMed abstract HTML page and extract the 'Grant support' section.
    This is distinct from the structured grant metadata and sometimes has more detail.
    """
    try:
        url = f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/"
        html = try_fetch_html(url)
        if not html:
            return None
        soup = BeautifulSoup(html, "html.parser")
        # PubMed marks grants with <div class="grants"> or <dl class="grants-list">
        for sel in ["div.grants", "dl.grants-list", "#grants", ".grant-support"]:
            el = soup.select_one(sel)
            if el:
                return el.get_text(separator=" ", strip=True)
        # Generic: look for a heading containing "grant support" or "funding"
        for heading in soup.find_all(["h2", "h3", "h4", "dt", "strong"]):
            text = heading.get_text(strip=True).lower()
            if re.search(r"grant\s+support|funding", text):
                # Grab sibling/parent content
                parent = heading.parent
                if parent:
                    return parent.get_text(separator=" ", strip=True)
    except Exception:
        pass
    return None


def unpaywall_oa_url(doi: str) -> Optional[str]:
    try:
        r = _http_get(
            f"https://api.unpaywall.org/v2/{quote_plus(doi)}",
            params={"email": CONTACT_EMAIL},
            headers=HEADERS, timeout=15
        )
        if r.status_code == 200:
            data = r.json()
            best = data.get("best_oa_location") or {}
            return best.get("url_for_pdf") or best.get("url")
    except Exception:
        pass
    return None


def _is_paywall_page(html: str) -> bool:
    """Return True if the HTML looks like a login/access-denied wall."""
    # Check a sample of the page (title + first 2000 chars) to avoid false positives
    # from papers that mention "log in" in their text
    sample = html[:3000]
    return bool(_PAYWALL_RE.search(sample))


_META_REFRESH_RE = re.compile(
    r"http-equiv=[\"']?refresh[\"']?[^>]*content=[\"'][^\"']*?url=([^\"'>\s]+)",
    re.IGNORECASE,
)


def try_fetch_html(url: str, _via_proxy: bool = False, _hops: int = 0) -> Optional[str]:
    """
    Fetch a page as HTML. The page is returned even if it looks like a login
    wall (the caller's extraction decides whether it holds anything useful);
    EZproxy variants are only tried when the direct page looks paywalled.
    """
    try:
        r = _http_get(url, headers=HEADERS, timeout=25, allow_redirects=True)
        if r.status_code == 200 and "html" in r.headers.get("content-type", ""):
            html = r.text
            # One-hop <meta http-equiv="refresh"> redirect (e.g. linkinghub.elsevier.com);
            # `requests` only follows HTTP-level redirects.
            if _hops == 0 and len(html) < 6000:
                m = _META_REFRESH_RE.search(html)
                if m:
                    from urllib.parse import urljoin
                    target = urljoin(r.url, m.group(1))
                    followed = try_fetch_html(target, _via_proxy=_via_proxy, _hops=1)
                    if followed:
                        return followed
            if _EZPROXY_BASES and not _via_proxy and _is_paywall_page(html):
                for base in _EZPROXY_BASES:
                    proxy_url = base + requests.utils.requote_uri(url)
                    result = try_fetch_html(proxy_url, _via_proxy=True)
                    if result and not _is_paywall_page(result):
                        return result
            return html
        elif r.status_code in (401, 403) and _EZPROXY_BASES and not _via_proxy:
            for base in _EZPROXY_BASES:
                proxy_url = base + requests.utils.requote_uri(url)
                result = try_fetch_html(proxy_url, _via_proxy=True)
                if result and not _is_paywall_page(result):
                    return result
    except Exception:
        pass
    return None


# ---------------------------------------------------------------------------
# OpenAlex lookup
# ---------------------------------------------------------------------------

OPENALEX_API = "https://api.openalex.org/works"

def openalex_lookup(title: str, authors: str = "", year=None) -> Optional[dict]:
    """
    Search OpenAlex for a paper by title.
    Returns the best matching work dict (with oa_url, doi, etc.) or None.
    Accepts match if title token overlap >= 0.5.
    """
    try:
        r = _http_get(
            OPENALEX_API,
            params={
                "filter": f"title.search:{title}",
                "per_page": 5,
                "select": "id,doi,title,open_access,best_oa_location,primary_location,publication_year,authorships",
            },
            headers={**HEADERS, "mailto": CONTACT_EMAIL},
            timeout=15,
        )
        r.raise_for_status()
        results = r.json().get("results", [])
    except Exception:
        return None

    if not results:
        return None

    input_tokens = set(re.sub(r"[^\w\s]", "", title).lower().split())
    for work in results:
        candidate = (work.get("title") or "")
        cand_tokens = set(re.sub(r"[^\w\s]", "", candidate).lower().split())
        if not input_tokens:
            continue
        overlap = len(input_tokens & cand_tokens) / len(input_tokens)
        if _is_non_article_doi((work.get("doi") or "").replace("https://doi.org/", "")):
            continue
        if overlap >= 0.5:
            surnames = [((a.get("author") or {}).get("display_name") or "").split()[-1]
                        if (a.get("author") or {}).get("display_name") else ""
                        for a in work.get("authorships") or []]
            if _verify_candidate(overlap, work.get("publication_year"), surnames, year, authors):
                return work
    return None


def openalex_oa_url(work: dict) -> Optional[str]:
    """Extract the best open-access PDF or landing URL from an OpenAlex work."""
    best = work.get("best_oa_location") or {}
    url = best.get("pdf_url") or best.get("landing_page_url")
    if url:
        return url
    # fall back to primary location
    primary = work.get("primary_location") or {}
    return primary.get("pdf_url") or primary.get("landing_page_url")


# ---------------------------------------------------------------------------
# PDF text extraction (PyMuPDF)
# ---------------------------------------------------------------------------

def fetch_pdf_bytes(url: str, _via_proxy: bool = False) -> Optional[bytes]:
    """Download a PDF from a URL and return raw bytes, or None on failure."""
    try:
        r = _http_get(url, headers=HEADERS, timeout=40, allow_redirects=True)
        ct = r.headers.get("content-type", "")
        if r.status_code == 200 and ("pdf" in ct or url.lower().endswith(".pdf")):
            return r.content
        # Got HTML instead of PDF — likely a paywall redirect
        if r.status_code in (200, 401, 403) and _EZPROXY_BASES and not _via_proxy:
            if r.status_code != 200 or "html" in ct:
                for base in _EZPROXY_BASES:
                    proxy_url = base + requests.utils.requote_uri(url)
                    result = fetch_pdf_bytes(proxy_url, _via_proxy=True)
                    if result:
                        return result
    except Exception:
        pass
    return None


def extract_funding_sections_from_pdf(pdf_bytes: bytes) -> dict[str, str]:
    """
    Extract funding / acknowledgment sections from a PDF.

    Strategy: scan every page for lines that look like a section heading
    matching FUNDING_HEADING_RE.  Collect the text that follows until the
    next heading-like line or end of document.  Because PDFs don't have
    structural tags, we also do a focused scan of the final 30% of the
    document where acknowledgments almost always appear.
    """
    try:
        import fitz  # PyMuPDF
    except ImportError:
        return {}

    try:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    except Exception:
        return {}

    # Collect all text with page numbers
    pages_text: list[str] = []
    for page in doc:
        pages_text.append(page.get_text("text"))
    doc.close()

    full_text = "\n".join(pages_text)
    # Re-join words hyphenated across line breaks ("Foun-\ndation" -> "Foundation"),
    # which otherwise defeats keyword matching.
    full_text = re.sub(r"(\w)-\n(\w)", r"\1\2", full_text)
    # Focus on the last 40% of the document for speed, but scan all if short
    scan_start = max(0, int(len(full_text) * 0.60))
    tail_text = full_text[scan_start:]

    sections: dict[str, str] = {}

    # Headings that end an acknowledgment block. Without these the body ran on
    # through the reference list, where author names (e.g. "Simons, D.") produced
    # false positives.
    # The line must be (essentially) just the heading, e.g. "References" or
    # "5. REFERENCES" — not body text that happens to start with one of these words.
    end_heading_re = re.compile(
        r"^\W*(?:\d+\.?\s*)?(?:references?|bibliography|literature\s+cited|"
        r"works\s+cited|appendix(?:\s+\w+)?|appendices|supplementary(?:\s+\w+)?|"
        r"supporting\s+information|author\s+contributions?|data\s+availability"
        r"(?:\s+statement)?|abbreviations)\s*:?\W*$", re.IGNORECASE)

    # A funding heading on a line of its own: short, starts with a capital,
    # no sentence punctuation at the end. (Wrapped body lines such as "and NIH
    # grant R01 123." or "the Simons Foundation" must not qualify.)
    def is_standalone_heading(s: str) -> bool:
        return (0 < len(s) <= 60 and len(s.split()) <= 6
                and (s[0].isupper() or s[0].isdigit())
                and not s.endswith((".", ",", ";"))
                and bool(FUNDING_HEADING_RE.search(s)))

    # Run-in heading: "Acknowledgments. We thank ..." / "Funding: This work ..."
    run_in_re = re.compile(
        r"^\W*(?:\d+\.?\s*)?(acknowledg\w*|funding(?:\s+\w+)?|financial\s+support|"
        r"grant\s+support)\s*[.:\u2013\u2014-]\s+(\S.*)$", re.IGNORECASE)

    # An ALL-CAPS line (e.g. "AUTHOR CONTRIBUTIONS") starts the next section.
    def is_caps_heading(s: str) -> bool:
        words = s.split()
        return (s.isupper() and 0 < len(words) <= 6 and not re.search(r"\d", s)
                and any(len(w) >= 4 and w.isalpha() for w in words)
                and not s.endswith((".", ",", ";")))

    lines = [ln.strip() for ln in tail_text.splitlines()]
    i = 0
    while i < len(lines):
        line = lines[i]
        heading, body_lines = None, []
        run_in = run_in_re.match(line) if 0 < len(line) <= 200 else None
        if is_standalone_heading(line):
            heading = line
        elif run_in:
            heading, body_lines = run_in.group(1), [run_in.group(2)]
        if heading is None:
            i += 1
            continue

        body_len = sum(len(b) + 1 for b in body_lines)
        j = i + 1
        while j < len(lines):
            nl = lines[j]
            if not nl:
                j += 1
                continue
            if end_heading_re.match(nl):
                break
            if is_standalone_heading(nl):
                break          # next funding-type heading starts its own section
            if body_lines and is_caps_heading(nl):
                break
            body_lines.append(nl)
            body_len += len(nl) + 1
            j += 1
            if body_len > _MAX_SECTION_CHARS:
                break

        body = " ".join(body_lines)[:_MAX_SECTION_CHARS]
        if body:
            key, n = heading, 2
            while key in sections:
                key, n = f"{heading} ({n})", n + 1
            sections[key] = body
        i = max(j, i + 1)

    # First-page footnotes: many journals (Neuron, Cell Press, some IEEE/ACM and
    # society journals) print "This work was supported by ..." as a footnote on
    # page 1 with no Acknowledgments heading at the end.
    cue_re = re.compile(
        r"(?:supported|funded|funding|financed|sponsored)\s+(?:in\s+part\s+)?(?:by|through|from)|"
        r"\bgrants?\b|fellowship|acknowledg|\bawards?\b", re.IGNORECASE)
    fn_sentences: list[str] = []
    for pg in pages_text[:2]:
        pg = re.sub(r"(\w)-\n(\w)", r"\1\2", pg)
        # unwrap line breaks, then split into sentences
        flat = re.sub(r"\s*\n\s*", " ", pg)
        for sent in re.split(r"(?<=[.!?])\s+(?=[A-Z])", flat):
            if 20 <= len(sent) <= 600 and cue_re.search(sent):
                fn_sentences.append(sent.strip())
    if fn_sentences:
        footnote = " ".join(fn_sentences)[:_MAX_SECTION_CHARS]
        already = " ".join(sections.values())
        if footnote and footnote not in already:
            sections["First-page footnote"] = footnote

    return sections


# ---------------------------------------------------------------------------
# Investigator website scraping
# ---------------------------------------------------------------------------

def find_investigator_pdf(title: str, authors: str,
                          known_pub_list_url: str = "") -> Optional[str]:
    """
    Try to find a PDF link for the paper on the first author's lab/profile page.

    Steps:
      0. If a known_pub_list_url was pre-loaded from the AUTHORS sheet, try it first.
      1. Use OpenAlex author search to find the first author's profile URL.
      2. If that fails, use a DuckDuckGo search for "<author name> publications".
      3. Fetch the profile/publications page and look for anchor tags whose
         text fuzzy-matches the paper title and whose href ends in .pdf or
         points to a known preprint/lab server.
    Returns a PDF URL string, or None.
    """
    if not authors:
        return None

    first_author = authors.split("|")[0].strip()
    if not first_author:
        return None

    # 0. Known pub-list URL from the AUTHORS sheet (highest priority)
    if known_pub_list_url:
        pdf_url = _scrape_page_for_pdf(known_pub_list_url, title)
        if pdf_url:
            return pdf_url

    # 1. OpenAlex author profile
    profile_url = _openalex_author_profile_url(first_author)

    # 2. DuckDuckGo fallback
    if not profile_url:
        profile_url = _ddg_lab_page(first_author)

    if not profile_url:
        return None

    # 3. Scrape the page for a matching PDF link
    return _scrape_page_for_pdf(profile_url, title)


def _openalex_author_profile_url(author_name: str) -> Optional[str]:
    """Return the first author's profile landing_page_url from OpenAlex."""
    try:
        r = _http_get(
            "https://api.openalex.org/authors",
            params={
                "filter": f"display_name.search:{author_name}",
                "per_page": 1,
                "select": "id,display_name,affiliations",
            },
            headers={**HEADERS, "mailto": CONTACT_EMAIL},
            timeout=10,
        )
        r.raise_for_status()
        results = r.json().get("results", [])
        if results:
            # Get works page from the author's most recent affiliation institution
            affiliations = results[0].get("affiliations") or []
            for aff in affiliations:
                inst = aff.get("institution") or {}
                url = inst.get("homepage_url")
                if url:
                    return url
    except Exception:
        pass
    return None


def _ddg_lab_page(author_name: str) -> Optional[str]:
    """
    Use DuckDuckGo HTML search to find the author's lab publications page.
    Returns the first result URL, or None.
    """
    query = f'"{author_name}" lab publications site:edu OR site:mit.edu'
    try:
        r = _http_get(
            "https://html.duckduckgo.com/html/",
            params={"q": query},
            headers={**HEADERS, "Accept": "text/html"},
            timeout=15,
        )
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")
        for a in soup.select("a.result__url, a.result__a"):
            href = a.get("href", "")
            if href.startswith("http") and ("edu" in href or "lab" in href.lower()):
                return href
    except Exception:
        pass
    return None


def _web_search_paper_url(title: str) -> Optional[str]:
    """
    Use DuckDuckGo to search for the paper by title and return the first
    result URL that looks like a publisher or open-access page (not a database
    like PubMed, Scopus, Web of Science, or a paywall aggregator).
    Skips known closed-access aggregators; prefers HTML pages likely to have
    full text (journal sites, PMC, institutional repos, preprint servers).
    """
    SKIP_HOSTS = re.compile(
        r"(pubmed\.ncbi|ncbi\.nlm\.nih|scopus\.com|webofscience|"
        r"researchgate\.net|semanticscholar\.org|lens\.org|"
        r"scholar\.google|springer\.com/article$|"
        r"wiley\.com/doi$|tandfonline\.com/doi/abs|"
        r"publons\.com|dimensions\.ai|altmetric\.com|"
        r"crossref\.org/works|base-search\.net)",
        re.IGNORECASE,
    )
    query = f'"{title[:120]}" full text'
    try:
        r = _http_get(
            "https://html.duckduckgo.com/html/",
            params={"q": query},
            headers={**HEADERS, "Accept": "text/html"},
            timeout=15,
        )
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")
        for a in soup.select("a.result__a"):
            href = a.get("href", "")
            if not href.startswith("http"):
                continue
            if SKIP_HOSTS.search(href):
                continue
            # Quick title sanity-check: result anchor text should share tokens
            anchor_text = a.get_text().strip()
            link_tokens = set(re.sub(r"[^\w\s]", "", anchor_text).lower().split())
            title_tokens = set(re.sub(r"[^\w\s]", "", title).lower().split())
            if len(title_tokens & link_tokens) / max(len(title_tokens), 1) >= 0.4:
                return href
        # Relax: return first non-skipped result even without title match
        for a in soup.select("a.result__a"):
            href = a.get("href", "")
            if href.startswith("http") and not SKIP_HOSTS.search(href):
                return href
    except Exception:
        pass
    return None


def _scrape_page_for_pdf(page_url: str, title: str) -> Optional[str]:
    """
    Fetch page_url and return the href of the anchor whose text best matches
    'title' and whose link looks like a PDF (ends in .pdf or contains
    common preprint/lab hostnames).
    Accepts match if title token overlap >= 0.5.
    """
    try:
        r = _http_get(page_url, headers=HEADERS, timeout=20, allow_redirects=True)
        if r.status_code != 200:
            return None
        soup = BeautifulSoup(r.text, "html.parser")
    except Exception:
        return None

    input_tokens = set(re.sub(r"[^\w\s]", "", title).lower().split())
    PDF_HOSTS = re.compile(
        r"(\.pdf$|arxiv\.org|biorxiv\.org|psyarxiv|osf\.io|researchgate|"
        r"semanticscholar|mit\.edu|harvard\.edu|stanford\.edu|princeton\.edu)",
        re.IGNORECASE,
    )

    best_url, best_score = None, 0.0
    for a in soup.find_all("a", href=True):
        href = a["href"]
        # Make absolute
        if href.startswith("/"):
            from urllib.parse import urlparse
            parsed = urlparse(page_url)
            href = f"{parsed.scheme}://{parsed.netloc}{href}"
        if not href.startswith("http"):
            continue

        link_text = a.get_text(strip=True)
        link_tokens = set(re.sub(r"[^\w\s]", "", link_text).lower().split())
        if not link_tokens:
            continue
        overlap = len(input_tokens & link_tokens) / max(len(input_tokens), 1)

        if overlap >= 0.5 and PDF_HOSTS.search(href):
            if overlap > best_score:
                best_score = overlap
                best_url = href

    return best_url



# ===========================================================================
# paperfinder hooks (capture of fetched payloads; used by paperfinder.core)
# ===========================================================================
# paperfinder.core sets _tls.capture = {} for the duration of one paper. While it
# is set, the three fetch points and the three section extractors record what
# they fetched, so the library can keep the full text / raw file / PDF of the
# source that actually produced the result. With _tls.capture unset (the CLI
# path) the wrappers do nothing, so the funding script behaves exactly as before.

_FULLTEXT_MIN_CHARS = {"xml": 8000, "html": 15000, "pdf": 10000}


def payload_to_text(kind: str, payload) -> str:
    """Plain text of a captured payload ('xml' | 'html' | 'pdf')."""
    try:
        if kind == "xml":
            import xml.etree.ElementTree as ET
            root = ET.fromstring(payload)

            def walk(el):          # everything (front matter, body, back matter incl. acknowledgments), minus the reference list
                if el.tag.split("}")[-1] == "ref-list":
                    return []
                out = [el.text or ""]
                for ch in el:
                    out.extend(walk(ch))
                    out.append(ch.tail or "")
                return out
            return re.sub(r"\s+", " ", " ".join(walk(root))).strip()
        if kind == "html":
            soup = BeautifulSoup(payload, "html.parser")
            for t in soup(["script", "style", "noscript", "nav", "header", "footer"]):
                t.decompose()
            return re.sub(r"\s+", " ", soup.get_text(" ")).strip()
        if kind == "pdf":
            import fitz
            doc = fitz.open(stream=payload, filetype="pdf")
            txt = "\n".join(pg.get_text() for pg in doc)
            return re.sub(r"(\w)-\n(\w)", r"\1\2", txt).strip()
    except Exception:
        pass
    return ""


def _remember_url(fn, label=None):
    def wrapper(first, *a, **k):
        if getattr(_tls, "capture", None) is not None:
            _tls.capture["last_url"] = label(first) if label else str(first)
        return fn(first, *a, **k)
    wrapper.__wrapped__ = fn
    return wrapper


def _capturing_extractor(kind, fn):
    def wrapper(payload, *a, **k):
        sections = fn(payload, *a, **k)
        cap = getattr(_tls, "capture", None)
        if cap is None:
            return sections
        if sections:
            cap["last_good"] = {"kind": kind, "payload": payload, "url": cap.get("last_url", "")}
        elif cap.get("want_full_text"):
            body = payload_to_text(kind, payload)
            if len(body) >= _FULLTEXT_MIN_CHARS[kind]:
                cap["last_good"] = {"kind": kind, "payload": payload, "url": cap.get("last_url", "")}
                sections = {"Full text": "(full text retained; no acknowledgment section found)"}
        return sections
    wrapper.__wrapped__ = fn
    return wrapper


def _logging_http(fn):
    def wrapper(url, **kwargs):
        cap = getattr(_tls, "capture", None)
        if cap is not None:
            m = re.match(r"https?://([^/]+)", str(url))
            if m:
                cap.setdefault("hosts", {})[m.group(1)] = None
        try:
            return fn(url, **kwargs)
        except requests.exceptions.Timeout as exc:
            if cap is not None and "time budget" in str(exc):
                cap["timed_out"] = True
            raise
    wrapper.__wrapped__ = fn
    return wrapper


fetch_pmc_full_text = _remember_url(fetch_pmc_full_text, lambda pmcid: f"efetch:pmc:{pmcid}")
try_fetch_html = _remember_url(try_fetch_html)
fetch_pdf_bytes = _remember_url(fetch_pdf_bytes)
extract_funding_sections_from_pmc_xml = _capturing_extractor("xml", extract_funding_sections_from_pmc_xml)
extract_funding_sections_from_html = _capturing_extractor("html", extract_funding_sections_from_html)
extract_funding_sections_from_pdf = _capturing_extractor("pdf", extract_funding_sections_from_pdf)
_http_get = _logging_http(_http_get)
_http_post = _logging_http(_http_post)
