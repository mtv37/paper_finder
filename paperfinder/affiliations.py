"""Author affiliations: who wrote the paper and where they were, from three sources.

* OpenAlex (`raw_affiliation_strings` + matched institutions), up to 50 DOIs per request.
* The DOI landing page: the `citation_author` / `citation_author_institution` meta tags that most publishers
  (Nature, PLOS, Frontiers, eLife, MDPI, Wiley, ...) put in the page head for indexers. This is the publisher's own
  list, so it catches the second and third affiliations that OpenAlex sometimes drops.
* Crossref `author[].affiliation`, only when the other two gave nothing.

The sources are merged per author (matched by folded surname + first initial). Each author record is
`{"name", "affiliations": [str], "institutions": [str], "sources": [str]}`.

Affiliation checks work like keyword checks: `{name: [regex, ...]}`, tested against each affiliation string on
its own (so "Brain and Cognitive Sciences" at one university and "MIT" in another affiliation do not combine).
The result per check is `{"hit": 1 | 0 | None, "quote": "Author (matching affiliation); ..."}`, with None when no
source gave any affiliation text (cannot tell).
"""
from __future__ import annotations

import html as _html
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Iterable, Optional

from . import _engine as E
from .models import _fold

OPENALEX_BATCH = 50


# ---------------------------------------------------------------------------
# Presets
# ---------------------------------------------------------------------------
_MIT = r"(?:Massachusetts\s+Institute\s+of\s+Technology|\bMIT\b)"

AFFILIATION_PRESETS: dict[str, dict[str, list[str]]] = {
    # MIT Department of Brain and Cognitive Sciences, and the two institutes housed with it. The department name
    # alone is not enough (Rochester has a Department of Brain and Cognitive Sciences), so MIT must be in the same
    # affiliation string. "McGovern Medical School" (Houston) and Feinstein's "Picower Institute for Medical
    # Research" are not matched.
    "mit_bcs": {
        "MIT_BCS_dept": [rf"(?=.*Brain\s+(?:and|&)\s+Cognitive\s+Sciences?)(?=.*{_MIT})"],
        "MIT_McGovern": [r"McGovern\s+Institute"],
        "MIT_Picower": [r"Picower\s+Institute\s+for\s+Learning"],
        "MIT_any": [_MIT],
    },
}


# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------
def _norm_doi(doi: str) -> str:
    doi = re.sub(r"^https?://(dx\.)?doi\.org/", "", (doi or "").strip(), flags=re.I)
    m = E.DOI_RE.search(doi) if doi else None
    return (m.group(0) if m else doi).rstrip(".").lower()


def _author(name: str, affs: Iterable[str] = (), insts: Iterable[str] = (), source: str = "") -> dict:
    return {"name": (name or "").strip(),
            "affiliations": [a.strip() for a in affs if a and a.strip()],
            "institutions": [i.strip() for i in insts if i and i.strip()],
            "sources": [source] if source else []}


def openalex_affiliations(dois: list[str]) -> dict[str, dict]:
    """{doi (lower case): {"title", "authors": [author records]}} for the DOIs OpenAlex knows. Batched."""
    out: dict[str, dict] = {}
    dois = list(dict.fromkeys(_norm_doi(d) for d in dois if d))
    for i in range(0, len(dois), OPENALEX_BATCH):
        batch = dois[i:i + OPENALEX_BATCH]
        try:
            r = E._http_get(E.OPENALEX_API,
                            params={"filter": "doi:" + "|".join(batch), "per-page": OPENALEX_BATCH,
                                    "select": "doi,title,authorships,publication_year,biblio,primary_location",
                                    **({"mailto": E.CONTACT_EMAIL} if E.CONTACT_EMAIL else {})},
                            headers=E.HEADERS, timeout=30)
            r.raise_for_status()
            results = r.json().get("results") or []
        except Exception:
            continue
        for w in results:
            d = _norm_doi(w.get("doi") or "")
            src = ((w.get("primary_location") or {}).get("source") or {})
            bib = w.get("biblio") or {}
            out[d] = {"title": w.get("title") or "",
                      "biblio": {"authors": [(a.get("author") or {}).get("display_name") or a.get("raw_author_name", "")
                                             for a in w.get("authorships") or []],
                                 "year": w.get("publication_year") or "", "title": w.get("title") or "",
                                 "journal": src.get("display_name") or "", "volume": bib.get("volume") or "",
                                 "issue": bib.get("issue") or "", "first_page": bib.get("first_page") or "",
                                 "last_page": bib.get("last_page") or ""},
                      "authors": [_author((a.get("author") or {}).get("display_name") or a.get("raw_author_name", ""),
                                          a.get("raw_affiliation_strings") or [],
                                          [x.get("display_name", "") for x in a.get("institutions") or []],
                                          "openalex")
                                  for a in w.get("authorships") or []]}
    return out


_META_RE = re.compile(r"<meta\b[^>]*>", re.I)
_ATTR_RE = re.compile(r"""(\w[\w:-]*)\s*=\s*(?:"([^"]*)"|'([^']*)')""")


def landing_page_affiliations(page_html: str) -> list[dict]:
    """Authors and affiliations from the page's citation_author / citation_author_institution meta tags (in page
    order: each institution tag belongs to the author tag before it)."""
    authors: list[dict] = []
    for tag in _META_RE.findall(page_html or ""):
        attrs = {m.group(1).lower(): (m.group(2) if m.group(2) is not None else m.group(3))
                 for m in _ATTR_RE.finditer(tag)}
        name = (attrs.get("name") or attrs.get("property") or "").lower()
        val = _html.unescape(attrs.get("content") or "").strip()
        if not val:
            continue
        if name == "citation_author":
            authors.append(_author(val, source="landing_page"))
        elif name in ("citation_author_institution", "citation_author_affiliation") and authors:
            if val not in authors[-1]["affiliations"]:
                authors[-1]["affiliations"].append(val)
    return authors


def fetch_landing_page_affiliations(doi: str) -> list[dict]:
    page = E.try_fetch_html("https://doi.org/" + _norm_doi(doi))
    return landing_page_affiliations(page) if page else []


def crossref_affiliations(doi: str) -> list[dict]:
    try:
        r = E._http_get(f"{E.CROSSREF_API}/{_norm_doi(doi)}", headers=E.HEADERS, timeout=20)
        r.raise_for_status()
        msg = r.json().get("message") or {}
    except Exception:
        return []
    return [_author(" ".join(x for x in (a.get("given"), a.get("family")) if x) or a.get("name", ""),
                    [f.get("name", "") for f in a.get("affiliation") or []], source="crossref")
            for a in msg.get("author") or []]


# ---------------------------------------------------------------------------
# Merging and checks
# ---------------------------------------------------------------------------
def _name_key(name: str) -> str:
    """Folded surname + first initial; handles "Given Surname" and "Surname, Given"."""
    name = (name or "").strip()
    if "," in name:
        sur, _, given = name.partition(",")
    else:
        parts = name.split()
        sur, given = (parts[-1], " ".join(parts[:-1])) if parts else ("", "")
    sur, given = _fold(sur).replace(" ", ""), _fold(given).strip()
    return f"{sur}|{given[:1]}"


def merge_authors(*lists: list[dict]) -> list[dict]:
    """Union of author lists. The first list that has authors sets the order and names; later lists add
    affiliations to the matching author, and authors that match nobody are appended."""
    merged: list[dict] = []
    index: dict[str, dict] = {}
    for lst in lists:
        for a in lst or []:
            k = _name_key(a["name"])
            cur = index.get(k)
            if cur is None:
                cur = {"name": a["name"], "affiliations": [], "institutions": [], "sources": []}
                merged.append(cur)
                if k != "|":
                    index[k] = cur
            for field in ("affiliations", "institutions", "sources"):
                seen = {_fold(x).strip() for x in cur[field]}
                for x in a.get(field) or []:
                    if _fold(x).strip() not in seen:
                        cur[field].append(x)
                        seen.add(_fold(x).strip())
    return merged


def has_affiliation_data(authors: list[dict]) -> bool:
    return any(a.get("affiliations") or a.get("institutions") for a in authors or [])


def check_affiliations(authors: list[dict], checks: dict[str, list[str]]) -> dict[str, dict]:
    """{name: {"hit": 1 | 0 | None, "quote": "Author (affiliation); ..."}}. Each pattern is tested against each
    affiliation string (and each matched institution name) on its own. hit is None when there is no affiliation data."""
    known = has_affiliation_data(authors)
    out = {}
    for cname, patterns in checks.items():
        rx = [re.compile(p, re.I) for p in patterns]
        quotes = []
        for a in authors or []:
            texts = list(a.get("affiliations") or []) + list(a.get("institutions") or [])
            hit = next((t for t in texts if any(r.search(t) for r in rx)), None)
            if hit:
                quotes.append(f"{a['name']} ({hit})")
        out[cname] = {"hit": 1 if quotes else (0 if known else None), "quote": "; ".join(quotes)}
    return out


_PARTICLES = {"van", "von", "der", "den", "de", "del", "della", "di", "da", "dos", "du", "le", "la", "ter", "ten", "bin", "al"}


def _apa_name(name: str) -> str:
    """'Edward S. Boyden' / 'Boyden, Edward S.' -> 'Boyden, E. S.'; 'Mary-Ann van der Berg' -> 'van der Berg, M.-A.'"""
    name = " ".join((name or "").split())
    if "," in name:
        sur, _, given = name.partition(",")
    else:
        parts = name.split(" ")
        i = len(parts) - 1
        while i > 1 and parts[i - 1].lower() in _PARTICLES:     # keep "van der" with the surname
            i -= 1
        sur, given = " ".join(parts[i:]), " ".join(parts[:i])
    initials = " ".join("-".join(p[0] + "." for p in g.split("-") if p and p[0].isalpha())
                        for g in given.replace(".", ". ").split())
    initials = " ".join(x for x in initials.split() if x)
    return f"{sur.strip()}, {initials}" if initials else sur.strip()


def format_citation(biblio: dict, doi: str = "", authors: Optional[list[str]] = None) -> str:
    """APA-style citation: 'Surname, A. B., ... & Last, C. (2026). Title. Journal, 12(3), 45-67. https://doi.org/...'
    More than 20 authors: the first 19, '...', then the last (APA 7)."""
    biblio = biblio or {}
    names = [_apa_name(n) for n in (biblio.get("authors") or authors or []) if n]
    if len(names) > 20:
        who = ", ".join(names[:19]) + ", ... " + names[-1]
    elif len(names) > 1:
        who = ", ".join(names[:-1]) + ", & " + names[-1]
    else:
        who = names[0] if names else ""
    title = re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", "", biblio.get("title") or ""))).strip().rstrip(".")
    parts = [p for p in (who, f"({biblio['year']})." if biblio.get("year") else "(n.d.).", title + "." if title else "")
             if p]
    venue = biblio.get("journal") or ""
    if venue:
        if biblio.get("volume"):
            venue += f", {biblio['volume']}" + (f"({biblio['issue']})" if biblio.get("issue") else "")
        fp, lp = biblio.get("first_page") or "", biblio.get("last_page") or ""
        if fp:
            venue += f", {fp}" + (f"\u2013{lp}" if lp and lp != fp else "")
        parts.append(venue + ".")
    if doi:
        parts.append("https://doi.org/" + _norm_doi(doi))
    return " ".join(parts)


def summarize(authors: list[dict], width: int = 32000) -> str:
    """One line per author: 'Name: aff1 || aff2' (for flat CSV/xlsx output)."""
    lines = [f"{a['name']}: " + " || ".join(a.get("affiliations") or a.get("institutions") or ["(none listed)"])
             for a in authors or []]
    return "\n".join(lines)[:width]


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------
SOURCES = ("openalex", "landing_page", "crossref")


def get_affiliations(doi: str, sources: Iterable[str] = SOURCES, openalex_record: Optional[dict] = None) -> dict:
    """Affiliations for one DOI: {"doi", "title", "authors", "sources_used", "sources_tried"}.

    OpenAlex and the landing page are both used and merged (the landing page fills affiliations OpenAlex dropped);
    Crossref is asked only when neither gave any affiliation text. Pass `openalex_record` (from
    openalex_affiliations) to skip the per-paper OpenAlex request."""
    doi = _norm_doi(doi)
    sources = tuple(sources)
    lists, used, tried, title, biblio = [], [], [], "", {}
    if "openalex" in sources:
        tried.append("openalex")
        rec = openalex_record if openalex_record is not None else openalex_affiliations([doi]).get(doi)
        if rec:
            title, biblio = rec.get("title") or "", rec.get("biblio") or {}
            lists.append(rec["authors"])
            if has_affiliation_data(rec["authors"]):
                used.append("openalex")
    if "landing_page" in sources:
        tried.append("landing_page")
        lp = fetch_landing_page_affiliations(doi)
        if lp:
            lists.append(lp)
            if has_affiliation_data(lp):
                used.append("landing_page")
    if "crossref" in sources and not used:
        tried.append("crossref")
        cr = crossref_affiliations(doi)
        if cr:
            lists.append(cr)
            if has_affiliation_data(cr):
                used.append("crossref")
    return {"doi": doi, "title": title, "biblio": biblio, "authors": merge_authors(*lists),
            "sources_used": used, "sources_tried": tried}


def get_affiliations_many(dois: list[str], sources: Iterable[str] = SOURCES, workers: int = 4,
                          on_result: Optional[Callable[[dict], None]] = None) -> dict[str, dict]:
    """get_affiliations for many DOIs: OpenAlex in batches of 50 first, then the per-paper sources in parallel.
    Returns {doi (lower case): result}."""
    sources = tuple(sources)
    dois = list(dict.fromkeys(_norm_doi(d) for d in dois if d))
    oa = openalex_affiliations(dois) if "openalex" in sources else {}
    rest = tuple(s for s in sources if s != "openalex")

    def one(d):
        res = get_affiliations(d, rest, None)
        if "openalex" in sources:
            rec = oa.get(d)
            res["sources_tried"].insert(0, "openalex")
            if rec:
                res["title"] = res["title"] or rec.get("title") or ""
                res["biblio"] = res["biblio"] or rec.get("biblio") or {}
                res["authors"] = merge_authors(rec["authors"], res["authors"])
                if has_affiliation_data(rec["authors"]):
                    res["sources_used"].insert(0, "openalex")
        return res

    out: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        for res in ex.map(one, dois):
            out[res["doi"]] = res
            if on_result:
                on_result(res)
    return out
