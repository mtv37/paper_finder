"""The search pipeline as an ordered list of sources, each logging an attempt.

Behaviour for want="acknowledgments" is identical to the original resolve_and_fetch (checked by
tests/test_pipeline_equivalence.py, which replays scripted scenarios through both). What is new:

* every source records an Attempt (outcome, url, milliseconds, detail)
* acceptance depends on `want`: "acknowledgments" stops at the first source that yields a funding /
  acknowledgment section; "full_text" keeps searching until a source yields the paper's full text
  (pages that give less are kept as fallbacks); "identify" only resolves identifiers
* an optional open-access PDF request (save_pdf) when the text came from XML/HTML
"""
from __future__ import annotations

import re
import time
from dataclasses import asdict, dataclass, field
from typing import Callable, Optional

import requests
from bs4 import BeautifulSoup

from . import _engine as E
from .models import Extent, Version, Want

SENTINEL = "Full text"           # key the capture hook adds in full_text mode when a page has no ack section

_EXTENT_ORDER = {Extent.FULL_TEXT.value: 0, Extent.ARTICLE_PAGE.value: 1, Extent.ABSTRACT_ONLY.value: 2,
                 Extent.METADATA_ONLY.value: 3, Extent.NOT_FOUND.value: 4}


@dataclass
class Attempt:
    source: str
    outcome: str          # hit | partial | kept | no_text | no_candidate | skipped | error | timeout
    url: str = ""
    ms: int = 0
    detail: str = ""

    def to_dict(self):
        return asdict(self)


@dataclass
class Candidate:
    text_source: str
    sections: dict
    partial: bool = False
    payload: Optional[dict] = None       # {"kind": "xml"|"html"|"pdf", "payload": ..., "url": ...}
    extent: str = ""
    version: str = ""
    text_chars: int = 0
    extent_basis: str = ""


def sections_text(sections: dict) -> str:
    return "\n\n".join(f"[{k}]\n{v}" for k, v in sections.items())


def classify(text_source: str, payload: Optional[dict]) -> tuple[str, str, str, int]:
    """-> (extent, basis, version, text_chars)"""
    if not text_source or text_source == "not found":
        return Extent.NOT_FOUND.value, "", Version.UNKNOWN.value, 0
    version = (Version.PREPRINT.value if str(text_source).startswith(E._PREPRINT_PREFIXES)
               else Version.PUBLISHED.value)
    if E._is_partial_source(text_source):
        extent = (Extent.ABSTRACT_ONLY.value if str(text_source).startswith("PubMed abstract")
                  else Extent.METADATA_ONLY.value)
        return extent, "inferred", version, 0
    if payload:
        n = len(E.payload_to_text(payload["kind"], payload["payload"]))
        ext = Extent.FULL_TEXT.value if n >= E._FULLTEXT_MIN_CHARS[payload["kind"]] else Extent.ARTICLE_PAGE.value
        return ext, "measured", version, n
    if str(text_source).startswith(("DOI page", "Investigator site", "Web", "Publisher page")):
        return Extent.ARTICLE_PAGE.value, "inferred", version, 0
    return Extent.FULL_TEXT.value, "inferred", version, 0


class Ctx:
    """Everything the sources share for one paper."""

    def __init__(self, identifier: str, authors: str, pub_list_url: str, publisher: str, year, want: Want):
        self.raw_identifier = identifier
        self.id_type = E.detect_id_type(identifier)
        self.identifier = E._normalize_title(identifier) if self.id_type == "title" else identifier
        self.authors, self.pub_list_url, self.publisher, self.year, self.want = authors, pub_list_url, publisher, year, want
        self.doi: Optional[str] = None
        self.pmcid: Optional[str] = None
        self.resolved_id = ""
        self.title = ""
        self.openalex_work: Optional[dict] = None
        self.pmc_xml_no_sections = False        # PMC XML fetched but empty of sections -> try the PMC HTML page
        self.candidates: list[Candidate] = []
        self.attempts: list[Attempt] = []
        self.verified_by = ""                    # which resolver matched the title (for the verification field)
        self.satisfied = False                   # a candidate satisfying `want` was found
        self.timed_out = False
        self.hosts: list = []

    @property
    def cap(self) -> dict:
        return E._tls.capture

    @property
    def title_query(self) -> str:
        return self.identifier if self.id_type == "title" else self.title or ""

    def pmid_from_resolution(self) -> Optional[str]:
        if self.id_type == "pmid":
            return self.identifier.strip()
        if self.resolved_id.startswith("PMID:"):
            return self.resolved_id[5:]
        return None

    # -- fetching -------------------------------------------------------------
    def fetch(self, url: str) -> tuple[Optional[dict], Optional[dict]]:
        """_fetch_and_extract(url) plus the payload that produced the sections."""
        self.cap.pop("last_good", None)
        sections = E._fetch_and_extract(url)
        return sections, self.cap.get("last_good")


# --------------------------------------------------------------------------------------
# Sources: functions (ctx) -> Candidate | str (reason there was nothing) | None
# --------------------------------------------------------------------------------------

def _candidate(ctx: Ctx, text_source: str, sections: Optional[dict], payload: Optional[dict],
               partial: bool = False) -> Optional[Candidate]:
    if not sections:
        return None
    sections = dict(sections)
    if ctx.want == Want.FULL_TEXT and SENTINEL in sections and \
            sections[SENTINEL].startswith("(full text retained"):
        sections.pop(SENTINEL)
    c = Candidate(text_source, sections, partial=partial, payload=payload)
    c.extent, c.extent_basis, c.version, c.text_chars = classify(text_source, None if partial else payload)
    return c


def src_pmc_xml(ctx: Ctx):
    if not ctx.pmcid:
        return "no PMCID"
    ctx.cap.pop("last_good", None)
    xml_text = E.fetch_pmc_full_text(ctx.pmcid)
    if not (xml_text and len(xml_text) > 500):
        return "no PMC XML"
    sections = E.extract_funding_sections_from_pmc_xml(xml_text)
    cand = _candidate(ctx, f"PMC ({ctx.pmcid})", sections, ctx.cap.get("last_good"))
    if cand:
        return cand
    ctx.pmc_xml_no_sections = True           # eFetch sometimes returns metadata-only XML
    return "XML fetched, no acknowledgment section"


def src_pmc_html(ctx: Ctx):
    if not ctx.pmc_xml_no_sections:
        return "skipped: PMC XML not fetched or had sections"
    num = re.sub(r"[^\d]", "", ctx.pmcid)
    url = f"https://pmc.ncbi.nlm.nih.gov/articles/PMC{num}/"
    ctx.cap.pop("last_good", None)
    html = E.try_fetch_html(url)
    if not html:
        return "no page"
    sections = E.extract_funding_sections_from_html(html)
    return _candidate(ctx, f"PMC HTML ({ctx.pmcid})", sections, ctx.cap.get("last_good")) or "page, no acknowledgment section"


def src_pubmed_grants(ctx: Ctx):
    pmid = ctx.pmid_from_resolution()
    if not pmid and ctx.doi:
        pmid = E.search_pubmed(f"{ctx.doi}[doi]")
    if not pmid:
        return "no PMID"
    grant_text = E.fetch_pubmed_grant_metadata(pmid)
    if not grant_text:
        return "no grant metadata"
    return Candidate(f"PubMed grant metadata (PMID:{pmid})", {"PubMed Grants": grant_text}, partial=True,
                     extent=Extent.METADATA_ONLY.value, extent_basis="inferred", version=Version.PUBLISHED.value)


def src_pubmed_linkout(ctx: Ctx):
    pmid = ctx.pmid_from_resolution()
    if not pmid:
        return "no PMID"
    urls = E.fetch_pubmed_linkout_urls(pmid)
    if not urls:
        return "no LinkOut URLs"
    for lo_url in urls:
        sections, payload = ctx.fetch(lo_url)
        cand = _candidate(ctx, f"PubMed LinkOut ({lo_url[:60]})", sections, payload)
        if cand:
            cand.payload = cand.payload and {**cand.payload, "url": lo_url}
            return cand
    return "LinkOut pages had no text"


def src_openalex(ctx: Ctx):
    if ctx.openalex_work is None and (ctx.doi or ctx.id_type == "title"):
        ctx.openalex_work = (E.openalex_lookup(ctx.identifier, ctx.authors, ctx.year)
                             if ctx.id_type == "title" else None)
    if not ctx.openalex_work:
        return "no OpenAlex record"
    oa_url = E.openalex_oa_url(ctx.openalex_work)
    if not oa_url:
        return "no OA URL"
    sections, payload = ctx.fetch(oa_url)
    return _candidate(ctx, f"OpenAlex ({oa_url[:60]})", sections, payload) or ("no text at " + oa_url[:80])


def src_unpaywall(ctx: Ctx):
    if not ctx.doi:
        return "skipped: no DOI"
    oa_url = E.unpaywall_oa_url(ctx.doi)
    if not oa_url:
        return "no OA URL"
    sections, payload = ctx.fetch(oa_url)
    return _candidate(ctx, f"Unpaywall ({oa_url[:60]})", sections, payload) or ("no text at " + oa_url[:80])


def _dspace_url(query: str, by_title: bool) -> Optional[str]:
    try:
        r = E._http_get("https://dspace.mit.edu/server/api/discover/search/objects",
                        params={"query": query[:200], "scope": "", "size": 3}, headers=E.HEADERS, timeout=15)
        if r.status_code != 200:
            return None
        items = (r.json().get("_embedded", {}).get("searchResult", {}).get("_embedded", {}).get("objects", []))
        input_tokens = set(re.sub(r"[^\w\s]", "", query).lower().split())
        for obj in items:
            iobj = obj.get("_embedded", {}).get("indexableObject", {})
            handle = iobj.get("handle", "")
            if not handle:
                continue
            if by_title:
                cand_tokens = set(re.sub(r"[^\w\s]", "", iobj.get("name", "") or "").lower().split())
                if input_tokens and len(input_tokens & cand_tokens) / len(input_tokens) < 0.5:
                    continue
            return f"https://dspace.mit.edu/handle/{handle}"
    except Exception:
        pass
    return None


def src_dspace(ctx: Ctx):
    query = ctx.doi or (ctx.identifier if ctx.id_type == "title" else "")
    if not query:
        return "skipped: no DOI or title"
    url = _dspace_url(query, by_title=(ctx.id_type == "title" and not ctx.doi))
    if not url:
        return "no DSpace record"
    sections, payload = ctx.fetch(url)
    return _candidate(ctx, f"MIT DSpace ({url[:60]})", sections, payload) or "record, no text"


def src_doi_page(ctx: Ctx):
    if not ctx.doi:
        return "skipped: no DOI"
    url = f"https://doi.org/{ctx.doi}"
    sections, payload = ctx.fetch(url)
    return _candidate(ctx, f"DOI page ({url[:60]})", sections, payload) or "page, no text"


def src_publisher_pages(ctx: Ctx):
    if not (ctx.doi and ctx.publisher):
        return "skipped: no DOI or publisher"
    urls = E._publisher_specific_urls(ctx.doi, ctx.publisher)
    if not urls:
        return "no publisher-specific URL"
    for url in urls:
        sections, payload = ctx.fetch(url)
        cand = _candidate(ctx, f"Publisher page ({url[:60]})", sections, payload)
        if cand:
            return cand
    return "publisher pages had no text"


def src_europepmc(ctx: Ctx):
    sections, partial = E.europepmc_sections(doi=ctx.doi or "", title=ctx.title_query, year=ctx.year,
                                             authors=ctx.authors)
    if not sections:
        return "no Europe PMC text"
    if partial:
        return Candidate("Europe PMC grants (partial)", sections, partial=True, extent=Extent.METADATA_ONLY.value,
                         extent_basis="inferred", version=Version.PUBLISHED.value)
    # europepmc_sections goes through the capturing XML extractor, so the payload is the last good one
    return _candidate(ctx, "Europe PMC", sections, ctx.cap.get("last_good"))


def src_semantic_scholar(ctx: Ctx):
    work = E.semantic_scholar_lookup(doi=ctx.doi or "", title=ctx.title_query, year=ctx.year, authors=ctx.authors)
    if not work:
        return "no Semantic Scholar record"
    url = E.semantic_scholar_oa_url(work)
    if not url:
        return "no OA URL"
    sections, payload = ctx.fetch(url)
    return _candidate(ctx, f"Semantic Scholar ({url[:60]})", sections, payload) or ("no text at " + url[:80])


def src_pubmed_abstract(ctx: Ctx):
    pmid = ctx.pmid_from_resolution()
    if not pmid and ctx.doi:
        pmid = E.search_pubmed(f"{ctx.doi}[doi]")
    if not pmid:
        return "no PMID"
    text = E.pubmed_abstract_html_grants(pmid)
    if not text:
        return "no grant support section"
    return Candidate(f"PubMed abstract (PMID:{pmid})", {"PubMed Grant Support": text}, partial=True,
                     extent=Extent.ABSTRACT_ONLY.value, extent_basis="inferred", version=Version.PUBLISHED.value)


def src_web_search(ctx: Ctx):
    if ctx.id_type != "title":
        return "skipped: not a title lookup"
    url = E._web_search_paper_url(ctx.identifier)
    if not url:
        return "no search hit"
    sections, payload = ctx.fetch(url)
    return _candidate(ctx, f"Web ({url[:60]})", sections, payload) or ("no text at " + url[:80])


def src_investigator_site(ctx: Ctx):
    if ctx.id_type != "title":
        return "skipped: not a title lookup"
    pdf_url = E.find_investigator_pdf(ctx.identifier, ctx.authors, known_pub_list_url=ctx.pub_list_url)
    if not pdf_url:
        return "no investigator PDF"
    ctx.cap.pop("last_good", None)
    pdf_bytes = E.fetch_pdf_bytes(pdf_url)
    if not pdf_bytes:
        return "PDF not downloadable"
    sections = E.extract_funding_sections_from_pdf(pdf_bytes)
    return _candidate(ctx, f"Investigator site ({pdf_url[:60]})", sections, ctx.cap.get("last_good")) or "PDF, no text"


def src_preprints(ctx: Ctx):
    if not (ctx.doi or ctx.id_type == "title"):
        return "skipped: no DOI or title"
    url = E.find_preprint_url(ctx.doi or ctx.identifier, ctx.id_type, title=ctx.title_query)
    if not url:
        return "no preprint found"
    sections, payload = ctx.fetch(url)
    server = E._preprint_server_name(url)
    return _candidate(ctx, f"{server} ({url[:60]})", sections, payload) or ("no text at " + url[:80])


# Order matters: it is the priority order (partial sources record a fallback and the search continues).
SOURCES: list[tuple[str, Callable]] = [
    ("PMC XML", src_pmc_xml),
    ("PMC HTML", src_pmc_html),
    ("PubMed grant metadata", src_pubmed_grants),
    ("PubMed LinkOut", src_pubmed_linkout),
    ("OpenAlex", src_openalex),
    ("Unpaywall", src_unpaywall),
    ("MIT DSpace", src_dspace),
    ("DOI page", src_doi_page),
    ("Publisher page", src_publisher_pages),
    ("Europe PMC", src_europepmc),
    ("Semantic Scholar", src_semantic_scholar),
    ("PubMed abstract", src_pubmed_abstract),
    ("Web search", src_web_search),
    ("Investigator site", src_investigator_site),
    ("Preprint servers", src_preprints),
]


# --------------------------------------------------------------------------------------
# Resolution: title -> DOI / PMCID
# --------------------------------------------------------------------------------------

def _timed(ctx: Ctx, name: str, fn: Callable, *a):
    t0 = time.monotonic()
    out, outcome, detail = None, "hit", ""
    try:
        out = fn(*a)
    except requests.exceptions.Timeout as exc:
        outcome, detail = "timeout", str(exc)[:120]
    except Exception as exc:
        outcome, detail = "error", f"{type(exc).__name__}: {exc}"[:160]
    return out, outcome, detail, int((time.monotonic() - t0) * 1000)


def resolve(ctx: Ctx) -> None:
    """Steps 1-2 of the original pipeline; fills ctx.doi / pmcid / resolved_id / title."""
    def log(name, outcome, ms, detail=""):
        ctx.attempts.append(Attempt(f"resolve: {name}", outcome, ms=ms, detail=detail))

    if ctx.id_type == "doi":
        m = E.DOI_RE.search(ctx.identifier)
        ctx.doi = m.group(0) if m else ctx.identifier
        ctx.resolved_id = ctx.doi
    elif ctx.id_type == "title":
        cr, oc, det, ms = _timed(ctx, "crossref", E.title_to_doi, ctx.identifier, ctx.authors, ctx.year)
        if cr:
            ctx.doi, ctx.title = cr
            ctx.resolved_id = ctx.doi
            ctx.verified_by = "crossref"
            log("crossref", "hit", ms, ctx.doi)
        else:
            log("crossref", oc if oc != "hit" else "no_candidate", ms, det)
        if not ctx.doi:
            work, oc, det, ms = _timed(ctx, "openalex", E.openalex_lookup, ctx.identifier, ctx.authors, ctx.year)
            ctx.openalex_work = work
            if work:
                raw = work.get("doi", "") or ""
                m = E.DOI_RE.search(raw)
                ctx.doi = m.group(0) if m else None
                if ctx.doi:
                    ctx.resolved_id = ctx.doi
                    ctx.verified_by = "openalex"
                if not ctx.title:
                    ctx.title = work.get("title", "")
                log("openalex", "hit", ms, ctx.doi or "record without DOI")
            else:
                log("openalex", oc if oc != "hit" else "no_candidate", ms, det)

    if ctx.id_type == "pmcid":
        ctx.pmcid = ctx.identifier.strip().upper()
        ctx.resolved_id = ctx.pmcid
    elif ctx.id_type == "pmid":
        ctx.resolved_id = ctx.identifier.strip()
        ctx.pmcid, oc, det, ms = _timed(ctx, "pmid->pmcid", E.pmid_to_pmcid, ctx.identifier.strip())
        log("pmid->pmcid", "hit" if ctx.pmcid else "no_candidate", ms, det)
    elif ctx.doi:
        ctx.pmcid, oc, det, ms = _timed(ctx, "doi->pmcid", E.doi_to_pmcid, ctx.doi)
        log("doi->pmcid", "hit" if ctx.pmcid else "no_candidate", ms, det)
        if not ctx.pmcid:
            pmid, oc, det, ms = _timed(ctx, "pubmed doi search", E.search_pubmed, f"{ctx.doi}[doi]")
            if pmid:
                if not ctx.resolved_id:
                    ctx.resolved_id = f"PMID:{pmid}"
                ctx.pmcid = E.pmid_to_pmcid(pmid)
            log("pubmed doi search", "hit" if pmid else "no_candidate", ms, det)

    if not ctx.pmcid and ctx.id_type == "title":
        pmid, oc, det, ms = _timed(ctx, "pubmed title", E.search_pubmed_verified, ctx.identifier, ctx.year, ctx.authors)
        if pmid:
            if not ctx.resolved_id:
                ctx.resolved_id = f"PMID:{pmid}"
            ctx.pmcid = E.pmid_to_pmcid(pmid)
            ctx.verified_by = ctx.verified_by or "pubmed"
        log("pubmed title", "hit" if pmid else "no_candidate", ms, det)


# --------------------------------------------------------------------------------------
# The run
# --------------------------------------------------------------------------------------

def _satisfied(ctx: Ctx, cand: Candidate) -> bool:
    if cand.partial:
        return False
    if ctx.want == Want.FULL_TEXT:
        return cand.extent == Extent.FULL_TEXT.value
    return bool(cand.sections)               # "acknowledgments": any real section


def best_candidate(ctx: Ctx) -> Optional[Candidate]:
    full = [(i, c) for i, c in enumerate(ctx.candidates) if not c.partial]
    if full:
        return min(full, key=lambda ic: (_EXTENT_ORDER.get(ic[1].extent, 5), E._source_rank(ic[1].text_source), ic[0]))[1]
    partial = [c for c in ctx.candidates if c.partial]
    return partial[0] if partial else None   # first-come, as in the original fallback logic


def run_pipeline(identifier: str, authors: str = "", pub_list_url: str = "", publisher: str = "",
                 year=None, want: Want = Want.ACKNOWLEDGMENTS) -> Ctx:
    """Run resolution and the sources for one identifier; returns the Ctx (candidates + attempts)."""
    ctx = Ctx(identifier, authors, pub_list_url, publisher, year, want)
    owns_capture = getattr(E._tls, "capture", None) is None
    if owns_capture:
        E._tls.capture = {}
    try:
        ctx.cap["want_full_text"] = want == Want.FULL_TEXT
        resolve(ctx)
        if want != Want.IDENTIFY:
            _run_sources(ctx)
    finally:
        ctx.timed_out = bool(ctx.cap.get("timed_out"))
        ctx.hosts = sorted(ctx.cap.get("hosts", {}))
        if owns_capture:
            E._tls.capture = None
    return ctx


def _run_sources(ctx: Ctx) -> None:
    for name, fn in SOURCES:
        out, oc, det, ms = _timed(ctx, name, fn, ctx)
        url = ""
        if isinstance(out, Candidate):
            ctx.candidates.append(out)
            url = (out.payload or {}).get("url", "") if out.payload else ""
            if out.partial:
                oc = "partial"
            elif _satisfied(ctx, out):
                oc = "hit"
            else:
                oc = "kept"
            det = out.extent
        elif oc == "hit":                      # a string reason, or None
            if isinstance(out, str) and out.startswith("skipped"):
                oc, det = "skipped", out[len("skipped: "):]
            else:
                oc, det = ("no_candidate" if (isinstance(out, str) and out.startswith("no ")) else "no_text"), (out or "")
        ctx.attempts.append(Attempt(name, oc, url, ms, det))
        if isinstance(out, Candidate) and _satisfied(ctx, out):
            ctx.satisfied = True
            break


# --------------------------------------------------------------------------------------
# Open-access PDF (for save_pdf when the text itself came from XML / HTML)
# --------------------------------------------------------------------------------------

def _pdf_matches_title(pdf_bytes: bytes, title: str) -> bool:
    """The PDF's first two pages must contain most of the matched title's words (guards against saving another paper)."""
    toks = {t for t in re.sub(r"[^\w\s]", "", (title or "").lower()).split() if len(t) > 3}
    if not toks:
        return True
    try:
        import fitz
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        text = " ".join(doc[i].get_text() for i in range(min(2, len(doc)))).lower()
    except Exception:
        return False
    words = set(re.sub(r"[^\w\s]", "", text).split())
    return len(toks & words) / len(toks) >= 0.6


def fetch_oa_pdf(ctx: Ctx, title: str) -> tuple[Optional[dict], Attempt]:
    """Find an open-access PDF for the paper: Unpaywall, then OpenAlex, then Semantic Scholar.
    Returns ({"kind": "pdf", "payload": bytes, "url": url} | None, the Attempt to log)."""
    t0 = time.monotonic()
    urls: list[str] = []

    def add(u):
        if u and u not in urls:
            urls.append(u)
    try:
        if ctx.pmcid:          # PMC's own PDF links sit behind a browser check; Europe PMC serves the same PDF directly
            add(f"https://europepmc.org/backend/ptpmcrender.fcgi?accid={ctx.pmcid}&blobtype=pdf")
        if ctx.doi:
            add(E.unpaywall_oa_url(ctx.doi))
        work = ctx.openalex_work
        if work is None and title:
            work = E.openalex_lookup(E._normalize_title(title), ctx.authors, ctx.year)
        if work:
            for loc in (work.get("best_oa_location") or {}, work.get("primary_location") or {}):
                add(loc.get("pdf_url"))
            add(E.openalex_oa_url(work))
        if not urls:
            ss = E.semantic_scholar_lookup(doi=ctx.doi or "", title=title, year=ctx.year, authors=ctx.authors)
            if ss:
                add(E.semantic_scholar_oa_url(ss))
        for url in urls:
            data = E.fetch_pdf_bytes(url)
            if not data or data[:5] != b"%PDF-" or not _pdf_matches_title(data, title):
                continue
            return ({"kind": "pdf", "payload": data, "url": url},
                    Attempt("OA PDF", "hit", url, int((time.monotonic() - t0) * 1000),
                            "validated: PDF header + title words"))
        outcome, detail = (("no_candidate", "no open-access PDF URL") if not urls
                           else ("no_text", f"{len(urls)} URL(s), none a matching PDF"))
    except requests.exceptions.Timeout as exc:
        outcome, detail = "timeout", str(exc)[:120]
    except Exception as exc:
        outcome, detail = "error", f"{type(exc).__name__}: {exc}"[:160]
    return None, Attempt("OA PDF", outcome, urls[0] if urls else "", int((time.monotonic() - t0) * 1000), detail)


# --------------------------------------------------------------------------------------
# Publisher PDF (for save_pdf + publisher_pdf when no open-access PDF was found): uses whatever
# access the network gives (e.g. an institutional subscription). Logged as "Publisher PDF", never as open access.
# --------------------------------------------------------------------------------------

# Publisher PDF addresses that can be built from the DOI alone (DOI prefix -> URL template).
_PUBLISHER_PDF_PATTERNS = {
    "10.1038/": "https://www.nature.com/articles/{suffix}.pdf",
    "10.1007/": "https://link.springer.com/content/pdf/{doi}.pdf",
    "10.1177/": "https://journals.sagepub.com/doi/pdf/{doi}",
    "10.1080/": "https://www.tandfonline.com/doi/pdf/{doi}",
    "10.1111/": "https://onlinelibrary.wiley.com/doi/pdfdirect/{doi}",
    "10.1002/": "https://onlinelibrary.wiley.com/doi/pdfdirect/{doi}",
    "10.1073/": "https://www.pnas.org/doi/pdf/{doi}",
    "10.1126/": "https://www.science.org/doi/pdf/{doi}",
    "10.1146/": "https://www.annualreviews.org/doi/pdf/{doi}",
    "10.1098/": "https://royalsocietypublishing.org/doi/pdf/{doi}",
    "10.1162/": "https://direct.mit.edu/action/showPdf?doi={doi}",
}


def _pdf_links_from_page(html: str, base_url: str) -> list[str]:
    """PDF links a landing page declares: <meta name="citation_pdf_url">, then <link type="application/pdf">."""
    from urllib.parse import urljoin
    soup = BeautifulSoup(html, "html.parser")
    links = []
    for meta in soup.find_all("meta"):
        if (meta.get("name") or meta.get("property") or "").lower() == "citation_pdf_url" and meta.get("content"):
            links.append(urljoin(base_url, meta["content"].strip()))
    for link in soup.find_all("link", href=True):
        if (link.get("type") or "").lower() == "application/pdf":
            links.append(urljoin(base_url, link["href"].strip()))
    return links


def publisher_pdf_urls(doi: str) -> list[str]:
    """Candidate publisher PDF URLs for a DOI: those its landing page declares, then the DOI-prefix pattern."""
    urls: list[str] = []
    if not doi:
        return urls
    from urllib.parse import urljoin
    try:
        url = f"https://doi.org/{doi}"
        for _hop in range(2):          # one <meta http-equiv="refresh"> hop (e.g. Elsevier's linkinghub page)
            r = E._http_get(url, headers=E.HEADERS, timeout=25, allow_redirects=True)
            if r.status_code != 200 or "html" not in r.headers.get("content-type", ""):
                break
            found = _pdf_links_from_page(r.text, r.url)
            urls += found
            m = E._META_REFRESH_RE.search(r.text) if not found and len(r.text) < 6000 else None
            if not m:
                break
            url = urljoin(r.url, m.group(1))
    except requests.exceptions.Timeout:
        raise
    except Exception:
        pass
    suffix = doi.split("/", 1)[-1]
    for prefix, template in _PUBLISHER_PDF_PATTERNS.items():
        if doi.lower().startswith(prefix):
            urls.append(template.format(doi=doi, suffix=suffix))
    if doi.lower().startswith("10.1016/"):              # Elsevier: the PDF address is keyed by PII, not the DOI
        pii = E._crossref_pii(doi)
        if pii:
            urls.append(f"https://www.sciencedirect.com/science/article/pii/{pii}/pdfft?download=true")
    seen, out = set(), []
    for u in urls:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def fetch_publisher_pdf(ctx: Ctx, title: str) -> tuple[Optional[dict], Attempt]:
    """Download the publisher's PDF (through the network's subscription access, and the EZproxy if one is set).
    Returns ({"kind": "pdf", "payload": bytes, "url": url} | None, the Attempt to log)."""
    t0 = time.monotonic()
    ms = lambda: int((time.monotonic() - t0) * 1000)
    if not ctx.doi:
        return None, Attempt("Publisher PDF", "skipped", "", 0, "no DOI")
    try:
        urls = publisher_pdf_urls(ctx.doi)
        if not urls:
            return None, Attempt("Publisher PDF", "no_candidate", "", ms(), "no PDF link on the DOI landing page")
        for url in urls:
            data = E.fetch_pdf_bytes(url)
            if not data or data[:5] != b"%PDF-" or not _pdf_matches_title(data, title):
                continue
            return ({"kind": "pdf", "payload": data, "url": url},
                    Attempt("Publisher PDF", "hit", url, ms(), "validated: PDF header + title words"))
        return None, Attempt("Publisher PDF", "no_text", urls[0], ms(),
                             f"{len(urls)} URL(s), none a matching PDF (no access, or the publisher blocks downloads)")
    except requests.exceptions.Timeout as exc:
        return None, Attempt("Publisher PDF", "timeout", "", ms(), str(exc)[:120])
    except Exception as exc:
        return None, Attempt("Publisher PDF", "error", "", ms(), f"{type(exc).__name__}: {exc}"[:160])


def to_legacy_result(ctx: Ctx, identifier: str):
    """Rebuild the original PaperResult from a Ctx (used by the funding CLI and the equivalence tests)."""
    res = E.PaperResult(identifier=identifier)
    res.resolved_id, res.doi, res.title = ctx.resolved_id, ctx.doi or "", ctx.title
    best = best_candidate(ctx)
    if best:
        res.text_source = best.text_source
        res.funding_sections_found = list(best.sections.keys())
        # The original stored PubMed grant / abstract fallbacks as bare text (no "[section]" header).
        if best.text_source.startswith(("PubMed grant metadata", "PubMed abstract")):
            res.funding_text = "\n\n".join(best.sections.values())
        else:
            res.funding_text = sections_text(best.sections)
    else:
        res.text_source = "not found"
    return res


def resolve_and_fetch_compat(identifier: str, authors: str = "", pub_list_url: str = "", publisher: str = "",
                             year=None):
    """Drop-in replacement for the original resolve_and_fetch (want="acknowledgments")."""
    ctx = run_pipeline(identifier, authors, pub_list_url, publisher, year, Want.ACKNOWLEDGMENTS)
    return to_legacy_result(ctx, identifier)
