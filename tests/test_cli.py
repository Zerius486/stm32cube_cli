"""Tests for CLI output formatting, Rich markup escaping, and check command."""

from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from stm32cube_cli import cli as cli_mod
from stm32cube_cli.config import ProjectConfig, Stm32Config
from stm32cube_cli.clock_solver import solve_clock
from stm32cube_cli.chip_db import ChipInfo, MemoryRegion
from stm32cube_cli.flasher import ProbeSummary
from stm32cube_cli.generator import CheckResult
from stm32cube_cli.ioc_importer import IocImportResult

runner = CliRunner()


def test_gen_error_escapes_rich_markup(tmp_path: Path, monkeypatch) -> None:
    def _boom(root: Path, refresh_packs: bool = False):
        raise ValueError("FDCAN1 timing mismatch; fix by adjusting [clock] / pllq values")

    monkeypatch.setattr(cli_mod, "generate_project", _boom)
    result = runner.invoke(cli_mod.app, ["gen", "--dir", str(tmp_path)])
    assert result.exit_code == 1
    assert "[clock]" in result.output


def test_import_ioc_warnings_escape_rich_markup(tmp_path: Path, monkeypatch) -> None:
    ioc_file = tmp_path / "board.ioc"
    ioc_file.write_text("Mcu.Name=STM32H723VG\n", encoding="utf-8")

    fake_res = IocImportResult(
        config=Stm32Config(project=ProjectConfig(name="demo", mcu="STM32H723VG")),
        toml_text="",
        warnings=["FDCAN1 mismatch; remove manual timing or set [clock].pllq."],
        summary={
            "mcu": "STM32H723VG",
            "timebase": "SysTick",
            "rtos": "none",
            "gpio": 0,
            "uart": 0,
            "spi": 0,
            "i2c": 0,
            "tim": 0,
            "can": 1,
            "adc": 0,
            "dma": 0,
        },
    )
    monkeypatch.setattr(cli_mod, "import_ioc_to_dir", lambda *a, **kw: fake_res)
    result = runner.invoke(cli_mod.app, ["import-ioc", str(ioc_file), "-o", str(tmp_path / "stm32.toml")])
    assert result.exit_code == 0
    assert "[clock].pllq" in result.output


def test_probe_list_preserves_brackets(monkeypatch) -> None:
    fake_summary = ProbeSummary(
        swd_probes=["[0]: CMSIS-DAP [0483:374e]"],
        dfu_devices=["Found DFU: [0483:df11] ver=2200"],
        serial_ports=[("/dev/ttyACM0", "STMicroelectronics [STLink]")],
    )
    monkeypatch.setattr(cli_mod, "list_probes", lambda: fake_summary)
    result = runner.invoke(cli_mod.app, ["probe", "list"])
    assert result.exit_code == 0
    assert "[0483:374e]" in result.output
    assert "[0483:df11]" in result.output
    assert "[STLink]" in result.output


def test_check_command_renders_summary_tables(tmp_path: Path, monkeypatch) -> None:
    chip = ChipInfo(
        name="STM32H723VG",
        family="STM32H7",
        line="STM32H723/733",
        core_name="cm7",
        memory_regions=[
            MemoryRegion("FLASH", "flash", 0x08000000, 1048576),
            MemoryRegion("DTCM", "ram", 0x20000000, 131072),
        ],
        peripherals={},
        interrupts={},
    )
    fake_res = CheckResult(
        chip=chip,
        clock=solve_clock(chip, Stm32Config(project=ProjectConfig(name="demo", mcu="STM32H723VG")).clock),
        periph_summary=[("FDCAN1", "FDCAN", "1000000 bps (+0.00%, SP=80.0%, PLL1Q=80.00 MHz)")],
        nvic_summary=[(2, "FDCAN1_IT0_IRQn", "can.FDCAN1")],
        dma_summary=[("DMA1_Stream0", "USART1.RX", "circular", "byte", 5)],
        warnings=["check [clock] escaped"],
    )
    monkeypatch.setattr(cli_mod, "check_project", lambda _root: fake_res)
    result = runner.invoke(cli_mod.app, ["check", "--dir", str(tmp_path)])
    assert result.exit_code == 0
    assert "Peripheral Clocks & Timing" in result.output
    assert "FDCAN1" in result.output
    assert "NVIC Priority Map" in result.output
    assert "FDCAN1_IT0_IRQn" in result.output
    assert "DMA Assignments" in result.output
    assert "DMA1_Stream0" in result.output
    assert "[clock]" in result.output
