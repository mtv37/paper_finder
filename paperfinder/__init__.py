"""paperfinder: find the text of scientific papers from title / author / year / journal / identifiers.

    from paperfinder import find_paper, PaperRef, Config
    r = find_paper(PaperRef(title="...", year=2020, authors=["Doe, Jane"]), want="full_text",
                   config=Config(email="you@example.edu", cache_dir="store"))
    r.extent, r.version, r.text_source, r.doi

See paperfinder_spec.md in the project for the design.
"""
from .affiliations import AFFILIATION_PRESETS, check_affiliations, get_affiliations, get_affiliations_many
from .core import Config, find_paper, find_papers
from .io import read_refs, write_results
from .keywords import SIMONS_CHECKS, result_text, search_result, search_text
from .models import Extent, PaperRef, PaperResult, Version, Want
from .store import Store, better

__all__ = ["Config", "find_paper", "find_papers", "read_refs", "write_results", "search_result", "search_text",
           "result_text", "SIMONS_CHECKS", "Extent", "PaperRef", "PaperResult", "Version", "Want", "Store", "better",
           "AFFILIATION_PRESETS", "check_affiliations", "get_affiliations", "get_affiliations_many"]
