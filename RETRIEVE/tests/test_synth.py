"""The generator is deterministic to the byte, so re-running `tant seed` re-ingests nothing."""

import hashlib
from pathlib import Path

from tant import synth


def _hashes(root: Path) -> dict[str, str]:
    return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file()}  # fmt: skip


def test_two_runs_write_identical_bytes(tmp_path: Path) -> None:
    synth.generate(tmp_path / "a", seed=7)
    synth.generate(tmp_path / "b", seed=7)
    a, b = _hashes(tmp_path / "a"), _hashes(tmp_path / "b")
    assert any(name.endswith(".xlsx") for name in a)
    assert a == b
