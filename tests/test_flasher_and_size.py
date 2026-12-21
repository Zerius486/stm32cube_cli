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
        f"program {elf.as_posix()} verify reset exit",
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
