from __future__ import annotations

from pathlib import Path

import pytest

from fleet9p import apps


def test_parse_apps_ignores_header_and_columns() -> None:
    text = (
        "schema=app\n"
        "\tcol=name\n"
        "\tcol=dis\n\n"
        "name=media\n"
        "title=Media Player\n"
        "dis=files\n"
        "mode=once\n\n"
        "name=clock\n"
        "dis=/dis/wada/clock.dis\n"
        "mode=service\n"
        "snap=time\n\n"
        "# end\n"
    )
    records = apps.parse_apps(text)
    assert [record["name"] for record in records] == ["media", "clock"]
    assert records[0]["title"] == "Media Player"
    assert records[1]["snap"] == "time"


def test_add_app_to_empty_registry() -> None:
    text = apps.add_app("", "weather", "/dis/wada/weather.dis",
                        title="Weather", snap="weather.status")
    assert text == (
        "schema=app\n\n"
        "name=weather\n"
        "title=Weather\n"
        "dis=/dis/wada/weather.dis\n"
        "mode=once\n"
        "snap=weather.status\n"
    )
    assert apps.parse_apps(text)[0]["name"] == "weather"


def test_add_app_preserves_marker_and_existing_entries() -> None:
    original = (
        "schema=app\n\n"
        "name=clock\n"
        "dis=/dis/wada/clock.dis\n"
        "mode=service\n"
        "snap=time\n\n"
        "# end\n"
    )
    text = apps.add_app(original, "weather", "/dis/wada/weather.dis")
    assert text.index("name=clock") < text.index("name=weather")
    assert text.rstrip().endswith("# end")
    assert [record["name"] for record in apps.parse_apps(text)] == [
        "clock", "weather"]


def test_duplicate_requires_force() -> None:
    text = apps.add_app("", "weather", "/dis/wada/weather.dis")
    with pytest.raises(apps.AppError):
        apps.add_app(text, "weather", "/dis/wada/other.dis")
    text = apps.add_app(text, "weather", "/dis/wada/other.dis",
                        title="Other", force=True)
    records = apps.parse_apps(text)
    assert len(records) == 1
    assert records[0]["dis"] == "/dis/wada/other.dis"
    assert records[0]["title"] == "Other"


def test_remove_app() -> None:
    text = apps.add_app("", "weather", "/dis/wada/weather.dis")
    text = apps.add_app(text, "clock", "/dis/wada/clock.dis")
    text, removed = apps.remove_app(text, "weather")
    assert removed is True
    assert [record["name"] for record in apps.parse_apps(text)] == ["clock"]
    same, removed = apps.remove_app(text, "missing")
    assert removed is False
    assert same == text


def test_validation() -> None:
    for name in ("../evil", "a/b", "", "-bad"):
        with pytest.raises(apps.AppError):
            apps.add_app("", name, "/dis/wada/x.dis")
    with pytest.raises(apps.AppError):
        apps.add_app("", "weather", "")
    with pytest.raises(apps.AppError):
        apps.add_app("", "weather", "/x.dis", mode="later")
    with pytest.raises(apps.AppError):
        apps.add_app("", "weather", "/x.dis", title="x" * 48)


def test_default_registry_env(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "apps"
    monkeypatch.setenv("FLEET_APPS", str(path))
    assert apps.default_registry() == path


def test_push_dis_without_adb(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "weather.dis"
    source.write_text("x")
    monkeypatch.setattr(apps.shutil, "which", lambda _: None)
    with pytest.raises(apps.AppError):
        apps.push_dis(source)


def test_push_dis_uses_adb(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "weather.dis"
    source.write_text("x")
    calls: list[list[str]] = []

    class Result:
        returncode = 0
        stderr = ""

    def fake_run(command, **kwargs):
        calls.append(command)
        return Result()

    monkeypatch.setattr(apps.shutil, "which", lambda _: "/usr/bin/adb")
    monkeypatch.setattr(apps.subprocess, "run", fake_run)
    dis = apps.push_dis(source, device="serial", remote_dir="/data/x")
    assert dis == "/dis/wada/weather.dis"
    assert calls[0][:2] == ["/usr/bin/adb", "-s"]
    assert calls[0][2] == "serial"
    assert calls[0][3] == "push"
    assert calls[0][4] == str(source)
    assert calls[0][5] == "/data/x/weather.dis"
    assert calls[1][-3:] == ["chmod", "644", "/data/x/weather.dis"]


def test_push_dis_stages_and_uses_su(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "weather.dis"
    source.write_text("x")
    calls: list[list[str]] = []

    class Result:
        def __init__(self, code: int, stderr: str = "") -> None:
            self.returncode = code
            self.stderr = stderr

    results = iter((Result(1, "denied"), Result(0), Result(0)))

    def fake_run(command, **kwargs):
        calls.append(command)
        return next(results)

    monkeypatch.setattr(apps.shutil, "which", lambda _: "/usr/bin/adb")
    monkeypatch.setattr(apps.subprocess, "run", fake_run)
    dis = apps.push_dis(source, remote_dir="/data/x")
    assert dis == "/dis/wada/weather.dis"
    assert calls[0][-1] == "/data/x/weather.dis"
    assert calls[1][-1] == "/data/local/tmp/weather.dis.new"
    assert calls[2][-1].startswith('su -c "mkdir -p ')
    assert "cp /data/local/tmp/weather.dis.new /data/x/weather.dis" in calls[2][-1]
    assert "chmod 644 /data/x/weather.dis" in calls[2][-1]
    assert "rm -f /data/local/tmp/weather.dis.new" in calls[2][-1]
