"""Agent icon themes — the /agents route, and the contract each theme directory must satisfy.

The icons are the UI's only signal that an agent is ACTUALLY WORKING a card, so the failure that
matters is a silent one: a role whose art 404s paints nothing, and nothing is indistinguishable
from an idle board. The route tests cover the serving half; the directory tests cover the half
that has burned us before — art landing on disk in a shape the page cannot ask for.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageSequence

from kanban_pro.api import _AGENTS_DIR, _ICON_MEDIA, create_app


@pytest.fixture
def client() -> TestClient:
    return TestClient(create_app())


def _themes() -> list[Path]:
    return sorted(d for d in _AGENTS_DIR.iterdir() if d.is_dir())


def _icons() -> list[Path]:
    return sorted(f for d in _themes() for f in d.iterdir() if f.suffix.lstrip(".") in _ICON_MEDIA)


def test_there_are_themes_to_choose_between() -> None:
    """The picker is pointless with one theme, and the whole feature is a setting. Guard the
    premise so deleting a theme directory fails here rather than emptying a dropdown."""
    names = {d.name for d in _themes()}
    assert {"line", "animals"} <= names, f"expected both shipped themes, found {names}"


def test_every_icon_on_disk_is_actually_servable(client: TestClient) -> None:
    """Walk what is THERE rather than a hand-listed set: a hand-listed set is the thing that
    goes stale when someone drops a new theme in, and it would pass while the art 404s."""
    icons = _icons()
    assert len(icons) >= 17, f"suspiciously few icons ({len(icons)}) — did a theme lose its art?"
    for path in icons:
        route = f"/agents/{path.parent.name}/{path.name}"
        response = client.get(route)
        assert response.status_code == 200, f"{route} did not serve"
        assert response.headers["content-type"] == _ICON_MEDIA[path.suffix.lstrip(".")]
        assert response.content == path.read_bytes(), f"{route} served something else"


def test_animated_art_is_never_cached_by_the_browser(client: TestClient) -> None:
    """A swapped icon file once kept serving the OLD art for an hour behind max-age=3600 — the
    new set landed on disk and the browser refused to show it. Revalidate every time."""
    response = client.get("/agents/animals/reviewer.webp")
    assert response.headers["cache-control"] == "no-cache"


def test_every_animated_webp_has_a_still_for_reduced_motion() -> None:
    """Nothing can pause an animated WebP once it is decoding in an <img>, so the page honours
    prefers-reduced-motion by asking for a DIFFERENT file (`<slug>-still.webp`). If that sibling
    is missing the request 404s and the icon vanishes — a reader who asked for less motion would
    get no icon at all rather than a still one. The line theme needs none: its SVGs carry their
    own prefers-reduced-motion rule."""
    animated = [
        f
        for f in (_AGENTS_DIR / "animals").iterdir()
        if f.suffix == ".webp" and not f.stem.endswith("-still")
    ]
    assert animated, "the animals theme has no animated art"
    missing = [f.name for f in animated if not f.with_name(f"{f.stem}-still.webp").is_file()]
    assert not missing, f"animated art with no still sibling: {missing}"


def test_the_loop_is_seamless_and_the_still_is_the_frame_it_rests_on() -> None:
    """These play forever beside a running agent, so a visible jump at the wrap would be a tic on
    screen all day. The set is authored with the last frame identical to the first; assert it,
    because a re-encode that breaks it is invisible in a screenshot and obvious in motion."""
    for path in sorted((_AGENTS_DIR / "animals").glob("*.webp")):
        if path.stem.endswith("-still"):
            continue
        with Image.open(path) as im:
            frames = [f.convert("RGB").tobytes() for f in ImageSequence.Iterator(im)]
        assert len(frames) > 1, f"{path.name} is not animated"
        assert frames[-1] == frames[0], f"{path.name} does not loop cleanly"
        with Image.open(path.with_name(f"{path.stem}-still.webp")) as still:
            assert still.size == (128, 128), f"{path.name} still is the wrong size"


@pytest.mark.parametrize(
    "route",
    [
        "/agents/animals/nope.webp",  # no such name
        "/agents/nope/reviewer.webp",  # no such theme
        "/agents/line/reviewer.png",  # extension outside the whitelist
        "/agents/line/reviewer.webp",  # right name, wrong medium for that theme
        "/agents/..%2f..%2fapi/board.svg",  # traversal through the theme segment
        "/agents/line/..%2f..%2fboard.svg",  # traversal through the name segment
    ],
)
def test_an_icon_request_cannot_reach_past_its_theme_directory(
    client: TestClient, route: str
) -> None:
    """`theme` and `name` are both untrusted path segments. Checking only the file's own parent
    would leave `theme` free to climb out of the icon directory entirely."""
    assert client.get(route).status_code == 404
