"""Tests for deterministic PLL and bus clock solver across STM32 families."""

from stm32cube_cli.chip_db import ChipInfo, MemoryRegion
from stm32cube_cli.clock_solver import solve_clock
from stm32cube_cli.config import ClockConfig


def _dummy_chip(name: str, family: str, core: str) -> ChipInfo:
    return ChipInfo(
        name=name,
        family=family,
        line=family,
        core_name=core,
        memory_regions=[
            MemoryRegion("FLASH", "flash", 0x08000000, 512 * 1024),
            MemoryRegion("RAM", "ram", 0x20000000, 128 * 1024),
        ],
        peripherals={},
        interrupts={},
    )


def test_solve_h723_default_480mhz() -> None:
    chip = _dummy_chip("STM32H723ZG", "STM32H7", "cm7")
    sol = solve_clock(chip, ClockConfig(source="hse", hse_hz=25_000_000))
    assert sol.sysclk_hz == 480_000_000
    assert sol.hclk_hz == 240_000_000
    assert sol.pclk1_hz == 120_000_000
    assert sol.pclk2_hz == 120_000_000
    assert (sol.input_hz * sol.plln) / (sol.pllm * sol.pllq) == 80_000_000
    assert sol.flash_latency == 3


def test_solve_h723_explicit_550mhz() -> None:
    chip = _dummy_chip("STM32H723ZG", "STM32H7", "cm7")
    sol = solve_clock(chip, ClockConfig(source="hse", hse_hz=25_000_000, sysclk_hz=550_000_000))
    assert sol.sysclk_hz == 550_000_000
    assert sol.hclk_hz == 275_000_000
    assert sol.pclk1_hz == 137_500_000
    assert sol.pclk2_hz == 137_500_000
    assert sol.flash_latency == 3


def test_solve_h7a3_default_280mhz() -> None:
    chip = _dummy_chip("STM32H7A3VI", "STM32H7", "cm7")
    sol = solve_clock(chip, ClockConfig(source="hse", hse_hz=25_000_000))
    assert sol.sysclk_hz == 280_000_000


def test_solve_h743_480mhz() -> None:
    chip = _dummy_chip("STM32H743VI", "STM32H7", "cm7")
    sol = solve_clock(chip, ClockConfig(source="hse", hse_hz=25_000_000))
    assert sol.sysclk_hz == 480_000_000
    assert sol.hclk_hz == 240_000_000
    assert sol.pllp >= 2 and sol.pllp % 2 == 0
    assert sol.flash_latency == 4


def test_solve_f407_168mhz() -> None:
    chip = _dummy_chip("STM32F407VG", "STM32F4", "cm4")
    sol = solve_clock(chip, ClockConfig(source="hse", hse_hz=8_000_000, sysclk_hz=168_000_000))
    assert sol.sysclk_hz == 168_000_000
    assert sol.hclk_hz == 168_000_000
    assert sol.pclk1_hz <= 42_000_000
    assert sol.pclk2_hz <= 84_000_000
    assert sol.flash_latency == 5


def test_solve_g431_170mhz() -> None:
    chip = _dummy_chip("STM32G431CB", "STM32G4", "cm4")
    sol = solve_clock(chip, ClockConfig(source="hse", hse_hz=24_000_000))
    assert sol.sysclk_hz == 170_000_000
    assert sol.vos_scale == "PWR_REGULATOR_VOLTAGE_SCALE1_BOOST"
    assert sol.flash_latency == 4


def test_solve_f103_72mhz() -> None:
    chip = _dummy_chip("STM32F103C8", "STM32F1", "cm3")
    sol = solve_clock(chip, ClockConfig(source="hse", hse_hz=8_000_000, sysclk_hz=72_000_000))
    assert sol.sysclk_hz == 72_000_000
    assert sol.pllmul == 9
    assert sol.pclk1_hz == 36_000_000
    assert sol.flash_latency == 2


def test_manual_override_respected() -> None:
    chip = _dummy_chip("STM32H723ZG", "STM32H7", "cm7")
    sol = solve_clock(chip, ClockConfig(source="hse", hse_hz=25_000_000, pllm=5, plln=192, pllp=2))
    assert sol.pllm == 5
    assert sol.plln == 192
    assert sol.pllp == 2
    assert sol.sysclk_hz == 480_000_000
