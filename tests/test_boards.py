"""Tests for built-in board presets and scaffold generation."""

from __future__ import annotations

from pathlib import Path

import pytest

from stm32cube_cli.boards import get_board_preset, list_board_presets
from stm32cube_cli.chip_db import ChipInfo, MemoryRegion, get_chip_info, validate_pins
from stm32cube_cli.clock_solver import solve_clock
from stm32cube_cli.config import ClockConfig, load_config
from stm32cube_cli.generator import init_project
from stm32cube_cli.paths import get_chips_cache_dir


def _minimal_chip_for_board(board) -> ChipInfo:
    series = board.mcu[5:7].lower()
    fam = f"STM32{series.upper()}"
    core = "cm7" if series == "h7" else ("cm3" if series == "f1" else "cm4")
    return ChipInfo(
        name=board.mcu,
        family=fam,
        line=board.mcu[:9],
        core_name=core,
        memory_regions=[
            MemoryRegion("FLASH", "flash", 0x08000000, 524288),
            MemoryRegion("SRAM", "ram", 0x20000000, 131072),
        ],
        peripherals={},
        interrupts={},
    )


def test_all_board_presets_valid_config_and_clock(tmp_path: Path, monkeypatch) -> None:
    from stm32cube_cli import generator as gen_mod

    presets = list_board_presets()
    assert len(presets) == 8

    for b in presets:
        chip = _minimal_chip_for_board(b)
        monkeypatch.setattr(gen_mod, "get_chip_info_safe", lambda _mcu, offline=False, c=chip: c)
        proj = tmp_path / b.id
        init_project(
            target_dir=proj,
            name=b.id,
            mcu=b.mcu,
            clock_source=b.clock_source,
            hse_hz=b.hse_hz,
            sysclk_hz=b.sysclk_hz,
            board=b,
        )
        cfg = load_config(proj / "stm32.toml")
        assert cfg.project.mcu == b.mcu
        assert cfg.console.target == b.console_uart
        assert cfg.peripherals.gpio["led"].pin == b.led_pin
        assert cfg.peripherals.uart[b.console_uart].tx == b.console_tx
        assert cfg.peripherals.uart[b.console_uart].rx == b.console_rx

        clk = solve_clock(chip, ClockConfig(source=cfg.clock.source, hse_hz=cfg.clock.hse_hz, sysclk_hz=cfg.clock.sysclk_hz))
        assert clk.error_hz == 0

    with pytest.raises(ValueError, match="Did you mean:.*weact-h723vg"):
        get_board_preset("weact-h723")


@pytest.mark.skipif(
    not (get_chips_cache_dir() / "STM32H723VG.json").is_file(),
    reason="STM32H723VG chip metadata not cached",
)
def test_weact_h723vg_preset_pins_validate_against_real_chip(tmp_path: Path) -> None:
    b = get_board_preset("weact-h723vg")
    proj = tmp_path / "weact"
    init_project(
        target_dir=proj,
        name="weact",
        mcu=b.mcu,
        clock_source=b.clock_source,
        hse_hz=b.hse_hz,
        sysclk_hz=b.sysclk_hz,
        board=b,
        offline=True,
    )
    cfg = load_config(proj / "stm32.toml")
    chip = get_chip_info("STM32H723VG", offline=True)
    validate_pins(chip, cfg)
