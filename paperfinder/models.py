"""Data models for paperfinder: PaperRef (input), PaperResult (output), enums."""
from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Optional


class Want(str, Enum):
    ACKNOWLEDGMENTS = "acknowledgments"   # stop at the first funding/acknowledgment section
    FULL_TEXT = "full_text"               # accept and keep the paper's full text
    IDENTIFY = "identify"                 # resolve identifiers only; fetch no text


class Extent(str, Enum):
    FULL_TEXT = "full_text"
    ARTICLE_PAGE = "article_page"         # page text; may be a landing page that shows acknowledgments
    ABSTRACT_ONLY = "abstract_only"
    METADATA_ONLY = "metadata_only"       # grant IDs / agencies only
    NOT_FOUND = "not_found"


class Version(str, Enum):
    PUBLISHED = "published"
    PREPRINT = "preprint"
    UNKNOWN = "unknown"


def _fold(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9 ]+", " ", s)


def _authors_list(authors) -> list[str]:
    if not authors:
        return []
    if isinstance(authors, str):
        return [a.strip() for a in authors.split("|") if a.strip()]
    return [str(a).strip() for a in authors if str(a).strip()]


@dataclass
class PaperRef:
    """What is known about a paper. Everything except identifying info is optional."""
    title: str = ""
    authors: list = field(default_factory=list)   # ["Surname, Given", ...] or "A|B" string
    year: Optional[int] = None
    journal: str = ""
    publisher: str = ""
    doi: str = ""
    pmid: str = ""
    pmcid: str = ""
    arxiv_id: str = ""
    pub_list_url: str = ""
    key: str = ""                                  # caller's own ID, carried through unchanged
    extra: dict = field(default_factory=dict)      # caller's other columns, carried through

    def __post_init__(self):
        self.authors = _authors_list(self.authors)
        try:
            self.year = int(float(self.year)) if self.year not in (None, "", "nan") else None
        except (TypeError, ValueError):
            self.year = None
        self.doi = re.sub(r"^https?://(dx\.)?doi\.org/", "", str(self.doi or "").strip(), flags=re.I)
        m = re.match(r"10\.\d{4,9}/\S+", self.doi)
        if m:                                       # drop trailing notes: "10.3390/x (journal article id ...)"
            self.doi = m.group(0).rstrip(".,;")
        if not self.key:
            self.key = self.make_key()

    @property
    def first_author_surname(self) -> str:
        if not self.authors:
            return ""
        return _fold(self.authors[0].split(",")[0]).replace(" ", "")

    def make_key(self) -> str:
        """Stable key: normalized title + year + first author (or the DOI/PMID if there is no title)."""
        basis = " ".join(_fold(self.title).split())
        if not basis:
            basis = (self.doi or self.pmcid or self.pmid or self.arxiv_id).lower()
        h = hashlib.sha1(f"{basis}|{self.year or ''}|{self.first_author_surname}".encode()).hexdigest()
        return h[:12]

    @property
    def authors_str(self) -> str:
        return "|".join(self.authors)

    @classmethod
    def from_dict(cls, d: dict) -> "PaperRef":
        names = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in d.items() if k in names})


@dataclass
class PaperResult:
    key: str = ""
    # identity
    resolved_id: str = ""
    doi: str = ""
    pmid: str = ""
    pmcid: str = ""
    matched_title: str = ""
    # how much we got
    extent: str = Extent.NOT_FOUND.value
    extent_basis: str = ""            # "measured" (length of captured text) or "inferred" (from the source name)
    version: str = Version.UNKNOWN.value
    format: str = ""                  # xml | html | pdf | metadata
    # provenance
    text_source: str = "not found"
    url: str = ""
    retrieved_at: str = ""
    network: str = ""
    hosts_tried: list = field(default_factory=list)
    attempts: list = field(default_factory=list)   # one entry per source tried: source, outcome, url, ms, detail, via
    # match confidence
    verification: str = ""            # by_identifier | title_year_author | title_year | title_author | title_only
    match_notes: str = ""
    failure_reason: str = ""          # no_match | matched_no_text | timeout   (only when not found)
    # text
    sections: dict = field(default_factory=dict)
    text_path: str = ""
    raw_path: str = ""
    pdf_path: str = ""
    pdf_status: str = ""              # saved | not_pdf | not_requested | not_available
    pdf_source: str = ""              # open_access | publisher | text_source  (only when pdf_status == saved)
    text_chars: int = 0
    can_prove_absence: bool = False
    # authors and where they were (Config.affiliations): [{"name", "affiliations", "institutions", "sources"}]
    authors_affiliations: list = field(default_factory=list)
    affiliation_sources: list = field(default_factory=list)   # sources that gave affiliation text
    # carried through from the input
    ref: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "PaperResult":
        names = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in d.items() if k in names})

    @property
    def found(self) -> bool:
        return self.extent != Extent.NOT_FOUND.value
