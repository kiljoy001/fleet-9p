from pathlib import Path

from fleet9p.podfile import load_pods, parse_text, set_replicas


def test_blank_lines_comments_and_dotted_keys(tmp_path: Path) -> None:
    text = """# a pod with section spacing
schema=fleet
kind=pod
name=payload
replicas=2

runtime=9vm
base_port=5750
listen_host=0.0.0.0

vm.bin=/x/9vm
vm.ram=512
network.bridge=br0
health.path=status
"""
    data = parse_text(text, "test.pod")
    cfg = data["services"]["payload"]
    assert cfg["runtime"] == "9vm"
    assert cfg["replicas"] == 2
    assert cfg["vm_bin"] == "/x/9vm"
    assert cfg["vm_ram"] == 512
    assert cfg["network"]["bridge"] == "br0"
    assert cfg["health"]["path"] == "status"


def test_document_separator_and_replica_rewrite() -> None:
    text = """name=a
replicas=2
base_port=5700

---

name=b
replicas=1
base_port=5701
"""
    data = parse_text(text)
    assert set(data["services"]) == {"a", "b"}
    rewritten = set_replicas(text, "b", 4)
    assert "name=b\nreplicas=4" in rewritten
    assert "name=a\nreplicas=2" in rewritten
    assert "replicas=4" not in rewritten.split("---")[0]


def test_app_tile_metadata() -> None:
    text = """name=calendar
base_port=5760
app.title=Calendar
app.dis=calendar
app.snap=fleet/calendar.status
app.context=calendar:
"""
    cfg = parse_text(text)["services"]["calendar"]
    assert cfg["app"] == {
        "title": "Calendar",
        "dis": "calendar",
        "mode": "service",
        "snap": "fleet/calendar.status",
        "context": "calendar:",
        "expires": None,
        "managed": None,
    }


def test_empty_pod_directory_is_allowed_when_requested(tmp_path: Path) -> None:
    raw, sources = load_pods(tmp_path, allow_empty=True)
    assert raw == {"services": {}}
    assert sources == {}


def test_directory_pods(tmp_path: Path) -> None:
    (tmp_path / "a.pod").write_text("name=a\nbase_port=5700\n")
    (tmp_path / "b.txt").write_text(
        "name=b\nbase_port=5701\nhealth.path=status\n")
    raw, sources = load_pods(tmp_path)
    assert set(raw["services"]) == {"a", "b"}
    assert sources["a"].name == "a.pod"
    assert sources["b"].name == "b.txt"
