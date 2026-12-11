"""Offline tests for author affiliations (canned OpenAlex / landing page / Crossref responses).
Run: python tests/test_affiliations.py"""
import csv, json, sys, tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import requests
from paperfinder import _engine as E, affiliations as A
from paperfinder.models import PaperRef


class Resp:
    def __init__(self, body="", status=200, ctype="application/json"):
        self.status_code, self._b = status, body
        self.text = body if isinstance(body, str) else json.dumps(body)
        self.content = self.text.encode()
        self.headers = {"content-type": ctype}
        self.url = ""
    def json(self):
        return self._b if not isinstance(self._b, str) else json.loads(self._b)
    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(str(self.status_code))


CALLS = []


def serve(routes):
    def get(url, **kw):
        CALLS.append((url, kw.get("params") or {}))
        for frag, r in routes.items():
            if frag in url:
                return r(url, kw.get("params") or {}) if callable(r) else r
        raise requests.exceptions.ConnectionError("no fixture for " + url)
    E._http_get = E._logging_http(get)


def work(doi, authors):
    return {"doi": "https://doi.org/" + doi, "title": "T " + doi, "publication_year": 2026,
            "biblio": {"volume": "17", "issue": None, "first_page": "1234", "last_page": None},
            "primary_location": {"source": {"display_name": "Nature Communications"}},
            "authorships": [{"author": {"display_name": n}, "raw_affiliation_strings": r,
                             "institutions": [{"display_name": i} for i in inst]} for n, r, inst in authors]}


OA = {
    "10.1/bcs": work("10.1/bcs", [("Edward S. Boyden", ["McGovern Institute for Brain Research, Massachusetts Institute of Technology, Cambridge, MA, USA"],
                                   ["Massachusetts Institute of Technology"]),
                                  ("Jane Roe", ["Department of Biology, Stanford University"], ["Stanford University"])]),
    "10.1/roch": work("10.1/roch", [("Ann Lee", ["Department of Brain and Cognitive Sciences, University of Rochester"], []),
                                    ("Bo Kim", ["Department of Mechanical Engineering, Massachusetts Institute of Technology"], [])]),
    "10.1/none": work("10.1/none", [("Solo Author", [], [])]),
}

LANDING = """<html><head>
<meta name="citation_title" content="T">
<meta name="citation_author" content="Boyden, Edward S.">
<meta name="citation_author_institution" content="McGovern Institute for Brain Research, Massachusetts Institute of Technology, Cambridge, MA, USA">
<meta content="Department of Brain and Cognitive Sciences, Massachusetts Institute of Technology, Cambridge, MA, USA" name="citation_author_institution">
<meta name="citation_author" content="Roe, Jane">
<meta name="citation_author_institution" content="Department of Biology, Stanford University">
<meta name="citation_author" content="Newcomer, Al">
<meta name="citation_author_institution" content="Picower Institute for Learning &amp; Memory, MIT">
</head></html>"""


def openalex_route(url, params):
    dois = params["filter"].split(":", 1)[1].split("|")
    return Resp({"results": [OA[d] for d in dois if d in OA]})


def test_landing_page_meta_parsing():
    a = A.landing_page_affiliations(LANDING)
    assert [x["name"] for x in a] == ["Boyden, Edward S.", "Roe, Jane", "Newcomer, Al"]
    assert len(a[0]["affiliations"]) == 2 and "Brain and Cognitive" in a[0]["affiliations"][1]   # attr order varies
    assert a[2]["affiliations"] == ["Picower Institute for Learning & Memory, MIT"]               # entities decoded
    assert A.landing_page_affiliations("<html>no tags</html>") == []


def test_merge_matches_name_forms_and_adds_missing_affiliations():
    serve({"api.openalex.org": openalex_route})
    rec = A.openalex_affiliations(["https://doi.org/10.1/BCS"])["10.1/bcs"]
    m = A.merge_authors(rec["authors"], A.landing_page_affiliations(LANDING))
    assert [x["name"] for x in m] == ["Edward S. Boyden", "Jane Roe", "Newcomer, Al"]   # OpenAlex order, extra appended
    assert len(m[0]["affiliations"]) == 2 and m[0]["sources"] == ["openalex", "landing_page"]
    assert len(m[1]["affiliations"]) == 1                                              # duplicate not repeated


def test_checks_mit_bcs_preset():
    checks = A.AFFILIATION_PRESETS["mit_bcs"]
    serve({"api.openalex.org": openalex_route})
    oa = A.openalex_affiliations(["10.1/bcs", "10.1/roch", "10.1/none", "10.1/unknown"])
    assert set(oa) == {"10.1/bcs", "10.1/roch", "10.1/none"}
    assert len([c for c in CALLS if "openalex" in c[0]]) >= 1
    merged = A.merge_authors(oa["10.1/bcs"]["authors"], A.landing_page_affiliations(LANDING))
    r = A.check_affiliations(merged, checks)
    assert r["MIT_BCS_dept"]["hit"] == 1 and r["MIT_BCS_dept"]["quote"].startswith("Edward S. Boyden (Department of Brain")
    assert r["MIT_McGovern"]["hit"] == 1 and r["MIT_Picower"]["hit"] == 1 and "Newcomer" in r["MIT_Picower"]["quote"]
    # Rochester BCS + an MIT engineer on the same paper is NOT an MIT BCS hit (checked per affiliation string)
    r = A.check_affiliations(oa["10.1/roch"]["authors"], checks)
    assert r["MIT_BCS_dept"]["hit"] == 0 and r["MIT_any"]["hit"] == 1
    # no affiliation text at all: cannot tell
    assert A.check_affiliations(oa["10.1/none"]["authors"], checks)["MIT_any"]["hit"] is None
    # McGovern Medical School (Houston) and Feinstein's Picower Institute are not matches
    other = [{"name": "X", "affiliations": ["McGovern Medical School, UTHealth Houston",
                                            "Picower Institute for Medical Research, Feinstein"], "institutions": []}]
    r = A.check_affiliations(other, checks)
    assert r["MIT_McGovern"]["hit"] == 0 and r["MIT_Picower"]["hit"] == 0


def test_get_affiliations_sources_and_crossref_fallback():
    serve({"api.openalex.org": openalex_route,
           "doi.org/10.1/bcs": Resp(LANDING, ctype="text/html"),
           "doi.org/10.1/none": Resp("<html></html>", ctype="text/html"),
           "api.crossref.org/works/10.1/none": Resp({"message": {"author": [
               {"given": "Solo", "family": "Author", "affiliation": [{"name": "Dept of BCS, MIT"}]}]}})})
    r = A.get_affiliations("10.1/BCS")
    assert r["sources_used"] == ["openalex", "landing_page"] and "crossref" not in r["sources_tried"]
    r = A.get_affiliations("10.1/none")
    assert r["sources_used"] == ["crossref"] and r["authors"][0]["affiliations"] == ["Dept of BCS, MIT"]
    many = A.get_affiliations_many(["10.1/bcs", "10.1/none"], workers=2)
    assert many["10.1/bcs"]["sources_used"] == ["openalex", "landing_page"]
    assert many["10.1/none"]["sources_used"] == ["crossref"]
    # a dead network gives empty results, not exceptions
    serve({})
    r = A.get_affiliations("10.1/bcs")
    assert r["authors"] == [] and r["sources_used"] == []


def test_doi_cleanup_and_paper_link_column():
    assert PaperRef(doi="https://doi.org/10.3390/x14100248 (journal article id x-14)").doi == "10.3390/x14100248"
    from paperfinder.io import read_refs
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "in.csv"
        p.write_text("journal,year,title,paper_link,summary\nJ,2026,A title,https://doi.org/10.1/bcs,s\n")
        refs = read_refs(p)
        assert refs[0].doi == "10.1/bcs" and refs[0].extra == {"summary": "s"}


def test_find_paper_fills_affiliations_when_asked():
    from paperfinder import core
    from paperfinder.models import PaperResult
    serve({"api.openalex.org": openalex_route, "doi.org/10.1/bcs": Resp(LANDING, ctype="text/html")})
    out = PaperResult(key="k", doi="10.1/bcs")
    core._add_affiliations(out, PaperRef(doi="10.1/bcs"), core.Config())            # off by default
    assert out.authors_affiliations == [] and out.attempts == []
    core._add_affiliations(out, PaperRef(doi="10.1/bcs"), core.Config(affiliations=True))
    assert out.affiliation_sources == ["openalex", "landing_page"] and len(out.authors_affiliations) == 3
    assert out.attempts[-1]["source"] == "Affiliations" and out.attempts[-1]["outcome"] == "hit"
    from paperfinder.io import flatten
    row = flatten(out)
    assert row["affiliation_sources"] == "openalex, landing_page" and "Edward S. Boyden: McGovern" in row["authors_affiliations"]


def test_cli_affiliations_end_to_end():
    from paperfinder.__main__ import main
    serve({"api.openalex.org": openalex_route,
           "doi.org/10.1/bcs": Resp(LANDING, ctype="text/html"),
           "doi.org/10.1/roch": Resp("<html></html>", ctype="text/html")})
    with tempfile.TemporaryDirectory() as d:
        inp, out = Path(d) / "in.csv", Path(d) / "out.csv"
        inp.write_text("title,paper_link,summary\nP1,https://doi.org/10.1/bcs,a\nP2,https://doi.org/10.1/roch,b\n")
        main(["affiliations", str(inp), "-o", str(out), "--affiliation-preset", "mit_bcs", "--workers", "1"])
        rows = list(csv.DictReader(open(out, encoding="utf-8-sig")))
        assert [r["MIT_BCS_dept"] for r in rows] == ["1", "0"]
        assert rows[0]["summary"] == "a" and "Boyden" in rows[0]["MIT_BCS_dept_authors"]
        assert rows[1]["MIT_any"] == "1" and "Bo Kim" in rows[1]["MIT_any_authors"]


def test_format_citation():
    b = {"authors": ["Edward S. Boyden", "Jane Roe", "Mary-Ann van der Berg"], "year": 2026,
         "title": "Recorders of <i>gene</i> regulation.", "journal": "Nature", "volume": "640", "issue": "2",
         "first_page": "100", "last_page": "108"}
    assert A.format_citation(b, "https://doi.org/10.1/X") == (
        "Boyden, E. S., Roe, J., & van der Berg, M.-A. (2026). Recorders of gene regulation. Nature, 640(2), "
        "100\u2013108. https://doi.org/10.1/x")
    assert A._apa_name("Lu, Zitong") == "Lu, Z." and A._apa_name("Madonna") == "Madonna"
    c = A.format_citation(dict(b, authors=["Edward S. Boyden"], issue="", last_page=""), "10.1/x")
    assert c == "Boyden, E. S. (2026). Recorders of gene regulation. Nature, 640, 100. https://doi.org/10.1/x"
    many = A.format_citation(dict(b, authors=[f"A{i} Person{i}" for i in range(25)]))
    assert "Person18, A., ... Person24, A. (2026)" in many and "Person19" not in many
    assert A.format_citation({}, "10.1/x", ["Doe, Jane"]) == "Doe, J. (n.d.). https://doi.org/10.1/x"


def test_report_script_mit_table():
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    import affiliation_report
    serve({"api.openalex.org": openalex_route,
           "doi.org/10.1/bcs": Resp(LANDING, ctype="text/html"),
           "doi.org/10.1/roch": Resp("<html></html>", ctype="text/html"),
           "doi.org/10.1/none": Resp("<html></html>", ctype="text/html")})
    with tempfile.TemporaryDirectory() as d:
        inp, out = Path(d) / "in.csv", Path(d) / "out.csv"
        inp.write_text("title,paper_link\nP1,https://doi.org/10.1/bcs\nP2,https://doi.org/10.1/roch\n"
                       "P3,https://doi.org/10.1/none\n")
        affiliation_report.main([str(inp), "-o", str(out), "--workers", "1"])
        rows = list(csv.DictReader(open(Path(d) / "out_MIT_authors.csv", encoding="utf-8-sig")))
        assert [r["DOI"] for r in rows] == ["10.1/bcs", "10.1/roch"]            # P3 has no MIT author
        assert list(rows[0]) == ["DOI", "Citation", "BCS", "Picower", "McGovern"]
        assert (rows[0]["BCS"], rows[0]["Picower"], rows[0]["McGovern"]) == ("True", "True", "True")
        assert (rows[1]["BCS"], rows[1]["Picower"], rows[1]["McGovern"]) == ("False", "False", "False")
        assert rows[0]["Citation"] == ("Boyden, E. S., & Roe, J. (2026). T 10.1/bcs. Nature Communications, 17, "
                                       "1234. https://doi.org/10.1/bcs")
        assert "_citation" not in open(out, encoding="utf-8-sig").readline()


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("PASS", name)
