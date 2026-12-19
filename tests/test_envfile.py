"""envfile: byte-preserving edits of blocklists.env."""

from __future__ import annotations

import pytest

from blocktop import envfile

BASE = """# blocklists.env
# header comment

# Hagezi Pro: balanced
hagezi_pro|https://example.com/pro.txt|hagezi_pro.conf
# OISD big
oisd_big|https://example.com/oisd.txt|oisd_big.conf

# Catalog (off)
# tif|https://example.com/tif.txt|tif.conf
"""


def names(text: str) -> list[tuple[str, bool]]:
    return [(e.name, e.enabled) for e in envfile.entries(text)]


def test_entries_include_disabled_and_skip_comments() -> None:
    assert names(BASE) == [("hagezi_pro", True), ("oisd_big", True), ("tif", False)]


def test_toggle_only_touches_the_prefix() -> None:
    off = envfile.set_enabled(BASE, "oisd_big", False)
    assert off.replace("# oisd_big|", "oisd_big|") == BASE
    assert envfile.set_enabled(off, "oisd_big", True) == BASE
    assert envfile.set_enabled(BASE, "tif", True).count("# tif|") == 0


def test_edit_url_keeps_everything_else() -> None:
    out = envfile.edit(BASE, "hagezi_pro", url="https://example.com/new.txt")
    assert out == BASE.replace("pro.txt", "new.txt")


def test_edit_rejects_duplicate_output_and_bad_url() -> None:
    with pytest.raises(envfile.EnvEditError, match="already used"):
        envfile.edit(BASE, "hagezi_pro", output="oisd_big.conf")
    with pytest.raises(envfile.EnvEditError, match="url"):
        envfile.edit(BASE, "hagezi_pro", url="ftp://x")
    with pytest.raises(envfile.EnvEditError, match="unknown"):
        envfile.edit(BASE, "nope", url="https://x.example/a")


def test_add_goes_after_last_list_line_and_defaults_output() -> None:
    out = envfile.add(BASE, "new1", "https://example.com/n.txt", description="Fresh list")
    assert names(out)[-1] == ("new1", True)
    assert "# Fresh list\nnew1|https://example.com/n.txt|new1.conf\n" in out
    assert out.endswith("\n")


def test_add_rejects_duplicates_and_bad_names() -> None:
    with pytest.raises(envfile.EnvEditError, match="already exists"):
        envfile.add(BASE, "oisd_big", "https://example.com/x.txt")
    with pytest.raises(envfile.EnvEditError, match="name"):
        envfile.add(BASE, "bad name", "https://example.com/x.txt")
    with pytest.raises(envfile.EnvEditError, match="already used"):
        envfile.add(BASE, "x", "https://example.com/x.txt", "oisd_big.conf")


def test_add_to_file_without_lists() -> None:
    out = envfile.add("# only a comment\n", "a", "https://example.com/a.txt")
    assert out == "# only a comment\n\na|https://example.com/a.txt|a.conf\n"
    assert (
        envfile.add("", "a", "https://example.com/a.txt") == "a|https://example.com/a.txt|a.conf\n"
    )


def test_delete_removes_description_but_not_header() -> None:
    out = envfile.delete(BASE, "hagezi_pro")
    assert "Hagezi Pro" not in out and "pro.txt" not in out
    assert out.startswith("# blocklists.env\n# header comment\n\n")
    assert names(out) == [("oisd_big", True), ("tif", False)]


def test_delete_takes_directly_attached_comment_only() -> None:
    out = envfile.delete(BASE, "tif")  # "# Catalog (off)" is attached to it
    assert "Catalog" not in out and "tif" not in out
    spaced = BASE.replace("# Catalog (off)\n", "# Section note\n\n")
    kept = envfile.delete(spaced, "tif")
    assert "# Section note" in kept and "tif" not in kept


def test_move_swaps_with_descriptions_and_round_trips() -> None:
    down = envfile.move(BASE, "hagezi_pro", +1)
    assert [n for n, _ in names(down)][:2] == ["oisd_big", "hagezi_pro"]
    assert "# OISD big\noisd_big|" in down and "# Hagezi Pro: balanced\nhagezi_pro|" in down
    assert envfile.move(down, "hagezi_pro", -1) == BASE


def test_move_at_the_edge_is_a_noop() -> None:
    assert envfile.move(BASE, "hagezi_pro", -1) == BASE
    assert envfile.move(BASE, "tif", +1) == BASE


def test_crlf_and_no_trailing_newline_are_preserved() -> None:
    text = "a|https://example.com/a.txt|a.conf\nb|https://example.com/b.txt|b.conf"
    out = envfile.set_enabled(text, "a", False)
    assert out == "# a|https://example.com/a.txt|a.conf\nb|https://example.com/b.txt|b.conf"


def test_sha_changes_with_content() -> None:
    assert envfile.sha(BASE) != envfile.sha(envfile.set_enabled(BASE, "oisd_big", False))


@pytest.mark.parametrize(
    ("typed", "stored"),
    [
        ("dyn", "dyn.conf"),
        ("dyn.conf", "dyn.conf"),
        ("", "hagezi_dyndns.conf"),
        (" dyn ", "dyn.conf"),
    ],
)
def test_add_appends_conf_only_when_missing(typed: str, stored: str) -> None:
    new = envfile.add(BASE, "hagezi_dyndns", "https://example.com/d.txt", typed)
    added = next(e for e in envfile.entries(new) if e.name == "hagezi_dyndns")
    assert added.output == stored


def test_edit_appends_conf_to_a_new_output() -> None:
    new = envfile.edit(BASE, "oisd_big", output="oisd_two")
    assert [e.output for e in envfile.entries(new) if e.name == "oisd_big"] == ["oisd_two.conf"]
