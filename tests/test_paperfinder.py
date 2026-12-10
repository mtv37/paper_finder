"""Offline tests for paperfinder (no network: lookups are mocked). Run: python -m pytest tests  (or python tests/test_paperfinder.py)"""
import json, sys, tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import requests
import paperfinder as pf
from paperfinder import _engine as E, core
from paperfinder.models import Extent, PaperRef, PaperResult

LONG = "Methods and results text about neurons. " * 400
XML_ACK = (f"<article><body><p>{LONG}</p></body><back><ack><title>Acknowledgments</title>"
           "<p>Supported by the Simons Foundation and NIH R01 123.</p></ack></back></article>")
XML_NOACK = f"<article><body><p>{LONG}</p></body></article>"


def _no_network(monkey=None):
    def boom(url, **k):
        raise requests.exceptions.ConnectionError("offline")
    E._http_get = E._logging_http(boom)
    E._http_post = E._logging_http(boom)


def _mock_pmc(xml):
    E.title_to_doi = lambda t, a="", y=None: ("10.1/abc", "A Paper")
    E.openalex_lookup = lambda *a, **k: None
    E.doi_to_pmcid = lambda d: "PMC123"
    E.search_pubmed = lambda q: None
    E.search_pubmed_verified = lambda *a, **k: None
    E.fetch_pmc_full_text = E._remember_url(lambda pmcid: xml, lambda p: f"efetch:pmc:{p}")


def test_models_key_and_authors():
    a = PaperRef(title="Gr√§ff  Paper!", year="2020.0", authors="Doe, Jane|Roe, R")
    b = PaperRef(title="gr√§ff paper", year=2020, authors=["Doe, Jane"])
    assert a.year == 2020 and a.authors == ["Doe, Jane", "Roe, R"]
    assert a.key == b.key and len(a.key) == 12            # same title/year/first author -> same key
    assert PaperRef(title="x", key="mine").key == "mine"    # caller's key wins
    assert PaperRef(doi="https://doi.org/10.1/X").doi == "10.1/X"
    assert PaperRef(title="x", year=2020).key != PaperRef(title="x", year=2021).key


def test_find_paper_full_text_xml(tmp=None):
    _no_network(); _mock_pmc(XML_ACK)
    with tempfile.TemporaryDirectory() as d:
        cfg = pf.Config(cache_dir=d, save_raw=True, network="TEST", paper_timeout=0)
        r = pf.find_paper(PaperRef(title="A Paper", year=2020, authors=["Doe, J"]), config=cfg)
        assert r.extent == "full_text" and r.extent_basis == "measured", (r.extent, r.extent_basis)
        assert r.version == "published" and r.format == "xml" and r.verification == "title_year_author"
        assert r.doi == "10.1/abc" and r.pmcid == "PMC123" and r.text_source.startswith("PMC")
        assert "Simons Foundation" in " ".join(r.sections.values()) and r.can_prove_absence
        assert Path(r.text_path).read_text().count("neurons") > 100 and r.raw_path.endswith(".xml")
        assert r.network == "TEST" and r.text_chars > 8000 and r.url.startswith("efetch:pmc")
        assert r.pdf_status == "not_requested"
        hit = pf.search_result(r, pf.SIMONS_CHECKS)
        assert hit["cites_Simons_Foundation"]["hit"] == 1 and hit["cites_SCSB"]["hit"] == 0


def test_want_modes_no_ack_section():
    _no_network(); _mock_pmc(XML_NOACK)
    ref = PaperRef(title="A Paper", year=2020)
    r1 = pf.find_paper(ref, want="acknowledgments", config=pf.Config(paper_timeout=0))
    assert r1.extent == "not_found" and r1.failure_reason == "matched_no_text", (r1.extent, r1.failure_reason)
    r2 = pf.find_paper(ref, want="full_text", config=pf.Config(paper_timeout=0))
    assert r2.extent == "full_text" and r2.text_source.startswith("PMC"), (r2.extent, r2.text_source)
    # full text without an ack section: a miss is a real 0 because the whole text was searched
    hit = pf.search_result(r2, pf.SIMONS_CHECKS, text=E.payload_to_text("xml", XML_NOACK))
    assert hit["cites_Simons_Foundation"]["hit"] == 0


def test_not_found_and_identify():
    _no_network()
    E.title_to_doi = lambda *a, **k: None
    E.openalex_lookup = lambda *a, **k: None
    E.search_pubmed_verified = lambda *a, **k: None
    r = pf.find_paper(PaperRef(title="Nothing"), config=pf.Config(paper_timeout=0))
    assert r.extent == "not_found" and r.failure_reason == "no_match" and r.text_source == "not found"
    assert not r.can_prove_absence
    assert pf.search_result(r, pf.SIMONS_CHECKS)["cites_SCSB"]["hit"] is None   # unknown, not 0
    E.title_to_doi = lambda t, a="", y=None: ("10.9/zz", "Zed")
    r = pf.find_paper(PaperRef(title="Zed"), want="identify", config=pf.Config(paper_timeout=0))
    assert r.doi == "10.9/zz" and r.extent == "not_found"
    r = pf.find_paper(PaperRef(), config=pf.Config())
    assert r.failure_reason == "no_match"


def test_timeout_reason():
    def slow_title(*a, **k):
        E._http_get("http://x.invalid/")     # deadline already passed -> Timeout recorded
        return None
    def over_budget(url, **k):
        raise requests.exceptions.Timeout("per-paper time budget exhausted")
    E._http_get = E._logging_http(over_budget)
    E.title_to_doi = slow_title
    E.openalex_lookup = lambda *a, **k: None
    E.search_pubmed_verified = lambda *a, **k: None
    import time
    orig = time.monotonic
    cfg = pf.Config(paper_timeout=0.001)
    time.sleep(0.01)
    r = pf.find_paper(PaperRef(title="Slow"), config=cfg)
    assert r.extent == "not_found" and r.failure_reason == "timeout", r.failure_reason


def test_classify():
    from paperfinder import pipeline as _P
    c = _P.classify
    assert c("PubMed grant metadata (PMID:1)", None)[:3] == ("metadata_only", "inferred", "published")
    assert c("PubMed abstract (PMID:1)", None)[0] == "abstract_only"
    assert c("bioRxiv (10.1101/x)", None)[2] == "preprint"
    assert c("DOI page (https://x)", None)[0] == "article_page"
    assert c("Unpaywall (x)", None)[:2] == ("full_text", "inferred")
    assert c("not found", None)[0] == "not_found"
    short = {"kind": "html", "payload": "<html><body><p>Acknowledgments. Thanks.</p></body></html>"}
    assert c("DOI page (u)", short)[:2] == ("article_page", "measured")


def test_pdf_saving():
    import fitz
    doc = fitz.open(); pg = doc.new_page(); pg.insert_text((72, 72), "Hello " * 50)
    pdf = doc.tobytes()
    with tempfile.TemporaryDirectory() as d:
        cfg = pf.Config(cache_dir=d, save_pdf=True)
        out = PaperResult(key="k1", extent="full_text")
        core._save_files(out, {"kind": "pdf", "payload": pdf}, None, cfg)
        assert out.pdf_status == "saved" and Path(out.pdf_path).read_bytes()[:5] == b"%PDF-"
        out = PaperResult(key="k2", extent="full_text")
        core._save_files(out, {"kind": "pdf", "payload": b"<html>login</html>"}, None, cfg)
        assert out.pdf_status == "not_pdf" and not out.pdf_path          # a login page is not saved as a PDF
        out = PaperResult(key="k3", extent="full_text")
        core._save_files(out, {"kind": "xml", "payload": XML_ACK}, None, cfg)
        assert out.pdf_status == "not_available"
        out = PaperResult(key="k4", extent="full_text")
        core._save_files(out, {"kind": "pdf", "payload": pdf}, None, pf.Config(cache_dir=d))
        assert out.pdf_status == "not_requested" and not out.pdf_path
    assert "Hello" in E.payload_to_text("pdf", pdf)


def test_store_merge_and_resume():
    with tempfile.TemporaryDirectory() as d:
        a, b = pf.Store(Path(d) / "A"), pf.Store(Path(d) / "B")
        mk = lambda key, ext, src, t: PaperResult(key=key, extent=ext, text_source=src, retrieved_at=t)
        a.append(mk("1", "not_found", "not found", "2026-01-01"))
        a.append(mk("2", "full_text", "PMC (PMC1)", "2026-01-01"))
        a.append(mk("3", "metadata_only", "PubMed grant metadata (PMID:1)", "2026-01-01"))
        b.append(mk("1", "full_text", "Unpaywall (x)", "2026-02-01"))
        b.append(mk("2", "full_text", "bioRxiv (x)", "2026-02-01"))      # preprint must not replace PMC
        b.append(mk("3", "full_text", "PMC (PMC3)", "2026-02-01"))
        b.append(mk("4", "not_found", "not found", "2026-02-01"))
        with open(b.path, "a") as f: f.write('{"key": "9", "extent": "full')       # truncated last line
        n = a.merge_from(b)
        got = a.load()
        assert got["1"].text_source.startswith("Unpaywall") and got["2"].text_source == "PMC (PMC1)"
        assert got["3"].text_source == "PMC (PMC3)" and "4" in got and "9" not in got
        assert a.done_keys() == {"1", "2", "3", "4"}
        assert a.done_keys(retry_not_found=True) == {"1", "2", "3"}
        assert a.done_keys(retry_extents=["metadata_only"]) == {"1", "2", "3", "4"}
        assert a.done_keys(retry_missing_pdf=True) == set()           # none of these records has a saved PDF


def test_io_roundtrip():
    import pandas as pd
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        df = pd.DataFrame({"ARTICLE_TITLE": ["P1", "P2"], "ARTICLE_YEAR": [2019, 2020],
                           "AUTHORS": ["Doe, J|Roe, R", "Lee, K"], "JOURNAL_NAME": ["Nature", "Cell"], "MIT_ID": [1, 2]})
        df.to_excel(d / "in.xlsx", index=False, sheet_name="Pubs"); df.to_csv(d / "in.csv", index=False)
        for f in ("in.xlsx", "in.csv"):
            refs = pf.read_refs(d / f)
            assert [r.title for r in refs] == ["P1", "P2"] and refs[0].year == 2019 and refs[0].journal == "Nature"
            assert refs[0].authors == ["Doe, J", "Roe, R"] and refs[0].extra == {"MIT_ID": 1} or refs[0].extra == {"MIT_ID": "1"}
        assert pf.read_refs(d / "in.csv", columns={"title": "JOURNAL_NAME"})[0].title == "Nature"
        (d / "in.txt").write_text("# comment\n10.1038/nature12475\nPMC123456\n12345678\nA plain title\n")
        r = pf.read_refs(d / "in.txt")
        assert (r[0].doi, r[1].pmcid, r[2].pmid, r[3].title) == ("10.1038/nature12475", "PMC123456", "12345678", "A plain title")
        (d / "in.jsonl").write_text('{"title": "J1", "year": 2001}\n{"doi": "10.1/x"}\n')
        assert [x.title or x.doi for x in pf.read_refs(d / "in.jsonl")] == ["J1", "10.1/x"]
        res = PaperResult(key="k", extent="full_text", text_source="PMC (PMC1)", sections={"Ack": "Simons Foundation."},
                          hosts_tried=["a.org"], ref={"title": "P1", "authors": ["Doe, J"], "year": 2019})
        chk = {"k": pf.search_result(res, pf.SIMONS_CHECKS, text="[Ack]\nSimons Foundation.") }
        for f in ("o.jsonl", "o.csv", "o.xlsx"):
            pf.write_results(d / f, [res], chk)
        back = json.loads((d / "o.jsonl").read_text())
        assert PaperResult.from_dict(back).key == "k" and back["checks"]["cites_Simons_Foundation"]["hit"] == 1
        flat = pd.read_csv(d / "o.csv")
        assert flat.loc[0, "cites_Simons_Foundation"] == 1 and flat.loc[0, "input_authors"] == "Doe, J"
        assert pd.read_excel(d / "o.xlsx").loc[0, "extent"] == "full_text"


def test_find_papers_dedupe_and_cli_resume():
    calls = []
    orig = core.find_paper
    def fake(ref, want="acknowledgments", config=None):
        calls.append(ref.key)
        ok = ref.title != "B"
        return PaperResult(key=ref.key, extent="full_text" if ok else "not_found",
                           text_source="PMC (PMC1)" if ok else "not found", retrieved_at="2026-03-01",
                           sections={"Ack": "Simons Foundation"} if ok else {}, can_prove_absence=ok)
    core.find_paper = fake
    try:
        from paperfinder import __main__ as cli
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "in.csv").write_text("title,year\nA,2020\nB,2020\nA,2020\n")
            out = d / "out.csv"
            cli.main(["find", str(d / "in.csv"), "-o", str(out), "--simons", "--workers", "2"])
            assert len(calls) == 2                       # duplicate title searched once
            import pandas as pd
            df = pd.read_csv(out)
            assert list(df.extent) == ["full_text", "not_found"] and list(df.cites_SCSB.fillna(-1)) == [0, -1]
            calls.clear()
            cli.main(["find", str(d / "in.csv"), "-o", str(out)])
            assert calls == []                           # resume: nothing left to do
            cli.main(["find", str(d / "in.csv"), "-o", str(out), "--retry-not-found"])
            assert len(calls) == 1                       # only the not-found one
    finally:
        core.find_paper = orig


def test_no_hardcoded_email():
    import re
    for p in Path(__file__).resolve().parent.parent.glob("**/*.py"):
        assert not re.search(r"[\w.]+@(mit|bu)\.edu", p.read_text()), p


def test_bibtex_and_ris_readers():
    bib = (r"""@article{doe2020, author = {Doe, Jane Q. and M{\"u}ller, Hans and Jos{\'e} Garc{\'\i}a},
  title = {Neuronal {D}evelopment in the {M}ouse: A Study of {Simons} \& Others}, journal = {J. Neurosci.},
  year = 2020, doi = {https://doi.org/10.1523/X.1}, note = {a {nested {brace}} value}}
@comment{ignore me}
@inproceedings(roe19, title="Second paper", author="Roe, Richard", year="2019", booktitle="Proc. X",)
@misc{x1, title={Preprint}, author={A B}, eprint={2101.00001}, archiveprefix={arXiv}, year={2021}}""")
    ris = """TY  - JOUR
ID  - r1
AU  - Doe, Jane
AU  - Roe, Richard
TI  - A very long title that
  continues here
PY  - 2018/03/01/
JO  - Cell
DO  - 10.1016/j.cell.2018.01.001
AN  - 29456789
ER  -

TY  - JOUR
T1  - Second
A1  - Poe, E.
Y1  - 2017
ER  -
"""
    with tempfile.TemporaryDirectory() as d:
        (Path(d) / "a.bib").write_text(bib, encoding="utf-8")
        (Path(d) / "b.ris").write_text(ris, encoding="utf-8")
        refs = pf.read_refs(Path(d) / "a.bib")
        assert [r.key for r in refs] == ["doe2020", "roe19", "x1"]            # caller's cite key is kept as the key
        a = refs[0]
        assert a.authors == ["Doe, Jane Q.", "M\u00fcller, Hans", "Garc\u00eda, Jos\u00e9"], a.authors
        assert a.title == "Neuronal Development in the Mouse: A Study of Simons & Others"
        assert a.year == 2020 and a.doi == "10.1523/X.1" and a.journal == "J. Neurosci."
        assert refs[1].journal == "Proc. X" and refs[1].authors == ["Roe, Richard"]      # parentheses form, booktitle
        assert refs[2].arxiv_id == "2101.00001" and refs[2].authors == ["B, A"]
        rs = pf.read_refs(Path(d) / "b.ris")
        assert len(rs) == 2 and rs[0].title == "A very long title that continues here"
        assert rs[0].authors == ["Doe, Jane", "Roe, Richard"] and rs[0].year == 2018 and rs[0].pmid == "29456789"
        assert rs[0].doi == "10.1016/j.cell.2018.01.001" and rs[1].title == "Second" and rs[1].year == 2017


def _patched(**fns):
    saved = {k: getattr(E, k) for k in fns}
    for k, v in fns.items():
        setattr(E, k, v)
    return saved


def _restore(saved):
    for k, v in saved.items():
        setattr(E, k, v)


def test_attempt_log():
    _no_network(); _mock_pmc(XML_ACK)
    r = pf.find_paper(PaperRef(title="A Paper", year=2020, authors=["Doe, J"]), config=pf.Config(paper_timeout=0))
    assert r.attempts and all({"source", "outcome", "ms", "via"} <= set(a) for a in r.attempts)
    hits = [a for a in r.attempts if a["outcome"] == "hit" and not a["source"].startswith("resolve:")]
    assert len(hits) == 1 and hits[0]["source"].startswith("PMC") and hits[0]["via"] == "title"
    assert not any(a["source"].startswith(("OpenAlex", "Unpaywall", "DOI")) for a in r.attempts)   # stopped at the hit
    # a paper nothing can find: every source is logged with its reason
    _no_network()
    E.title_to_doi = lambda *a, **k: None; E.openalex_lookup = lambda *a, **k: None
    E.search_pubmed_verified = lambda *a, **k: None; E.search_pubmed = lambda *a, **k: None
    E.europepmc_sections = lambda **k: ({}, False); E.semantic_scholar_lookup = lambda **k: None
    E._web_search_paper_url = lambda *a, **k: None; E.find_investigator_pdf = lambda *a, **k: None
    E.find_preprint_url = lambda *a, **k: None
    r = pf.find_paper(PaperRef(title="Nothing Matches This Title At All"), config=pf.Config(paper_timeout=0))
    assert r.extent == "not_found" and r.failure_reason == "no_match"
    assert len(r.attempts) >= 5 and all(a["outcome"] != "hit" for a in r.attempts if not a["source"].startswith("resolve:"))


def test_want_full_text_keeps_searching_past_short_page():
    short = "<html><body><h2>Acknowledgments</h2><p>We thank the Simons Foundation.</p></body></html>"
    long_ = "<html><body><p>" + "Results about neurons. " * 1500 + "</p><h2>Acknowledgments</h2><p>Simons Foundation.</p></body></html>"
    saved = _patched(
        title_to_doi=lambda *a, **k: ("10.1/abc", "A Paper"), openalex_lookup=lambda *a, **k: None,
        doi_to_pmcid=lambda d: None, search_pubmed=lambda q: None, search_pubmed_verified=lambda *a, **k: None,
        fetch_pmc_full_text=lambda *a, **k: None, fetch_pubmed_linkout_urls=lambda *a, **k: [],
        unpaywall_oa_url=lambda d: "https://uw.example/p",
        try_fetch_html=E._remember_url(lambda url, *a, **k: short if "uw.example" in url else
                                       long_ if "doi.org" in url else None))
    try:
        _no_network()
        ref = PaperRef(title="A Paper", year=2020, authors=["Doe, J"])
        a = pf.find_paper(ref, want="acknowledgments", config=pf.Config(paper_timeout=0))
        assert a.text_source.startswith("Unpaywall") and a.extent == "article_page", (a.text_source, a.extent)
        f = pf.find_paper(ref, want="full_text", config=pf.Config(paper_timeout=0))
        assert f.text_source.startswith("DOI page") and f.extent == "full_text", (f.text_source, f.extent)
        kept = [x for x in f.attempts if x["outcome"] == "kept"]
        assert kept and kept[0]["source"].startswith("Unpaywall")     # the short page was kept as a fallback, not a hit
    finally:
        _restore(saved)


def _pdf(text):
    import fitz
    d = fitz.open(); pg = d.new_page(); pg.insert_text((72, 72), text); return d.tobytes()


def test_open_access_pdf_requested_when_text_came_from_xml():
    title = "Neuronal Development Across Cortical Layers"
    good = _pdf(title + " Abstract. We study neuronal development.")
    wrong = _pdf("Completely unrelated document about quarterly sales figures and revenue")
    for pdf_bytes, expect in ((good, "saved"), (wrong, "not_available"), (b"<html>login</html>", "not_available")):
        _no_network(); _mock_pmc(XML_ACK)
        saved = _patched(unpaywall_oa_url=lambda d: "https://oa.example/p.pdf",
                         fetch_pdf_bytes=E._remember_url(lambda url, *a, **k: pdf_bytes))
        try:
            with tempfile.TemporaryDirectory() as d:
                cfg = pf.Config(cache_dir=d, save_pdf=True, paper_timeout=0)
                r = pf.find_paper(PaperRef(title=title, doi="10.1/abc", year=2020), config=cfg)
                assert r.format == "xml" and r.extent == "full_text"          # text still came from the XML
                assert r.pdf_status == expect, (expect, r.pdf_status)
                oa = [x for x in r.attempts if x["source"] == "OA PDF"]
                assert len(oa) == 1
                if expect == "saved":
                    assert Path(r.pdf_path).read_bytes()[:5] == b"%PDF-" and oa[0]["outcome"] == "hit"
                else:
                    assert not r.pdf_path and oa[0]["outcome"] in ("no_text", "no_candidate")
        finally:
            _restore(saved)


def test_publisher_pdf_only_when_no_open_access_copy():
    from paperfinder import pipeline as P
    title = "Neuronal Development Across Cortical Layers"
    good = _pdf(title + " Abstract. We study neuronal development.")
    nature = "https://www.nature.com/articles/s41467-018-0001.pdf"
    cases = [  # (OA URL, publisher_pdf flag, expected pdf_source, expected Publisher PDF outcome or None)
        ("https://oa.example/p.pdf", True, "open_access", None),      # OA copy found: publisher never asked
        (None, True, "publisher", "hit"),                             # no OA copy: publisher PDF via DOI pattern
        (None, False, "", None),                                      # no OA copy, option off: nothing
    ]
    for oa_url, flag, expect_src, expect_pub in cases:
        _no_network(); _mock_pmc(XML_ACK)
        urls = {nature: good, "https://oa.example/p.pdf": good}
        saved = _patched(unpaywall_oa_url=lambda d, u=oa_url: u, semantic_scholar_lookup=lambda *a, **k: None,
                         fetch_pdf_bytes=E._remember_url(lambda url, *a, **k: urls.get(url)))
        try:
            with tempfile.TemporaryDirectory() as d:
                cfg = pf.Config(cache_dir=d, save_pdf=True, publisher_pdf=flag, paper_timeout=0)
                r = pf.find_paper(PaperRef(title=title, doi="10.1038/s41467-018-0001", year=2020), config=cfg)
                assert r.pdf_source == expect_src, (oa_url, flag, r.pdf_source, r.attempts[-2:])
                pub = [x for x in r.attempts if x["source"] == "Publisher PDF"]
                assert [x["outcome"] for x in pub] == ([expect_pub] if expect_pub else []), pub
                assert (r.pdf_status == "saved") == bool(expect_src)
                if expect_src == "publisher":
                    assert pub[0]["url"] == nature, pub
                    assert Path(r.pdf_path).read_bytes() == good
                assert r.format == "xml"                       # the text still came from PMC either way
        finally:
            _restore(saved)
    html = ('<html><head><meta name="citation_pdf_url" content="/doi/pdf/10.1/x">'
            '<link rel="alternate" type="application/pdf" href="https://cdn.example/x.pdf"></head></html>')
    assert P._pdf_links_from_page(html, "https://pub.example/doi/full/10.1/x") == [
        "https://pub.example/doi/pdf/10.1/x", "https://cdn.example/x.pdf"]


def _long_pdf(title, pages=6):
    import fitz
    d = fitz.open()
    body = (title + ". ") + ("We measured responses in the temporo-parietal junction across many participants. " * 14)
    for _ in range(pages):
        d.new_page().insert_textbox(fitz.Rect(50, 50, 550, 800), body, fontsize=9)
    return d.tobytes()


def test_pdf_becomes_the_text_when_search_found_nothing():
    title = "Neuronal Development Across Cortical Layers"
    pdf = _long_pdf(title)
    _no_network(); _mock_pmc(XML_ACK)
    E.doi_to_pmcid = lambda d: None                    # not in PMC: every text source fails (no network)
    nature = "https://www.nature.com/articles/s41467-018-0001.pdf"
    saved = _patched(unpaywall_oa_url=lambda d: None, semantic_scholar_lookup=lambda *a, **k: None,
                     fetch_pdf_bytes=E._remember_url(lambda url, *a, **k: pdf if url == nature else None))
    try:
        with tempfile.TemporaryDirectory() as d:
            cfg = pf.Config(cache_dir=d, save_pdf=True, publisher_pdf=True, paper_timeout=0,
                            file_names="author_journal_year")
            r = pf.find_paper(PaperRef(title=title, doi="10.1038/s41467-018-0001", year=2018,
                                       authors=["Saxe, Rebecca"], journal="Nature Communications"), config=cfg)
            assert r.pdf_source == "publisher" and r.text_source == "Publisher PDF", (r.text_source, r.pdf_source)
            assert r.extent == "full_text" and r.format == "pdf" and not r.failure_reason and r.text_chars > 5000
            assert Path(r.text_path).name == "Saxe_NatureCommunications_2018.txt"
            assert Path(r.pdf_path).name == "Saxe_NatureCommunications_2018.pdf"
            assert "temporo-parietal" in Path(r.text_path).read_text()
    finally:
        _restore(saved)


def test_publisher_pdf_urls_follow_refresh_page():
    from paperfinder import pipeline as P

    class Resp:
        def __init__(self, url, text):
            self.url, self.text, self.status_code, self.headers = url, text, 200, {"content-type": "text/html"}
    pages = {
        "https://doi.org/10.1016/j.neuron.2020.01.001": Resp(
            "https://linkinghub.elsevier.com/retrieve/pii/S0896627320300011",
            '<meta http-equiv="refresh" content="2;url=/science/article/pii/S0896627320300011">'),
        "https://linkinghub.elsevier.com/science/article/pii/S0896627320300011": Resp(
            "https://www.cell.com/neuron/fulltext/S0896-6273(20)30001-1",
            '<meta name="citation_pdf_url" content="https://www.cell.com/action/showPdf?pii=S0896-6273%2820%2930001-1">'),
    }
    saved = _patched(_http_get=lambda url, **k: pages[url], _crossref_pii=lambda d: "S0896627320300011")
    try:
        urls = P.publisher_pdf_urls("10.1016/j.neuron.2020.01.001")
    finally:
        _restore(saved)
    assert urls == ["https://www.cell.com/action/showPdf?pii=S0896-6273%2820%2930001-1",
                    "https://www.sciencedirect.com/science/article/pii/S0896627320300011/pdfft?download=true"], urls


def test_store_prefers_record_with_pdf_and_retries_missing_pdf():
    from paperfinder.store import Store
    with tempfile.TemporaryDirectory() as d:
        st = Store(d)
        old = PaperResult(key="p", extent="full_text", text_source="PMC XML (PMC1)", retrieved_at="2026-01-01")
        st.append(old)
        assert st.done_keys() == {"p"} and st.done_keys(retry_missing_pdf=True) == set()
        st.append(PaperResult(key="p", extent="full_text", text_source="PMC XML (PMC1)", retrieved_at="2026-02-01",
                              pdf_status="saved", pdf_source="publisher", pdf_path="x.pdf"))
        st.append(PaperResult(key="p", extent="full_text", text_source="PMC XML (PMC1)", retrieved_at="2026-03-01",
                              pdf_status="not_available"))           # a later re-run without a PDF must not win
        assert st.load()["p"].pdf_path == "x.pdf"
        assert st.done_keys(retry_missing_pdf=True) == {"p"}


def test_oa_report_does_not_count_publisher_pdfs():
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    import oa_report
    att = lambda src: [{"source": src, "outcome": "hit"}]
    assert oa_report._pdf_source({"pdf_status": "saved", "pdf_source": "publisher"}) == "publisher"
    assert oa_report._pdf_source({"pdf_status": "saved", "attempts": att("Publisher PDF")}) == "publisher"
    assert oa_report._pdf_source({"pdf_status": "saved", "attempts": att("OA PDF")}) == "open_access"
    assert oa_report._pdf_source({"pdf_status": "not_available"}) == ""


def test_bibtex_keys_made_unique():
    from paperfinder.io import read_bibtex
    bib = """
@article{nokey, title = {Paper A}, year = {2020}}
@article{nokey, title = {Paper B}, year = {2021}}
@article{, title = {Paper C}, year = {2022}}
@article{smith2020, title = {Paper D}, year = {2020}, doi = {10.1/d}}
@article{smith2020, title = {Paper E}, year = {2017}, doi = {10.1/e}}
@article{smith2020, title = {Paper D}, year = {2020}, doi = {10.1/D}}
"""
    refs = [PaperRef.from_dict(r) for r in read_bibtex(bib)]
    keys = [r.key for r in refs]
    assert keys[3] == "smith2020" and keys[4] == "smith2020-2" and keys[5] == "smith2020", keys  # repeat of D kept
    assert "nokey" not in keys and "" not in keys
    assert len(set(keys[:5])) == 5, keys        # five different papers, five keys


def test_author_journal_year_file_names():
    from paperfinder import core
    ref = {"authors": ["Bruneau, Emile", "Saxe, Rebecca"], "journal": "Journal of Experimental Psychology: General",
           "year": 2018}
    assert core.author_journal_year(ref) == "Bruneau_JournalExperimentalPsychologyGeneral_2018"
    assert core.author_journal_year({"authors": "Gräff, J|X, Y", "journal": "", "year": None}) == "Graff_NoJournal_nd"
    with tempfile.TemporaryDirectory() as d:
        cfg = pf.Config(cache_dir=d, save_pdf=True, file_names="author_journal_year")
        pdf = {"kind": "pdf", "payload": b"%PDF-1.4 x", "url": "u"}
        paths = []
        for key in ("k1", "k2", "k1", "k3"):            # k1 and k2 clash; k1 re-run; k3 saves nothing
            r = PaperResult(key=key, ref=ref, extent="full_text")
            core._save_files(r, pdf if key != "k3" else {}, None, cfg)
            paths.append(Path(r.pdf_path).name if r.pdf_path else "")
        assert paths == ["Bruneau_JournalExperimentalPsychologyGeneral_2018.pdf",
                         "Bruneau_JournalExperimentalPsychologyGeneral_2018_2.pdf",
                         "Bruneau_JournalExperimentalPsychologyGeneral_2018.pdf", ""], paths
        assert len(list((Path(d) / "pdfs").iterdir())) == 2
        r = PaperResult(key="k4", ref=ref, extent="full_text")          # next clash after the k3 no-file paper
        core._save_files(r, pdf, None, cfg)
        assert r.pdf_path.endswith("_2018_3.pdf"), r.pdf_path



if __name__ == "__main__":
    fails = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn(); print("PASS", name)
            except Exception as exc:
                import traceback; fails += 1; print("FAIL", name, type(exc).__name__, exc); traceback.print_exc()
    sys.exit(1 if fails else 0)
