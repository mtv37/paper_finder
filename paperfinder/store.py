"""JSONL store: append-only, resumable, mergeable."""
from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Iterable

from . import _engine as E
from .models import Extent, PaperResult

_EXTENT_ORDER = {Extent.FULL_TEXT.value: 0, Extent.ARTICLE_PAGE.value: 1, Extent.ABSTRACT_ONLY.value: 2,
                 Extent.METADATA_ONLY.value: 3, Extent.NOT_FOUND.value: 4}


def quality(r: PaperResult) -> tuple:
    """Smaller is better: more text > higher-priority source > a saved PDF > (ties broken by the newer record)."""
    return (_EXTENT_ORDER.get(r.extent, 5), E._source_rank(r.text_source), 0 if r.pdf_status == "saved" else 1)


def better(new: PaperResult, old: PaperResult) -> bool:
    """True if `new` should replace `old` (ties go to the newer retrieval)."""
    qn, qo = quality(new), quality(old)
    if qn != qo:
        return qn < qo
    return (new.retrieved_at or "") >= (old.retrieved_at or "")


class Store:
    """results.jsonl in `root` (plus texts/, raw/, pdfs/ written by find_paper)."""

    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "results.jsonl"
        self._lock = threading.Lock()

    def append(self, result: PaperResult) -> None:
        with self._lock, open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(result.to_dict(), ensure_ascii=False) + "\n")

    def load(self) -> dict[str, PaperResult]:
        """Best record per key (later lines win ties)."""
        best: dict[str, PaperResult] = {}
        if not self.path.exists():
            return best
        with open(self.path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = PaperResult.from_dict(json.loads(line))
                except (ValueError, TypeError):
                    continue          # a half-written last line after an interrupted run
                if r.key not in best or better(r, best[r.key]):
                    best[r.key] = r
        return best

    def done_keys(self, retry_not_found: bool = False, retry_extents: Iterable[str] = (),
                  retry_missing_pdf: bool = False) -> set[str]:
        """Keys to skip on a resumed run. retry_missing_pdf re-runs every paper that has no saved PDF."""
        retry = set(retry_extents)
        if retry_not_found:
            retry.add(Extent.NOT_FOUND.value)
        return {k for k, r in self.load().items()
                if r.extent not in retry and not (retry_missing_pdf and r.pdf_status != "saved")}

    def merge_from(self, other: "Store | str | Path") -> int:
        """Fold another run's records in, keeping the better one per key. Returns how many were replaced/added."""
        other = other if isinstance(other, Store) else Store(other)
        mine, changed = self.load(), 0
        for k, r in other.load().items():
            if k not in mine or better(r, mine[k]) and quality(r) != quality(mine[k]):
                self.append(r)
                changed += 1
        return changed
