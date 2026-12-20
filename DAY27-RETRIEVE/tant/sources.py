"""The real inputs, pinned by URL and SHA-256. A download that does not hash to the pinned value is refused:
it is not the data the committed measurements describe. Each publisher had its own way to say no (SEC and BLS
reject scripted requests outright), so these are the publishers that serve files to a plain HTTP client."""

from __future__ import annotations

import hashlib
import logging
import time
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path

from tant.config import log

logger = logging.getLogger("tant.sources")
USER_AGENT = "Mozilla/5.0 (compatible; tant-retrieve/0.1; table QA research)"
RETRY_DELAYS = (1.0, 3.0, 9.0)


@dataclass(frozen=True)
class Source:
    name: str
    url: str
    sha256: str
    dataset: str


REAL = [
    Source("NST-EST2024-POP.xlsx", "https://www2.census.gov/programs-surveys/popest/tables/2020-2024/state/totals/NST-EST2024-POP.xlsx",
           "4a98cd464d3f9e122e74b47b38f1584e78e9077f4b36be1cabf7a79ab5942852", "census"),
    # The previous vintage of the same table: ingested after the 2024 one, it must not become current.
    Source("NST-EST2023-POP.xlsx", "https://www2.census.gov/programs-surveys/popest/tables/2020-2023/state/totals/NST-EST2023-POP.xlsx",
           "aec49456a006a06bdaba1ec90f032e0412617da40cdda26709074fbc6bb528e6", "census"),
    Source("NST-EST2024-COMP.xlsx", "https://www2.census.gov/programs-surveys/popest/tables/2020-2024/state/totals/NST-EST2024-COMP.xlsx",
           "c482e5de4334f19d4ec1c0cd50714b2d72cfda1972ad2b38fbda8bd40cb0aa83", "census"),
    Source("h08.xlsx", "https://www2.census.gov/programs-surveys/cps/tables/time-series/historical-income-households/h08.xlsx",
           "5cd4278aafb9852f9527bc03eadc43df03616000adce4799083fc3a48be313b2", "census"),
    Source("omb-hist-1-1.xlsx", "https://www.govinfo.gov/content/pkg/BUDGET-2025-TAB/xls/BUDGET-2025-TAB-2-1.xlsx",
           "ea5f4e9ddabbc0acf12803bfc455093f17d7d7b9e95d261187ce0820731799c0", "omb"),
    Source("omb-hist-2-1.xlsx", "https://www.govinfo.gov/content/pkg/BUDGET-2025-TAB/xls/BUDGET-2025-TAB-3-1.xlsx",
           "e25c92d1632ce05ed5c488749cb8fc1993025e465415fc769f184bcd2336ca7c", "omb"),
    Source("omb-hist-6-1.xlsx", "https://www.govinfo.gov/content/pkg/BUDGET-2025-TAB/xls/BUDGET-2025-TAB-7-1.xlsx",
           "fd3176c259ce88aba9a82a891d0d96afb2b275b3ff29d6ada08afb5f04120b4a", "omb"),
]  # fmt: skip
WTQ = Source("WikiTableQuestions-1.0.2-compact.zip",
             "https://github.com/ppasupat/WikiTableQuestions/releases/download/v1.0.2/WikiTableQuestions-1.0.2-compact.zip",
             "7c9ca7cc1ccd75fe4be0255b44be63f7b566761005f4ee6ce67e51c129d8b085", "wtq")  # fmt: skip


class SourceError(Exception):
    pass


def fetch(src: Source, dest_dir: Path) -> Path:
    """Download once (a verified copy is reused), retrying transient failures with capped backoff."""
    dest = dest_dir / src.name
    if dest.exists() and hashlib.sha256(dest.read_bytes()).hexdigest() == src.sha256:
        return dest
    dest_dir.mkdir(parents=True, exist_ok=True)
    last: Exception | None = None
    data: bytes | None = None
    for attempt, delay in enumerate((0.0, *RETRY_DELAYS)):
        time.sleep(delay)
        try:
            req = urllib.request.Request(src.url, headers={"User-Agent": USER_AGENT})  # noqa: S310 - fixed https URLs
            with urllib.request.urlopen(req, timeout=60) as resp:  # noqa: S310
                data = resp.read()
            break
        except (urllib.error.URLError, TimeoutError) as exc:
            last = exc
            code = getattr(exc, "code", None)
            log(logger, "download failed", level=logging.WARNING, source=src.name, attempt=attempt + 1, error=str(exc))
            if code is not None and 400 <= code < 500 and code != 429:
                break  # refused, not flaky: retrying will not help
    if data is None:
        raise SourceError(f"{src.name}: download failed ({last})")
    digest = hashlib.sha256(data).hexdigest()
    if digest != src.sha256:
        raise SourceError(f"{src.name}: sha256 {digest} is not the pinned {src.sha256}; the publisher changed the file")
    tmp = dest.with_suffix(".part")
    tmp.write_bytes(data)
    tmp.replace(dest)
    return dest


def wtq_tables(dest_dir: Path) -> Path:
    """The WikiTableQuestions CSV tables and question files, unpacked once. Returns the dataset root."""
    root = dest_dir / "WikiTableQuestions"
    if not (root / "data" / "pristine-unseen-tables.tsv").exists():
        archive = fetch(WTQ, dest_dir)
        with zipfile.ZipFile(archive) as zf:
            for info in zf.infolist():
                name = info.filename
                if ".." in Path(name).parts or Path(name).is_absolute():
                    raise SourceError(f"unsafe path in archive: {name}")
                if name.endswith((".csv", ".tsv", "README.md")):
                    zf.extract(info, dest_dir)
    return root
