"""The main footer wraps between entries on narrow screens instead of overflowing."""

from __future__ import annotations

import pytest

from blocktop.ui.app import BlocktopApp, FooterKey  # type: ignore[attr-defined]


async def _keys(app: BlocktopApp):  # type: ignore[no-untyped-def]
    return [k for k in app.screen.query(FooterKey) if k.display]


@pytest.mark.parametrize("width", [160, 100, 70, 50, 30])
async def test_footer_entries_never_split_or_overflow(make_env, width: int) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    env.conn().close()
    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(width, 40)) as pilot:
        await pilot.pause()
        keys = await _keys(app)
        assert keys
        for k in keys:  # every entry fully inside the screen: none cut or off the right edge
            r = k.region
            assert r.x >= 0
            assert r.right <= width, (k.action, r, width)
        footer = keys[0].parent
        assert footer is not None
        rows = {k.region.y for k in keys}
        assert footer.region.height == len(rows) == max(rows) - min(rows) + 1


async def test_footer_is_one_row_when_wide(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    env.conn().close()
    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(200, 40)) as pilot:
        await pilot.pause()
        assert len({k.region.y for k in await _keys(app)}) == 1


async def test_footer_wraps_when_narrow(make_env) -> None:  # type: ignore[no-untyped-def]
    env = make_env()
    env.conn().close()
    app = BlocktopApp(env.cfg)
    async with app.run_test(size=(50, 40)) as pilot:
        await pilot.pause()
        assert len({k.region.y for k in await _keys(app)}) > 1
