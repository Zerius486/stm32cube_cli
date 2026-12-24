"""Tests for flasher command construction and ELF/LD size parsing."""

import io
import socket
from pathlib import Path

import pytest

from stm32cube_cli.flasher import _wait_for_tcp_port, build_erase_argv, build_flash_argv, build_reset_argv
from stm32cube_cli.size_analyzer import parse_ld_memory_regions, parse_nm_output, parse_size_a_output


def test_flasher_argv_builders(tmp_path: Path) -> None:
    elf = tmp_path / "app.elf"
    bin_file = tmp_path / "app.bin"
    elf.write_bytes(b"ELF")
    bin_file.write_bytes(b"BIN")

    assert build_flash_argv("probe-rs", elf, mcu="STM32H723ZG", speed_khz=4000, verify=True) == [
        "probe-rs",
        "download",
        "--chip",
        "STM32H723ZG",
        "--speed",
        "4000",
        "--verify",
        str(elf),
    ]
    assert build_flash_argv("probe-rs", bin_file, mcu="STM32H723ZG", address=0x08000000) == [
        "probe-rs",
        "download",
        "--chip",
        "STM32H723ZG",
        "--speed",
        "4000",
        "--binary-format",
        "bin",
        "--base-address",
        "0x08000000",
        str(bin_file),
    ]
    assert build_flash_argv("openocd", elf, mcu="STM32F407VG", probe="stlink", verify=True) == [
        "openocd",
        "-f",
        "interface/stlink.cfg",
        "-f",
        "target/stm32f4x.cfg",
        "-c",
        f'program "{elf.as_posix()}" verify reset exit',
    ]
    assert build_flash_argv("pyocd", elf, mcu="STM32G431CB", speed_khz=2000) == [
        "pyocd",
        "flash",
        "-f",
        "2000k",
        "-t",
        "stm32g431cb",
        str(elf),
    ]
    assert build_flash_argv("dfu", bin_file, address=0x08000000) == [
        "dfu-util",
        "-a",
        "0",
        "-d",
        "0483:df11",
        "-s",
        "0x08000000:leave",
        "-D",
        str(bin_file),
    ]
    assert build_reset_argv("probe-rs", mcu="STM32H723ZG") == ["probe-rs", "reset", "--chip", "STM32H723ZG"]
    assert build_erase_argv("pyocd", mcu="STM32H723ZG") == ["pyocd", "erase", "--chip", "-t", "stm32h723zg"]


def test_size_parsers(tmp_path: Path) -> None:
    size_out = """app.elf  :
section             size        addr
.isr_vector          648   134217728
.text              12400   134218376
.data                128   536870912
.bss                2048   536871040
.debug_info        50000           0
Total              65224
"""
    secs = parse_size_a_output(size_out)
    assert len(secs) == 5
    assert secs[0].name == ".isr_vector" and secs[0].addr == 0x08000000

    nm_out = """20000010 00000512 B g_rx_buf
08001200 00001024 T HAL_RCC_OscConfig
"""
    syms = parse_nm_output(nm_out, limit=5)
    assert syms[0].name == "HAL_RCC_OscConfig" and syms[0].size == 1024

    ld_file = tmp_path / "STM32H723XG_FLASH.ld"
    ld_file.write_text(
        """
MEMORY
{
  FLASH (rx)    : ORIGIN = 0x08000000, LENGTH = 1024K
  DTCMRAM (xrw) : ORIGIN = 0x20000000, LENGTH = 128K
  RAM_D1 (xrw)  : ORIGIN = 0x24000000, LENGTH = 320K
}
""",
        encoding="utf-8",
    )
    regs = parse_ld_memory_regions(ld_file)
    assert [(r.name, r.kind, r.size) for r in regs] == [
        ("FLASH", "flash", 1024 * 1024),
        ("DTCMRAM", "ram", 128 * 1024),
        ("RAM_D1", "ram", 320 * 1024),
    ]


def test_wait_for_tcp_port_ready_and_early_exit() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        assert _wait_for_tcp_port("127.0.0.1", port, timeout_s=1.0) is True

    class _DeadProc:
        returncode = 2
        stderr = io.StringIO("probe open failed")

        def poll(self):
            return self.returncode

    with pytest.raises(RuntimeError, match="probe open failed"):
        _wait_for_tcp_port("127.0.0.1", 1, timeout_s=1.0, proc=_DeadProc())  # type: ignore[arg-type]


def test_resolve_memory_regions_nested_ld_and_no_fake_fallback(tmp_path: Path, monkeypatch) -> None:
    import subprocess
    from stm32cube_cli import size_analyzer as sa_mod

    # Empty project does NOT fabricate 1MB FLASH / 512KB RAM
    empty = tmp_path / "empty"
    empty.mkdir()
    assert sa_mod._resolve_memory_regions(empty) == []

    # Nested linker script outside build/ is discovered; build/*.ld is ignored
    nested = tmp_path / "nested"
    (nested / "build" / "Debug").mkdir(parents=True)
    (nested / "linker").mkdir(parents=True)
    (nested / "build" / "Debug" / "ignored.ld").write_text(
        "MEMORY {\n  FLASH (rx) : ORIGIN = 0x08000000, LENGTH = 256K\n}\n",
        encoding="utf-8",
    )
    (nested / "linker" / "app.ld").write_text(
        "MEMORY {\n  FLASH (rx) : ORIGIN = 0x08000000, LENGTH = 512K\n  RAM (xrw) : ORIGIN = 0x20000000, LENGTH = 128K\n}\n",
        encoding="utf-8",
    )
    regs = sa_mod._resolve_memory_regions(nested)
    assert [(r.name, r.size) for r in regs] == [("FLASH", 512 * 1024), ("RAM", 128 * 1024)]

    # Verify nm is invoked with -C for C++ demangling
    calls: list[list[str]] = []

    def _fake_run(argv, **kw):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    elf = nested / "app.elf"
    elf.write_bytes(b"ELF")
    monkeypatch.setattr(sa_mod.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(sa_mod.subprocess, "run", _fake_run)
    sa_mod.analyze_elf_size(nested, elf, top_n=5)
    nm_calls = [c for c in calls if "nm" in c[0]]
    assert len(nm_calls) == 1 and "-C" in nm_calls[0]


def test_flasher_spaces_connect_under_reset_and_probe_rs_reset_failure(tmp_path: Path, monkeypatch) -> None:
    import subprocess
    from stm32cube_cli import flasher as fl_mod

    spaced_dir = tmp_path / "my board"
    spaced_dir.mkdir()
    elf = spaced_dir / "fw app.elf"
    elf.write_bytes(b"ELF")

    # OpenOCD quotes paths with spaces and passes connect_assert_srst
    o_argv = build_flash_argv("openocd", elf, mcu="STM32H723VG", connect_under_reset=True)
    assert "-c" in o_argv and "reset_config srst_only srst_nogate connect_assert_srst" in o_argv
    assert f'program "{elf.as_posix()}" reset exit' in o_argv

    # probe-rs & pyocd connect-under-reset flags
    assert "--connect-under-reset" in build_flash_argv("probe-rs", elf, mcu="STM32H723VG", connect_under_reset=True)
    py_argv = build_flash_argv("pyocd", elf, mcu="STM32H723VG", connect_under_reset=True)
    assert "-M" in py_argv and "under-reset" in py_argv

    # probe-rs reset failure raises RuntimeError
    def _fake_run(argv, **kw):
        if argv[0] == "probe-rs" and argv[1] == "reset":
            return subprocess.CompletedProcess(argv, 1)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(fl_mod.subprocess, "run", _fake_run)
    with pytest.raises(RuntimeError, match="probe-rs reset failed"):
        fl_mod.run_flash(elf, backend="probe-rs", mcu="STM32H723VG")

    # _find_gdb falls back to gdb-multiarch when arm-none-eabi-gdb is broken
    monkeypatch.setattr(
        fl_mod.shutil,
        "which",
        lambda name: f"/bin/{name}" if name in ("arm-none-eabi-gdb", "gdb-multiarch") else None,
    )
    monkeypatch.setattr(
        fl_mod.subprocess,
        "run",
        lambda argv, **kw: subprocess.CompletedProcess(argv, 127 if "arm-none-eabi-gdb" in argv[0] else 0),
    )
    assert fl_mod._find_gdb() == "/bin/gdb-multiarch"


def test_find_elf_artifact_isolated_per_preset(tmp_path: Path) -> None:
    import os
    import time
    from stm32cube_cli.builder import find_elf_artifact

    dbg_dir = tmp_path / "build" / "Debug"
    dbg_dir.mkdir(parents=True)
    old_elf = dbg_dir / "a_old.elf"
    new_elf = dbg_dir / "z_new.elf"
    old_elf.write_bytes(b"OLD")
    new_elf.write_bytes(b"NEW")

    # Without stm32.toml, prefer newest mtime
    now = time.time()
    os.utime(old_elf, (now - 10.0, now - 10.0))
    os.utime(new_elf, (now, now))
    assert find_elf_artifact(tmp_path, preset="Debug") == new_elf

    # Even if a_old.elf has a newer mtime, stm32.toml project.name takes precedence
    os.utime(old_elf, (now + 10.0, now + 10.0))
    (tmp_path / "stm32.toml").write_text(
        '[project]\nname = "z_new"\nmcu = "STM32H723VG"\n\n[clock]\nsource = "hsi"\n',
        encoding="utf-8",
    )
    assert find_elf_artifact(tmp_path, preset="Debug") == new_elf

    with pytest.raises(FileNotFoundError, match="Release"):
        find_elf_artifact(tmp_path, preset="Release")


def test_probe_id_h7_multibank_erase_and_rtt_argv(tmp_path: Path) -> None:
    from stm32cube_cli.flasher import build_rtt_attach_argv, build_rtt_run_argv

    elf = tmp_path / "app.elf"
    elf.write_bytes(b"ELF")

    # probe_id on probe-rs / pyocd / openocd
    assert "--probe" in build_flash_argv("probe-rs", elf, mcu="STM32H723VG", probe_id="001122")
    assert "001122" in build_flash_argv("probe-rs", elf, mcu="STM32H723VG", probe_id="001122")
    py_argv = build_flash_argv("pyocd", elf, mcu="STM32H723VG", probe_id="ABC123")
    assert "-u" in py_argv and "ABC123" in py_argv
    oc_argv = build_flash_argv("openocd", elf, mcu="STM32H723VG", probe_id="SER99")
    assert "adapter serial SER99" in oc_argv

    # OpenOCD H7 erase loops over all flash banks
    er_argv = build_erase_argv("openocd", mcu="STM32H743VI", probe_id="SER99")
    assert "adapter serial SER99" in er_argv
    erase_tcl = er_argv[-1]
    assert "flash list" in erase_tcl and "stm32h7x mass_erase $i" in erase_tcl

    # RTT run / attach argv
    assert build_rtt_run_argv(elf, mcu="STM32H723VG", speed_khz=8000, connect_under_reset=True, probe_id="P1") == [
        "probe-rs",
        "run",
        "--chip",
        "STM32H723VG",
        "--speed",
        "8000",
        "--probe",
        "P1",
        "--connect-under-reset",
        str(elf),
    ]
    assert build_rtt_attach_argv(elf, mcu="STM32H723VG", speed_khz=4000, probe_id="P1") == [
        "probe-rs",
        "attach",
        "--chip",
        "STM32H723VG",
        "--speed",
        "4000",
        "--probe",
        "P1",
        str(elf),
    ]


def test_clean_project_and_size_history(tmp_path: Path) -> None:
    from stm32cube_cli.builder import clean_project, update_size_history

    bdir = tmp_path / "build" / "Debug"
    gdir = tmp_path / "generated"
    bdir.mkdir(parents=True)
    gdir.mkdir()
    (bdir / "app.elf").write_bytes(b"ELF")
    (tmp_path / "compile_commands.json").write_text("[]", encoding="utf-8")

    d1 = update_size_history(bdir, {"FLASH": 1000, "RAM": 200})
    assert d1 == {}
    d2 = update_size_history(bdir, {"FLASH": 1128, "RAM": 180})
    assert d2 == {"FLASH": 128, "RAM": -20}

    removed = clean_project(tmp_path, preset="Debug", include_generated=False)
    assert bdir in removed and not bdir.exists()
    assert gdir.exists()

    removed_all = clean_project(tmp_path, preset=None, include_generated=True)
    assert gdir in removed_all and not gdir.exists()
    assert not (tmp_path / "compile_commands.json").exists()
