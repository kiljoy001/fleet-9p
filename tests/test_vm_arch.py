"""The runtime=9vm pod is host-architecture specific: the x86 runner
boots the Inferno guest with a tap and a disk image, the ARM64 runner
boots the Harvey Image and exports the pod directory over virtio-9P."""

from pathlib import Path

import pytest

from fleet9p.agent import ServiceConfig, image_arch, normalized_arch, vm_launch
from fleet9p.podfile import parse_text


def arm64_image(path: Path) -> None:
    head = bytearray(64)
    head[56:60] = b"ARM\x64"
    path.write_bytes(head)


def elf32_x86(path: Path) -> None:
    head = bytearray(64)
    head[:4] = b"\x7fELF"
    head[4] = 1                              # 32-bit
    head[18:20] = (3).to_bytes(2, "little")  # EM_386
    path.write_bytes(head)


def cfg(**kw) -> ServiceConfig:
    return ServiceConfig(name="p", replicas=1, base_port=5700, **kw)


def test_arch_normalisation() -> None:
    assert normalized_arch("aarch64") == "arm64"
    assert normalized_arch("arm64") == "arm64"
    assert normalized_arch("x86_64") == "x86"
    assert normalized_arch("i686") == "x86"


def test_image_arch(tmp_path: Path) -> None:
    a = tmp_path / "harvey.img"
    arm64_image(a)
    x = tmp_path / "ipc.elf"
    elf32_x86(x)
    assert image_arch(str(a)) == "arm64"
    assert image_arch(str(x)) == "x86"
    assert image_arch(str(tmp_path / "missing")) == "unknown"


def test_arm64_command(tmp_path: Path) -> None:
    img = tmp_path / "harvey.img"
    arm64_image(img)
    argv = vm_launch(cfg(vm_kernel=str(img), vm_smp=4), "arm64", tmp_path, 5700,
                     tap="f0x0")
    assert argv[0].endswith("9vm-arm64")
    assert argv[argv.index("-smp") + 1] == "4"
    assert argv[argv.index("-tag") + 1] == "host9p"
    assert argv[argv.index("-net-tap") + 1] == "f0x0"
    assert "-r" in argv
    assert "-disk" not in argv          # no root image on the ARM64 runner
    assert argv[-1] == str(img)


def test_x86_command(tmp_path: Path) -> None:
    img = tmp_path / "ipc.elf"
    elf32_x86(img)
    argv = vm_launch(cfg(vm_kernel=str(img)), "x86", tmp_path, 5700,
                     tap="ft0", image=tmp_path / "root.img")
    assert argv[0].endswith("/9vm")
    assert argv[argv.index("-net-tap") + 1] == "ft0"
    assert "-disk" in argv
    assert "-smp" not in argv


def test_known_mismatch_is_rejected(tmp_path: Path) -> None:
    img = tmp_path / "ipc.elf"
    elf32_x86(img)
    with pytest.raises(ValueError, match="needs an arm64 guest image"):
        vm_launch(cfg(vm_kernel=str(img)), "arm64", tmp_path, 5700)


def test_unknown_image_is_left_to_the_runner(tmp_path: Path) -> None:
    img = tmp_path / "odd.bin"
    img.write_bytes(b"not an image")
    argv = vm_launch(cfg(vm_kernel=str(img)), "arm64", tmp_path, 5700)
    assert argv[-1] == str(img)


def test_explicit_vm_bin_wins(tmp_path: Path) -> None:
    img = tmp_path / "harvey.img"
    arm64_image(img)
    argv = vm_launch(cfg(vm_kernel=str(img), vm_bin="/opt/vm"), "arm64",
                     tmp_path, 5700)
    assert argv[0] == "/opt/vm"


def test_podfile_parses_vm_smp() -> None:
    cfgp = parse_text("name=p\nbase_port=5700\nvm.smp=4\n", "t.pod")
    item = cfgp["services"]["p"]
    assert item["vm_smp"] == 4
    assert item["vm_bin"] is None
