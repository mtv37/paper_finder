"""Fixture tests for each source's parsing: canned HTTP responses (shaped like the real services') go through the
engine's real lookup functions. Offline. Run: python tests/test_sources.py"""
import json, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import requests
from paperfinder import _engine as E


class Resp:
    def __init__(self, body="", status=200):
        self.status_code, self._b = status, body
        self.text = body if isinstance(body, str) else json.dumps(body)
        self.content = self.text.encode()
        self.headers = {}
    def json(self):
        return self._b if not isinstance(self._b, str) else json.loads(self._b)
    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(str(self.status_code))


def serve(routes):
    """Route by URL substring -> Resp (or callable(params) -> Resp). Unrouted URLs raise ConnectionError."""
    def get(url, **kw):
        for frag, r in routes.items():
            if frag in url:
                return r(kw.get("params") or {}) if callable(r) else r
        raise requests.exceptions.ConnectionError("no fixture for " + url)
    E._http_get = E._logging_http(get)


TITLE = "Cortical interneuron development in the mouse"
CROSSREF = {"message": {"items": [
    {"DOI": "10.3410/f.1", "title": [TITLE], "type": "other", "issued": {"date-parts": [[2020]]},
     "author": [{"family": "Reviewer"}]},                                           # Faculty Opinions record: skip
    {"DOI": "10.1523/jneurosci.1", "title": [TITLE], "type": "journal-article", "issued": {"date-parts": [[2020]]},
     "author": [{"family": "Doe"}, {"family": "Roe"}]},
    {"DOI": "10.1000/wrong-year", "title": [TITLE], "type": "journal-article", "issued": {"date-parts": [[2005]]},
     "author": [{"family": "Doe"}]}]}}


def test_crossref_title_to_doi_verification():
    serve({"api.crossref.org": Resp(CROSSREF)})
    assert E.title_to_doi(TITLE, "Doe, Jane", 2020) == ("10.1523/jneurosci.1", TITLE)
    # near-exact title + matching year is accepted even if the first author differs (consortia, transliteration);
    # without a year to back it up, a first-author mismatch is rejected
    assert E.title_to_doi(TITLE, "Nobody, X", 2020) == ("10.1523/jneurosci.1", TITLE)
    assert E.title_to_doi(TITLE, "Nobody, X", None) is None
    assert E.title_to_doi(TITLE, "Doe, Jane", 1990) is None          # right title, years too far apart
    serve({"api.crossref.org": Resp({"message": {"items": []}})})
    assert E.title_to_doi(TITLE, "Doe, Jane", 2020) is None
    serve({"api.crossref.org": Resp("", 500)})
    assert E.title_to_doi(TITLE, "Doe, Jane", 2020) is None          # a failing service is a miss, not a crash


def test_idconv_and_pmc_efetch():
    serve({"idconv": Resp({"records": [{"doi": "10.1/x"}, {"doi": "10.1/y", "pmcid": "PMC77"}]}),
           "efetch.fcgi": lambda p: Resp("<pmc-articleset>%s</pmc-articleset>" % p["id"])})
    assert E.doi_to_pmcid("10.1/y") == "PMC77"
    assert E.fetch_pmc_full_text("PMC77") == "<pmc-articleset>77</pmc-articleset>"   # id sent without the PMC prefix
    serve({"idconv": Resp({"records": [{"doi": "10.1/x", "status": "error"}]}), "efetch.fcgi": Resp("", 404)})
    assert E.doi_to_pmcid("10.1/x") is None and E.fetch_pmc_full_text("PMC1") is None


PUBMED_XML = """<PubmedArticleSet><PubmedArticle><MedlineCitation><Article>
<Abstract><AbstractText Label="BACKGROUND">Neurons.</AbstractText>
<AbstractText Label="FUNDING">Supported by the Simons Foundation.</AbstractText></Abstract>
<GrantList><Grant><GrantID>R01 MH123</GrantID><Agency>NIMH NIH HHS</Agency><Country>United States</Country></Grant>
<Grant><Agency>Simons Foundation</Agency></Grant></GrantList></Article></MedlineCitation></PubmedArticle></PubmedArticleSet>"""


def test_pubmed_grant_metadata_and_linkout():
    serve({"efetch.fcgi": Resp(PUBMED_XML),
           "elink.fcgi": Resp("<eLinkResult><LinkSet><IdUrlList><IdUrlSet><ObjUrl><Url>https://pub.example/a</Url></ObjUrl>"
                              "<ObjUrl><Url>ftp://skip.me</Url></ObjUrl><ObjUrl><Url>https://pub.example/b</Url></ObjUrl>"
                              "</IdUrlSet></IdUrlList></LinkSet></eLinkResult>")})
    g = E.fetch_pubmed_grant_metadata("123")
    assert g.startswith("PubMed Grants:") and "R01 MH123 NIMH NIH HHS United States" in g
    assert "Simons Foundation" in g and "Supported by the Simons Foundation." in g
    assert E.fetch_pubmed_linkout_urls("123") == ["https://pub.example/a", "https://pub.example/b"]
    serve({"efetch.fcgi": Resp("<PubmedArticleSet><PubmedArticle><MedlineCitation><Article/></MedlineCitation></PubmedArticle></PubmedArticleSet>")})
    assert E.fetch_pubmed_grant_metadata("1") is None                  # no grants, no funding abstract: nothing


def test_unpaywall_openalex_semantic_scholar():
    serve({"api.unpaywall.org": Resp({"best_oa_location": {"url_for_pdf": "https://oa.example/x.pdf", "url": "https://oa.example/x"}})})
    assert E.unpaywall_oa_url("10.1/x") == "https://oa.example/x.pdf"
    serve({"api.unpaywall.org": Resp({"best_oa_location": {"url": "https://oa.example/landing"}})})
    assert E.unpaywall_oa_url("10.1/x") == "https://oa.example/landing"
    serve({"api.unpaywall.org": Resp({"best_oa_location": None})})
    assert E.unpaywall_oa_url("10.1/x") is None
    serve({"api.unpaywall.org": Resp("", 404)})
    assert E.unpaywall_oa_url("10.1/x") is None

    oa = {"results": [
        {"id": "W1", "doi": "https://doi.org/10.3410/f.9", "title": TITLE, "publication_year": 2020,
         "authorships": [{"author": {"display_name": "Jane Doe"}}]},                       # non-article DOI: skipped
        {"id": "W2", "doi": "https://doi.org/10.1523/jneurosci.1", "title": TITLE, "publication_year": 2020,
         "best_oa_location": {"pdf_url": None, "landing_page_url": "https://oa.example/landing"},
         "authorships": [{"author": {"display_name": "Jane Doe"}}, {"author": {"display_name": "Richard Roe"}}]}]}
    serve({"api.openalex.org": Resp(oa)})
    w = E.openalex_lookup(TITLE, "Doe, Jane", 2020)
    assert w and w["id"] == "W2" and E.openalex_oa_url(w) == "https://oa.example/landing"
    assert E.openalex_lookup(TITLE, "Nobody, X", 2020)["id"] == "W2"      # same near-exact-title leniency as Crossref
    assert E.openalex_lookup(TITLE, "Nobody, X", None) is None
    assert E.openalex_lookup(TITLE, "Doe, Jane", 1990) is None             # years too far apart
    assert E.openalex_oa_url({"best_oa_location": None, "primary_location": {"pdf_url": "https://p/x.pdf"}}) == "https://p/x.pdf"

    ss = {"title": TITLE, "year": 2020, "authors": [{"name": "Jane Doe"}], "openAccessPdf": {"url": "https://s2.example/x.pdf"}}
    serve({"api.semanticscholar.org/graph/v1/paper/DOI:": Resp(ss)})
    w = E.semantic_scholar_lookup(doi="10.1/x")
    assert E.semantic_scholar_oa_url(w) == "https://s2.example/x.pdf"
    serve({"paper/DOI:": Resp("", 404), "paper/search": Resp({"data": [ss]})})
    assert E.semantic_scholar_lookup(doi="10.1/x", title=TITLE, year=2020, authors="Doe, Jane")["year"] == 2020
    assert E.semantic_scholar_lookup(doi="10.1/x", title=TITLE, year=1990, authors="Doe, Jane") is None
    assert E.semantic_scholar_oa_url({"openAccessPdf": None}) is None


def test_europepmc_grants_are_partial():
    saved = E.europepmc_lookup, E.europepmc_full_text
    try:
        E.europepmc_full_text = lambda **k: None
        E.europepmc_lookup = lambda **k: {"id": "1", "source": "MED", "grantsList": {"grant": [
            {"agency": "Simons Foundation", "grantId": "345", "acronym": "SF"}, {"agency": "", "grantId": ""}]}}
        sections, partial = E.europepmc_sections(doi="10.1/x")
        assert partial and sections == {"Europe PMC Grants": "Simons Foundation 345 SF"}
        E.europepmc_lookup = lambda **k: {"id": "1", "source": "MED"}
        assert E.europepmc_sections(doi="10.1/x") == (None, False)
        E.europepmc_lookup = lambda **k: None
        assert E.europepmc_sections(doi="10.1/x") == (None, False)
        E.europepmc_lookup = lambda **k: {"id": "1", "source": "MED", "pmcid": "PMC5"}      # full text wins over grants
        E.europepmc_full_text = lambda **k: ("<article><back><ack><title>Acknowledgments</title>"
                                             "<p>Thanks to the Simons Foundation.</p></ack></back></article>")
        sections, partial = E.europepmc_sections(doi="10.1/x")
        assert not partial and "Simons Foundation" in " ".join(sections.values())
    finally:
        E.europepmc_lookup, E.europepmc_full_text = saved


def test_pubmed_abstract_page_grant_section():
    saved = E.try_fetch_html
    try:
        E.try_fetch_html = lambda url, *a, **k: ('<html><body><div class="grants"><h3>Grant support</h3>'
                                                 '<ul><li>R01 MH1 / NIMH</li><li>Simons Foundation</li></ul></div></body></html>')
        t = E.pubmed_abstract_html_grants("1")
        assert "R01 MH1" in t and "Simons Foundation" in t
        E.try_fetch_html = lambda url, *a, **k: "<html><body><p>Nothing here</p></body></html>"
        assert E.pubmed_abstract_html_grants("1") is None
        E.try_fetch_html = lambda url, *a, **k: None
        assert E.pubmed_abstract_html_grants("1") is None
    finally:
        E.try_fetch_html = saved


JATS = """<article><front><article-meta><funding-group><award-group>
<funding-source>Simons Foundation</funding-source><award-id>SCSB-1</award-id></award-group>
<funding-statement>Funded by the Simons Foundation.</funding-statement></funding-group></article-meta></front>
<body><p>Body.</p></body><back><ack><title>Acknowledgements</title><p>We thank the MIT Simons Center for the Social Brain.</p></ack>
<ref-list><ref><mixed-citation>Simons D. (1999) Gorillas in our midst.</mixed-citation></ref></ref-list></back></article>"""


def test_pmc_xml_extraction_and_references_excluded():
    s = E.extract_funding_sections_from_pmc_xml(JATS)
    joined = " ".join(s.values())
    assert "MIT Simons Center for the Social Brain" in joined and "Funded by the Simons Foundation" in joined
    assert "Gorillas" not in joined                                    # reference list is not an acknowledgment
    assert E.extract_funding_sections_from_pmc_xml("<article><body><p>none</p></body></article>") == {}
    assert E.extract_funding_sections_from_pmc_xml("not xml at all") == {}


def test_html_extraction_ack_heading_and_paywall():
    html = ("<html><body><article><h1>T</h1><p>Intro.</p><h2>Acknowledgments</h2>"
            "<p>We thank the Simons Foundation.</p><h2>References</h2><p>Simons D 1999</p></article></body></html>")
    s = E.extract_funding_sections_from_html(html)
    assert "Simons Foundation" in " ".join(s.values()) and "1999" not in " ".join(s.values())
    assert E.extract_funding_sections_from_html("<html><body><p>Just text</p></body></html>") == {}


if __name__ == "__main__":
    fails = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn(); print("PASS", name)
            except Exception as exc:
                import traceback; fails += 1; print("FAIL", name); traceback.print_exc()
    sys.exit(1 if fails else 0)
