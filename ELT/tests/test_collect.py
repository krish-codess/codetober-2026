"""Partial failure of the outside sources, against a real HTTP server on localhost that
misbehaves on purpose."""

import gzip
import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from mim import collect
from tests.test_parse_html import LAYOUT_2013


class _Flaky(BaseHTTPRequestHandler):
    """503 for the first `failures` requests to each path, then the real answer."""

    failures = 0
    always_down = False
    hits: dict[str, int] = {}

    def do_GET(self) -> None:
        path = self.path.split("?")[0]
        _Flaky.hits[path] = _Flaky.hits.get(path, 0) + 1
        if _Flaky.always_down or _Flaky.hits[path] <= _Flaky.failures:
            self.send_response(503)
            self.send_header("Retry-After", "0")
            self.end_headers()
            return
        if path == "/cdx":
            body = json.dumps(
                [["timestamp", "original"],
                 ["20160105000000", "http://x/chipotle-prices/"],
                 ["20160220000000", "http://x/chipotle-prices/"],  # same quarter: not fetched
                 ["20160702000000", "http://x/chipotle-prices/"]]
            ).encode()  # fmt: skip
        elif path == "/fred":
            body = b"observation_date,CUUR0000SEFV\n2016-01-01,260.1\n2016-02-01,\n"
        else:
            body = LAYOUT_2013
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Flaky)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    _Flaky.failures, _Flaky.always_down, _Flaky.hits = 0, False, {}

    real_session = collect.http_session

    def session(s):  # the collector only mounts https; point it at the local server
        sess = real_session(s)
        sess.mount("http://", sess.get_adapter("https://"))
        return sess

    chains = tmp_path / "chains.csv"
    chains.write_text(
        "restaurant_key,restaurant_name,cuisine,url_path\nchipotle,Chipotle,mexican,x/chipotle-prices/\n"
    )
    monkeypatch.setattr(collect, "http_session", session)
    monkeypatch.setattr(collect, "CDX", f"{base}/cdx")
    monkeypatch.setattr(collect, "WAYBACK", f"{base}/web")
    monkeypatch.setattr(collect, "FRED", f"{base}/fred")
    monkeypatch.setattr(collect, "CHAINS", chains)
    monkeypatch.setattr(collect, "cpi_series", lambda: ["CUUR0000SEFV"])
    monkeypatch.setenv("MIM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MIM_WAYBACK_MIN_INTERVAL_S", "0")
    monkeypatch.setenv("MIM_HTTP_RETRIES", "3")
    # urllib3 sleeps backoff_factor * 2^n between retries; keep the test fast
    monkeypatch.setattr("urllib3.util.retry.Retry.get_backoff_time", lambda self: 0)
    yield tmp_path / "data"
    server.shutdown()


def test_first_capture_of_each_quarter_is_fetched_parsed_and_landed(source: Path) -> None:
    stats = collect.collect_wayback()
    assert stats == {"fetched": 2, "cached": 0, "failed": 0, "landed": 2, "unparsed": 0, "lines": 6}
    landed = sorted((source / "landing" / "menus" / "wayback").rglob("*.jsonl.gz"))
    assert [p.parent.name for p in landed] == ["2016-01", "2016-07"]
    first = json.loads(gzip.decompress(landed[0].read_bytes()).splitlines()[0])
    assert first["restaurant_key"] == "chipotle" and first["item_name"] == "Burrito (Chicken)"
    assert first["captured_at"] == "2016-01-05T00:00:00+00:00" and first["price_text"] == "$6.50"
    # raw bytes are kept exactly as received
    assert (
        source / "raw_html" / "wayback" / "chipotle" / "20160105000000.bin"
    ).read_bytes() == LAYOUT_2013


def test_transient_503s_are_retried_and_the_run_succeeds(source: Path) -> None:
    _Flaky.failures = 2  # every URL fails twice before answering
    stats = collect.collect_wayback()
    assert stats["fetched"] == 2 and stats["failed"] == 0
    assert _Flaky.hits["/cdx"] == 3


def test_a_rerun_fetches_nothing_and_lands_nothing_new(source: Path) -> None:
    collect.collect_wayback()
    hits_before = dict(_Flaky.hits)
    stats = collect.collect_wayback()
    assert stats["fetched"] == 0 and stats["cached"] == 2 and stats["landed"] == 0
    assert {k: v for k, v in _Flaky.hits.items() if k != "/cdx"} == {
        k: v for k, v in hits_before.items() if k != "/cdx"
    }


def test_an_archive_that_stays_down_is_given_up_on_after_a_capped_number_of_retries(
    source: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _Flaky.always_down = True
    stats = collect.collect_wayback()  # one chain: its index cannot be read, so it is skipped
    assert stats["failed"] == 1 and stats["fetched"] == 0
    assert _Flaky.hits["/cdx"] == 4  # 1 attempt + MIM_HTTP_RETRIES, then it gives up

    # several failures in a row mean the archive is down, not one page: stop and say so
    monkeypatch.setattr(collect, "MAX_CONSECUTIVE_FAILURES", 1)
    with pytest.raises(collect.SourceDown, match="Re-run later"):
        collect.collect_wayback()


def test_cpi_lands_by_content_hash_and_fails_loudly_only_when_everything_fails(
    source: Path,
) -> None:
    assert collect.collect_cpi() == {"landed": 1, "unchanged": 0, "failed": 0}
    assert collect.collect_cpi() == {"landed": 0, "unchanged": 1, "failed": 0}
    _Flaky.always_down = True
    with pytest.raises(collect.SourceDown):
        collect.collect_cpi()
