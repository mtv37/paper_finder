"""Replay scripted scenarios through the ORIGINAL resolve_and_fetch and the new pipeline (want='acknowledgments'):
results AND the exact sequence of lookups/fetches must match. Offline: every network function is faked."""
import itertools, random, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import requests
from paperfinder import _engine as E, pipeline as P

HERE = Path(__file__).resolve().parent
ORACLE_SRC = (HERE / "legacy_resolve_and_fetch.txt").read_text()

ACK_HTML = "<html><body><h2>Acknowledgments</h2><p>We thank the Simons Foundation for support. %s</p></body></html>"
NOACK_HTML = "<html><body><h1>Title</h1><p>Abstract only. %s</p></body></html>"
ACK_XML = "<article><body><p>%s</p></body><back><ack><title>Acknowledgments</title><p>Funded by the Simons Foundation.</p></ack></back></article>" % ("text " * 200)
NOACK_XML = "<article><body><p>%s</p></body></article>" % ("text " * 200)

SOURCE_KEYS = ["pmc_xml", "pmc_html", "linkout", "openalex", "unpaywall", "dspace", "doi_page", "publisher",
               "epmc", "s2", "web", "investigator", "preprint"]


def make_pdf(text):
    import fitz
    d = fitz.open(); p = d.new_page(); p.insert_text((72, 72), "Acknowledgments")
    p.insert_text((72, 100), text); return d.tobytes()


class World:
    """Which sources 'have' acknowledgment text, plus partial data. Records every call in `log`."""

    def __init__(self, has, partial=(), id_known=("doi", "pmcid", "pmid"), publisher="Elsevier"):
        self.has, self.partial, self.log, self.known, self.publisher = set(has), set(partial), [], set(id_known), publisher

    def install(self):
        w, log = self, self.log

        def rec(name, ret):
            def f(*a, **k):
                log.append((name, tuple(str(x)[:60] for x in a if not isinstance(x, dict))))
                return ret(*a, **k) if callable(ret) else ret
            return f
        S = {}
        S["_crossref_pii"] = lambda *a, **k: None   # offline: no real Crossref call
        self._saved0 = {"_crossref_pii": E._crossref_pii}
        E._crossref_pii = S["_crossref_pii"]
        S["title_to_doi"] = rec("title_to_doi", ("10.1234/abc", "The Matched Title") if "doi" in w.known else None)
        S["openalex_lookup"] = rec("openalex_lookup", {"doi": "https://doi.org/10.1234/abc", "title": "T",
                                   "best_oa_location": {"pdf_url": "https://oa.example/p.pdf"}} if "openalex" in w.has or "oa_work" in w.known else None)
        S["doi_to_pmcid"] = rec("doi_to_pmcid", "PMC1" if "pmcid" in w.known else None)
        S["pmid_to_pmcid"] = rec("pmid_to_pmcid", "PMC1" if "pmcid" in w.known else None)
        S["search_pubmed"] = rec("search_pubmed", "999" if "pmid" in w.known else None)
        S["search_pubmed_verified"] = rec("search_pubmed_verified", "999" if "pmid" in w.known else None)
        S["fetch_pmc_full_text"] = rec("fetch_pmc_full_text",
                                      (ACK_XML if "pmc_xml" in w.has else NOACK_XML) if ("pmc_xml" in w.has or "pmc_xml_empty" in w.has) else None)
        S["fetch_pubmed_grant_metadata"] = rec("fetch_pubmed_grant_metadata", "NIH R01 123" if "grants" in w.partial else None)
        S["fetch_pubmed_linkout_urls"] = rec("fetch_pubmed_linkout_urls", ["https://linkout.example/a"] if "linkout" in w.has or "linkout_empty" in w.has else [])
        S["unpaywall_oa_url"] = rec("unpaywall_oa_url", "https://unpaywall.example/p.html" if "unpaywall" in w.has or "unpaywall_empty" in w.has else None)
        S["_web_search_paper_url"] = rec("_web_search_paper_url", "https://web.example/p" if "web" in w.has else None)
        S["find_investigator_pdf"] = rec("find_investigator_pdf", "https://lab.example/p.pdf" if "investigator" in w.has else None)
        S["find_preprint_url"] = rec("find_preprint_url", "https://www.biorxiv.org/content/10.1101/x" if "preprint" in w.has else None)
        S["europepmc_sections"] = rec("europepmc_sections", ({"Acknowledgments": "Simons Foundation"}, False) if "epmc" in w.has else
                                      ({"Funding": "grant 1"}, True) if "epmc_partial" in w.partial else ({}, False))
        S["semantic_scholar_lookup"] = rec("semantic_scholar_lookup", {"x": 1} if "s2" in w.has else None)
        S["semantic_scholar_oa_url"] = rec("semantic_scholar_oa_url", "https://s2.example/p.pdf")
        S["pubmed_abstract_html_grants"] = rec("pubmed_abstract_html_grants", "Grant support: NIH" if "abstract" in w.partial else None)

        pages = {
            "https://pmc.ncbi.nlm.nih.gov/articles/PMC1/": ACK_HTML % "pmc" if "pmc_html" in w.has else None,
            "https://linkout.example/a": ACK_HTML % "lo" if "linkout" in w.has else NOACK_HTML % "lo",
            "https://oa.example/p.pdf": None, "https://unpaywall.example/p.html": ACK_HTML % "uw" if "unpaywall" in w.has else NOACK_HTML % "uw",
            "https://doi.org/10.1234/abc": ACK_HTML % "doi" if "doi_page" in w.has else NOACK_HTML % "doi",
            "https://dspace.mit.edu/handle/1721/1": ACK_HTML % "ds" if "dspace" in w.has else NOACK_HTML % "ds",
            "https://web.example/p": ACK_HTML % "web",
            "https://www.biorxiv.org/content/10.1101/x": ACK_HTML % "bx",
        }
        for u in E._publisher_specific_urls("10.1234/abc", w.publisher):
            pages[u] = ACK_HTML % "pub" if "publisher" in w.has else NOACK_HTML % "pub"
        pdfs = {"https://oa.example/p.pdf": make_pdf("We thank the Simons Foundation. openalex") if "openalex" in w.has else None,
                "https://lab.example/p.pdf": make_pdf("We thank the Simons Foundation. lab"),
                "https://s2.example/p.pdf": make_pdf("We thank the Simons Foundation. s2")}

        def try_fetch_html(url, *a, **k):
            log.append(("try_fetch_html", (url[:70],)))
            return pages.get(url)
        def fetch_pdf_bytes(url, *a, **k):
            log.append(("fetch_pdf_bytes", (url[:70],)))
            return pdfs.get(url)
        def http_get(url, **k):
            log.append(("http_get", (url[:70],)))
            class R:
                status_code = 200
                def json(s): return ({"_embedded": {"searchResult": {"_embedded": {"objects": [
                    {"_embedded": {"indexableObject": {"handle": "1721/1", "name": "The Matched Title"}}}]}}}} if "dspace" in w.has or "dspace_empty" in w.has else {})
            return R()
        S["try_fetch_html"] = E._remember_url(try_fetch_html)
        S["fetch_pdf_bytes"] = E._remember_url(fetch_pdf_bytes)
        S["_http_get"] = E._logging_http(http_get)
        self._saved = {k: getattr(E, k) for k in S}
        for k, v in S.items():
            setattr(E, k, v)

    def uninstall(self):
        for k, v in self._saved.items():
            setattr(E, k, v)


def run_both(world, identifier, publisher=None, authors="Doe, J", year=2020):
    ns = {}
    out = []
    for which in ("legacy", "new"):
        world.log.clear()
        world.install()
        try:
            E._tls.capture = None
            if which == "legacy":
                ns = dict(vars(E)); exec(ORACLE_SRC, ns)
                res = ns["legacy_resolve_and_fetch"](identifier, authors=authors, publisher=publisher or world.publisher, year=year)
            else:
                res = P.resolve_and_fetch_compat(identifier, authors=authors, publisher=publisher or world.publisher, year=year)
        finally:
            world.uninstall()
        out.append((res, list(world.log)))
    return out


def compare(world, identifier, label):
    (a, la), (b, lb) = run_both(world, identifier)
    fa = (a.text_source, a.funding_text, a.funding_sections_found, a.resolved_id, a.doi, a.title)
    fb = (b.text_source, b.funding_text, b.funding_sections_found, b.resolved_id, b.doi, b.title)
    assert fa == fb, f"{label}: RESULT differs\nlegacy={fa}\nnew   ={fb}"
    assert la == lb, f"{label}: CALL SEQUENCE differs\nlegacy={la}\nnew   ={lb}"
    return a.text_source


def test_each_source_alone_every_id_type():
    seen = set()
    for src in SOURCE_KEYS:
        for ident in ("A Fairly Long Paper Title About Neurons", "10.1234/abc", "PMC1", "123456"):
            w = World([src])
            seen.add(compare(w, ident, f"{src}/{ident}").split(" (")[0])
    assert {"PMC", "OpenAlex", "Unpaywall", "MIT DSpace", "DOI page", "Europe PMC", "Semantic Scholar",
            "Web", "Investigator site", "bioRxiv"} <= seen, seen


def test_partial_sources_and_fallback_commit():
    for partial in (["grants"], ["epmc_partial"], ["abstract"], ["grants", "epmc_partial", "abstract"], ["epmc_partial", "abstract"]):
        for has in ([], ["doi_page"], ["preprint"], ["epmc"]):
            for ident in ("A Fairly Long Paper Title About Neurons", "10.1234/abc"):
                compare(World(has, partial), ident, f"partial={partial} has={has} {ident}")


def test_pages_without_text_fall_through():
    for has in (["pmc_xml_empty"], ["pmc_xml_empty", "pmc_html"], ["linkout_empty", "doi_page"], ["unpaywall_empty", "web"],
                ["dspace_empty", "doi_page"], ["dspace"], ["pmc_xml_empty", "linkout_empty", "unpaywall_empty", "dspace_empty"]):
        compare(World(has), "A Fairly Long Paper Title About Neurons", f"has={has}")


def test_unknown_ids_and_no_publisher():
    for known in ((), ("doi",), ("pmcid",), ("pmid",), ("doi", "pmid"), ("doi", "oa_work")):
        for has in ([], ["doi_page"], ["unpaywall"], ["web"]):
            compare(World(has, id_known=known), "A Fairly Long Paper Title About Neurons", f"known={known} has={has}")
    compare(World(["publisher"], publisher="Nature Publishing Group"), "10.1234/abc", "nature")
    compare(World(["publisher"], publisher="American Physiological Society"), "10.1234/abc", "aps")


def test_random_worlds():
    rnd = random.Random(7)
    for i in range(150):
        has = [k for k in SOURCE_KEYS if rnd.random() < 0.25]
        partial = [k for k in ("grants", "epmc_partial", "abstract") if rnd.random() < 0.3]
        known = tuple(k for k in ("doi", "pmcid", "pmid", "oa_work") if rnd.random() < 0.7)
        ident = rnd.choice(["A Fairly Long Paper Title About Neurons", "10.1234/abc", "PMC1", "123456"])
        compare(World(has, partial, known), ident, f"random#{i} has={has} partial={partial} known={known} {ident}")


if __name__ == "__main__":
    fails = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn(); print("PASS", name)
            except Exception as exc:
                import traceback; fails += 1; print("FAIL", name); traceback.print_exc()
    sys.exit(1 if fails else 0)
