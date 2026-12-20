"""Download the real source once into raw/amazon/ and record what was fetched. Raw files are immutable afterwards:
a file already listed in the manifest with a matching hash is never fetched or rewritten again."""

from __future__ import annotations

import json
import logging
import random
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

from reco.config import log
from reco.ingest import sha256

logger = logging.getLogger(__name__)

BASE = "https://mcauleylab.ucsd.edu/public_datasets/data/amazon_2023"
CATEGORY = "Sports_and_Outdoors"
FILES = {
    f"interactions-{CATEGORY}.csv.gz": f"{BASE}/benchmark/0core/rating_only/{CATEGORY}.csv.gz",
    f"meta-{CATEGORY}.jsonl.gz": f"{BASE}/raw/meta_categories/meta_{CATEGORY}.jsonl.gz",
}
MAX_ATTEMPTS = 6


def _download(url: str, dest: Path) -> None:
    """Resumable download with capped exponential backoff and jitter."""
    part = dest.with_suffix(dest.suffix + ".part")
    for attempt in range(1, MAX_ATTEMPTS + 1):
        have = part.stat().st_size if part.exists() else 0
        req = urllib.request.Request(url, headers={"Range": f"bytes={have}-"} if have else {})
        try:
            with (
                urllib.request.urlopen(req, timeout=60) as r,
                part.open("ab" if have and r.status == 206 else "wb") as f,
            ):  # noqa: S310
                while block := r.read(1 << 20):
                    f.write(block)
            part.replace(dest)
            return
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            if attempt == MAX_ATTEMPTS:
                raise
            delay = min(60.0, 2.0**attempt) * (0.5 + random.random() / 2)  # noqa: S311 - jitter, not crypto
            log(logger, "fetch: retrying", url=url, attempt=attempt, delay_s=round(delay, 1), error=str(e))
            time.sleep(delay)


def run(raw_dir: Path) -> dict[str, dict[str, str | int]]:
    raw_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = raw_dir / "MANIFEST.json"
    manifest: dict[str, dict[str, str | int]] = json.loads(manifest_path.read_text()) if manifest_path.exists() else {}
    for name, url in FILES.items():
        dest = raw_dir / name
        entry = manifest.get(name)
        if entry and dest.exists():
            if sha256(dest) != entry["sha256"]:
                raise SystemExit(f"{dest} no longer matches its recorded sha256; raw files must not change")
            continue
        if not dest.exists():
            log(logger, "fetch: downloading", url=url)
            _download(url, dest)
        manifest[name] = {
            "url": url,
            "sha256": sha256(dest),
            "bytes": dest.stat().st_size,
            "fetched_at": datetime.now(UTC).isoformat(timespec="seconds"),
        }
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8", newline="\n")
    return manifest
