"""Parser against the real Firewalla sample plus edge cases."""

from __future__ import annotations

from blocktop.config import DEFAULT_BLOCK_ACTIONS
from blocktop.parse import Deduper, Kind, parse_chunk, parse_line
from tests.conftest import SAMPLE, block_line

ACTIONS = frozenset(DEFAULT_BLOCK_ACTIONS.split(","))
T = 1797353713


def test_real_sample_classification() -> None:
    result = parse_chunk(SAMPLE.read_bytes(), ACTIONS, Deduper(0), cutoff_ts=0)
    assert result.lines == 22
    assert result.ignored == 4  # init x2, start of service, keytag query
    assert result.errors == 0
    assert result.blocks == 18
    first = result.events[0]
    assert (first.ts, first.domain, first.zone, first.qtype, first.client, first.action) == (
        1797353713,
        "id.rlcdn.com",
        "rlcdn.com",
        "HTTPS",
        "127.0.0.1",
        "always_null",
    )
    assert first.bucket == 1797353713 - 1797353713 % 60


def test_real_sample_dnsmasq_duplicates_collapse() -> None:
    result = parse_chunk(SAMPLE.read_bytes(), ACTIONS, Deduper(1), cutoff_ts=0)
    # 9 distinct (name, type) lookups, each logged twice by dnsmasq's double forward
    assert result.blocks == 9
    assert result.duplicates == 9


def test_non_block_local_actions_ignored() -> None:
    kind, ev = parse_line(block_line(T, "p2.example.net", action="redirect"), ACTIONS)
    assert kind is Kind.IGNORED
    assert ev is None


def test_garbage_and_truncated_lines_are_errors() -> None:
    data = b"garbage\n\x00\xff\xfe binary\n[17973537] unbound[1:0] info: short ts\n"
    result = parse_chunk(data, ACTIONS, Deduper(0), cutoff_ts=0)
    assert result.errors == 3
    assert result.error_samples and len(result.error_samples) == 3


def test_ipv6_client_and_case_normalisation() -> None:
    line = block_line(T, "Ads.Example.COM", client="2600:4041:1d8:fa00::1", zone="EXAMPLE.com")
    kind, ev = parse_line(line, ACTIONS)
    assert kind is Kind.BLOCK and ev is not None
    assert ev.client == "2600:4041:1d8:fa00::1"
    assert ev.domain == "ads.example.com"
    assert ev.zone == "example.com"


def test_retention_cutoff_drops_old_lines() -> None:
    data = (block_line(T - 100, "old.example") + block_line(T, "new.example")).encode()
    result = parse_chunk(data, ACTIONS, Deduper(0), cutoff_ts=T - 10)
    assert [e.domain for e in result.events] == ["new.example"]
    assert result.too_old == 1


def test_deduper_window_measured_from_last_counted() -> None:
    d = Deduper(1)
    lines = [block_line(T + s, "x.example", port=p) for s, p in ((0, 1), (0, 2), (1, 3), (2, 4))]
    kinds = [d.keep(parse_line(line, ACTIONS)[1]) for line in lines]  # type: ignore[arg-type]
    assert kinds == [True, False, False, True]
