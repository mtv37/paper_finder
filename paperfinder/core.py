"""find_paper / find_papers: the public entry points."""
from __future__ import annotations

import json
import os
import re
import threading
import unicodedata
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Optional

from . import _engine as E
from . import pipeline as P
from .models import Extent, PaperRef, PaperResult, Version, Want


@dataclass
class Config:
    email: str = ""                  # contact email (Crossref/OpenAlex/Unpaywall polite pool); or PAPERFINDER_EMAIL
    workers: int = 3
    paper_timeout: float = 150.0     # seconds per paper; 0 = no limit
    cache_dir: Optional[str] = None  # store directory (texts/, raw/, pdfs/); None = keep nothing on disk
    save_text: bool = True           # write full text to texts/<key>.txt (needs cache_dir)
    save_raw: bool = False           # write the raw XML/HTML/PDF source to raw/<key>.<ext>
    save_pdf: bool = False           # write the PDF to pdfs/<key>.pdf when the source was a PDF
    network: str = ""                # free-text label of where this ran (e.g. "MIT", "BU")
    file_names: str = "key"          # "key" (<key>.pdf) or "author_journal_year" (Surname_Journal_2020.pdf)
    publisher_pdf: bool = False      # with save_pdf: if no open-access PDF, download the publisher's PDF using
                                     # this network's access (logged as "Publisher PDF"; never counted as open access)
    pdf_budget: float = 90.0         # seconds for the PDF downloads, on top of paper_timeout; 0 = no limit
    affiliations: bool = False       # also collect author affiliations (OpenAlex + DOI landing page, Crossref fallback)
    affiliation_sources: tuple = ("openalex", "landing_page", "crossref")


_config_lock = threading.Lock()
_configured: Optional[tuple] = None


def configure(config: Config) -> None:
    """Push the settings into the engine (its settings are process-wide)."""
    global _configured
    email = config.email or os.environ.get("PAPERFINDER_EMAIL", "")
    sig = (email, config.paper_timeout)
    with _config_lock:
        if sig == _configured:
            return
        E.CONTACT_EMAIL = email
        E.HEADERS["User-Agent"] = (f"paperfinder/1.0 (mailto:{email}; research tool)" if email
                                   else "paperfinder/1.0 (research tool)")
        E.PAPER_TIMEOUT = config.paper_timeout
        _configured = sig


def _identifiers(ref: PaperRef) -> list[str]:
    ids = []
    if ref.doi:
        ids.append(ref.doi)
    if ref.pmcid:
        ids.append(ref.pmcid)
    if ref.pmid:
        ids.append(ref.pmid)
    if ref.title:
        ids.append(ref.title)
    return ids


def _rank(cand: Optional[P.Candidate]) -> int:
    return 10_000 if cand is None else E._source_rank(cand.text_source)


def find_paper(ref: PaperRef | dict, want: str | Want = Want.ACKNOWLEDGMENTS,
               config: Optional[Config] = None) -> PaperResult:
    """Find one paper's text. Never raises for lookup failures: returns extent='not_found'.

    Each identifier the reference carries (DOI, PMCID, PMID, title) is tried in that order through the
    source pipeline until one satisfies `want`; the best candidate over all of them is reported."""
    config = config or Config()
    configure(config)
    ref = ref if isinstance(ref, PaperRef) else PaperRef.from_dict(ref)
    want = Want(want)
    out = PaperResult(key=ref.key, ref={k: v for k, v in ref.__dict__.items() if k != "extra"} | dict(ref.extra),
                      network=config.network, retrieved_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    ids = _identifiers(ref)
    if not ids:
        out.failure_reason = "no_match"
        out.match_notes = "no title or identifier given"
        return out

    E._tls.deadline = time.monotonic() + config.paper_timeout if config.paper_timeout > 0 else None
    best: Optional[tuple] = None          # (ctx, candidate)
    last_ctx: Optional[P.Ctx] = None
    attempts: list[dict] = []
    hosts: set = set()
    timed_out = False
    try:
        for ident in ids:
            try:
                ctx = P.run_pipeline(ident, ref.authors_str, ref.pub_list_url, ref.publisher or ref.journal,
                                     ref.year, want)
            except Exception as exc:       # the pipeline itself failed: record it, try the next identifier
                out.match_notes = f"error: {type(exc).__name__}: {exc}"[:200]
                attempts.append({"source": "pipeline", "outcome": "error", "url": "", "ms": 0,
                                 "detail": out.match_notes, "via": E.detect_id_type(ident)})
                continue
            last_ctx = ctx
            attempts += [dict(a.to_dict(), via=ctx.id_type) for a in ctx.attempts]
            hosts.update(ctx.hosts)
            timed_out = timed_out or ctx.timed_out
            cand = P.best_candidate(ctx)
            if cand is not None and (best is None or _rank(cand) < _rank(best[1])):
                best = (ctx, cand)
            elif best is None and (last_ctx.doi or last_ctx.resolved_id):
                best = (ctx, None)         # identified but no text: still report what was resolved
            if ctx.satisfied:
                break
        pdf = None
        pdf_source = ""
        if config.save_pdf and config.cache_dir:
            have_pdf = best and best[1] and (best[1].payload or {}).get("kind") == "pdf"
            if not have_pdf:
                src_ctx = best[0] if best else last_ctx
                title = ref.title or (src_ctx.title if src_ctx else "")
                if src_ctx is not None and title:
                    # The PDF downloads get their own time budget: a long search must not starve them.
                    E._tls.deadline = time.monotonic() + config.pdf_budget if config.pdf_budget > 0 else None
                    E._tls.capture = {}
                    try:
                        pdf, att = P.fetch_oa_pdf(src_ctx, title)
                        attempts.append(dict(att.to_dict(), via="oa_pdf"))
                        if pdf:
                            pdf_source = "open_access"
                        elif config.publisher_pdf:
                            pdf, att = P.fetch_publisher_pdf(src_ctx, title)
                            attempts.append(dict(att.to_dict(), via="publisher_pdf"))
                            pdf_source = "publisher" if pdf else ""
                    finally:
                        E._tls.capture = None
    finally:
        E._tls.deadline = None

    out.attempts = attempts
    out.hosts_tried = sorted(hosts)
    if best is None:
        out.failure_reason = "timeout" if timed_out else "no_match"
        out.pdf_status = "not_requested" if not config.save_pdf else "not_available"
        if pdf:
            _save_files(out, {}, pdf, config)
            _set_pdf_source(out, {}, pdf_source)
            _text_from_pdf(out, pdf, pdf_source, config)
        _add_affiliations(out, ref, config)
        return out
    ctx, cand = best
    out.resolved_id, out.doi, out.matched_title = ctx.resolved_id, ctx.doi or "", ctx.title
    out.pmid = ctx.resolved_id[5:] if ctx.resolved_id.startswith("PMID:") else (ref.pmid or "")
    out.pmcid = ctx.pmcid or ref.pmcid or ""
    good = (cand.payload or {}) if cand else {}
    if cand is None:
        out.text_source = "not found"
        out.extent, out.extent_basis, out.version, out.text_chars = Extent.NOT_FOUND.value, "", Version.UNKNOWN.value, 0
    else:
        out.text_source = cand.text_source
        out.sections = dict(cand.sections)
        out.extent, out.extent_basis, out.version = cand.extent, cand.extent_basis, cand.version
        out.text_chars = cand.text_chars
    if ctx.id_type != "title":
        out.verification = "by_identifier"
    else:
        have_y, have_a = bool(ref.year), bool(ref.authors)
        out.verification = ("title_year_author" if have_y and have_a else "title_year" if have_y else
                            "title_author" if have_a else "title_only")
        if ctx.verified_by:
            out.match_notes = (out.match_notes + "; " if out.match_notes else "") + f"title matched via {ctx.verified_by}"
    out.format = ({"xml": "xml", "html": "html", "pdf": "pdf"}.get(good.get("kind", ""), "") if good
                  else ("metadata" if out.extent in (Extent.METADATA_ONLY.value, Extent.ABSTRACT_ONLY.value) else ""))
    out.url = good.get("url", "")
    out.can_prove_absence = out.extent in (Extent.FULL_TEXT.value, Extent.ARTICLE_PAGE.value) and bool(out.sections or good)
    if out.extent == Extent.NOT_FOUND.value:
        out.failure_reason = ("timeout" if timed_out else
                              "matched_no_text" if (out.doi or out.resolved_id) else "no_match")
    _save_files(out, good, pdf, config)
    _set_pdf_source(out, good, pdf_source)
    if pdf:
        _text_from_pdf(out, pdf, pdf_source, config)
    _add_affiliations(out, ref, config)
    return out


def _add_affiliations(out: PaperResult, ref: PaperRef, config: Config) -> None:
    """Config.affiliations: fill authors_affiliations from the resolved (or given) DOI. Never raises."""
    doi = out.doi or ref.doi
    if not config.affiliations or not doi:
        return
    from .affiliations import get_affiliations
    t0 = time.monotonic()
    try:
        res = get_affiliations(doi, config.affiliation_sources)
        out.authors_affiliations, out.affiliation_sources = res["authors"], res["sources_used"]
        outcome = "hit" if res["sources_used"] else "no_text"
        detail = ", ".join(res["sources_used"]) or "no affiliation text"
    except Exception as exc:
        outcome, detail = "error", f"{type(exc).__name__}: {exc}"[:200]
    out.attempts.append({"source": "Affiliations", "outcome": outcome, "url": "https://doi.org/" + doi,
                         "ms": int((time.monotonic() - t0) * 1000), "detail": detail, "via": "doi"})


_MIN_PDF_TEXT = 5000     # characters: less than this is a cover page or a scan without a text layer


def _text_from_pdf(out: PaperResult, pdf: dict, pdf_source: str, config: Config) -> None:
    """When the search found less than the full text but a PDF was downloaded (open-access or publisher), the PDF
    becomes the text source: extent full_text, format pdf, text saved like any other."""
    if out.extent == Extent.FULL_TEXT.value or out.pdf_status != "saved":
        return
    text = E.payload_to_text("pdf", pdf["payload"])
    if len(text) < _MIN_PDF_TEXT:
        return
    out.text_source = "Publisher PDF" if pdf_source == "publisher" else "OA PDF"
    out.extent, out.extent_basis, out.format = Extent.FULL_TEXT.value, "measured", "pdf"
    out.version = Version.PUBLISHED.value if pdf_source == "publisher" else out.version
    out.url, out.text_chars, out.failure_reason, out.can_prove_absence = pdf.get("url", ""), len(text), "", True
    if config.save_text and config.cache_dir:
        p = Path(out.pdf_path).parent.parent / "texts" / (Path(out.pdf_path).stem + ".txt")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        out.text_path = str(p)


def _set_pdf_source(out: PaperResult, good: dict, pdf_source: str) -> None:
    """Where the saved PDF came from: open_access (an OA copy), publisher (this network's access), or
    text_source (the source that gave the text was itself a PDF: see text_source / url)."""
    if out.pdf_status != "saved":
        out.pdf_source = ""
    elif good and good.get("kind") == "pdf":
        out.pdf_source = "text_source"
    else:
        out.pdf_source = pdf_source


def _sections_from_text(funding_text: str) -> dict:
    """Engine format is '[Heading]\\nbody\\n\\n[Heading2]\\nbody' -> {heading: body}."""
    sections: dict = {}
    if not funding_text:
        return sections
    import re
    for m in re.finditer(r"^\[(.+?)\]\n(.*?)(?=\n\n\[|\Z)", funding_text, flags=re.S | re.M):
        sections[m.group(1)] = m.group(2).strip()
    return sections or {"text": funding_text}


FILE_NAMING = ("key", "author_journal_year")
_JOURNAL_STOP = {"of", "the", "and", "for", "in", "on", "a", "an", "to", "at"}
_names_lock = threading.Lock()


def _ascii(s: str) -> str:
    return unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode()


def author_journal_year(ref: dict) -> str:
    """Surname_Journal_Year from the reference, e.g. Bruneau_JournalExperimentalPsychologyGeneral_2018."""
    authors = ref.get("authors") or []
    if isinstance(authors, str):
        authors = [a for a in authors.split("|") if a.strip()]
    surname = re.sub(r"[^A-Za-z0-9]", "", _ascii(authors[0].split(",")[0])) if authors else ""
    words = re.findall(r"[A-Za-z0-9]+", _ascii(ref.get("journal", "")))
    journal = "".join(w if w.isupper() else w[:1].upper() + w[1:] for w in words if w.lower() not in _JOURNAL_STOP)
    return f"{surname or 'Anon'}_{journal[:40] or 'NoJournal'}_{ref.get('year') or 'nd'}"


def _file_base(out: PaperResult, config: Config) -> str:
    """The file name stem for this paper's saved files. With author_journal_year, names are recorded per paper in
    <cache_dir>/file_names.json: the same paper keeps its name on re-runs, and a different paper whose name would
    clash gets _2, _3, ... so nothing is overwritten."""
    if config.file_names != "author_journal_year":
        return out.key
    index_path = Path(config.cache_dir) / "file_names.json"
    with _names_lock:
        try:
            index = json.loads(index_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            index = {}
        if out.key in index:
            return index[out.key]
        base = author_journal_year(out.ref or {})
        taken = set(index.values())
        name, n = base, 1
        while name in taken:
            n += 1
            name = f"{base}_{n}"
        index[out.key] = name
        index_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = index_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(index, indent=1, ensure_ascii=False), encoding="utf-8")
        tmp.replace(index_path)
        return name


def _save_files(out: PaperResult, good: dict, oa_pdf: Optional[dict], config: Config) -> None:
    out.pdf_status = "not_requested"
    if not config.cache_dir:
        return
    root = Path(config.cache_dir)
    _base: list = []

    def stem() -> str:                     # reserve a file name only when a file is actually written
        if not _base:
            _base.append(_file_base(out, config))
        return _base[0]
    if good and config.save_text and out.extent in (Extent.FULL_TEXT.value, Extent.ARTICLE_PAGE.value):
        text = E.payload_to_text(good["kind"], good["payload"])
        if text:
            p = root / "texts" / f"{stem()}.txt"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8")
            out.text_path = str(p)
    if good and config.save_raw and good["kind"] in ("xml", "html"):
        p = root / "raw" / f"{stem()}.{good['kind']}"
        p.parent.mkdir(parents=True, exist_ok=True)
        data = good["payload"]
        p.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
        out.raw_path = str(p)
    if config.save_pdf:
        src = good if good and good.get("kind") == "pdf" else oa_pdf
        if src:
            data = src["payload"]
            if isinstance(data, bytes) and data[:5] == b"%PDF-":
                p = root / "pdfs" / f"{stem()}.pdf"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(data)
                out.pdf_path, out.pdf_status = str(p), "saved"
                if not out.url:
                    out.url = src.get("url", "")
            else:
                out.pdf_status = "not_pdf"
        else:
            out.pdf_status = "not_available"


def find_papers(refs: Iterable[PaperRef | dict], want: str | Want = Want.ACKNOWLEDGMENTS,
                config: Optional[Config] = None, skip_keys: Optional[set] = None,
                on_result: Optional[Callable[[PaperResult], None]] = None) -> list[PaperResult]:
    """Find many papers concurrently. `on_result` is called (in the caller's thread) as each finishes,
    which is where a store writes a record: that makes long runs resumable. `skip_keys` skips done papers."""
    config = config or Config()
    refs = [r if isinstance(r, PaperRef) else PaperRef.from_dict(r) for r in refs]
    seen, todo = set(skip_keys or ()), []
    for r in refs:                       # duplicates (same key) are searched once
        if r.key not in seen:
            seen.add(r.key)
            todo.append(r)
    results: list[PaperResult] = []
    with ThreadPoolExecutor(max_workers=max(1, config.workers)) as ex:
        futs = {ex.submit(find_paper, r, want, config): r for r in todo}
        for fut in as_completed(futs):
            res = fut.result()
            results.append(res)
            if on_result:
                on_result(res)
    return results
