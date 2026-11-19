from __future__ import annotations

import asyncio
from pathlib import Path

from fleet9p.agent import Agent


def _agent(tmp_path: Path) -> Agent:
    return Agent(tmp_path / "manifest.pod", tmp_path / "fleetd.sock",
                 tmp_path / "state")


def _capture(agent: Agent) -> dict:
    captured: dict = {}

    async def fake_apply(name: str, text: str):
        agent._prepare_pod(name, text)
        captured["name"] = name
        captured["text"] = text
        return None

    agent.apply_pod = fake_apply  # type: ignore[method-assign]
    return captured


def test_create_tile_writes_data_tree_and_pod(tmp_path: Path) -> None:
    agent = _agent(tmp_path)
    captured = _capture(agent)

    asyncio.run(agent.create_tile(
        "weather", title="weather now", content="18° clear\nwind 4km/h\n",
        files={"today": "18° clear\n", "forecast/tomorrow": "20° sun\n"},
        context="", ttl_seconds=60))

    root = tmp_path / "state" / "tiles" / "weather" / "data"
    assert (root / "weather" / "status").read_text() == "18° clear\n"
    assert (root / "weather" / "index").read_text() == "18° clear\nwind 4km/h\n"
    assert (root / "weather" / "today").read_text() == "18° clear\n"
    assert (root / "weather" / "forecast" / "tomorrow").read_text() == "20° sun\n"

    text = captured["text"]
    assert captured["name"] == "weather"
    assert "app.title=Weather now" in text
    assert "app.snap=fleet/weather/status" in text
    assert "app.managed=tile" in text
    assert "app.expires=" in text
    assert "runtime=process" in text
    assert "command=" in text and "u9fs" in text and str(root) in text
    assert "health.path=weather/status" in text
    assert "/dis/export.dis" not in text


def test_create_launcher_tile_has_no_replicas(tmp_path: Path) -> None:
    agent = _agent(tmp_path)
    captured = _capture(agent)

    asyncio.run(agent.create_tile(
        "radio", title="Radio", mode="once", dis="/dis/wada/radio.dis",
        replicas=0))

    text = captured["text"]
    assert "replicas=0" in text
    assert "app.dis=/dis/wada/radio.dis" in text
    assert "app.mode=once" in text
    assert "app.managed=tile" in text
    assert "data=" not in text


def test_create_tile_rejects_bad_paths_and_names(tmp_path: Path) -> None:
    agent = _agent(tmp_path)
    _capture(agent)

    for name in ("../evil", "a/b", ""):
        try:
            asyncio.run(agent.create_tile(name, content="x"))
        except ValueError:
            pass
        else:
            raise AssertionError(f"accepted name {name!r}")

    try:
        asyncio.run(agent.create_tile("ok", files={"../escape": "x"}))
    except ValueError:
        pass
    else:
        raise AssertionError("accepted a path escape")
