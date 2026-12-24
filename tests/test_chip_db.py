"""Tests for chip_db JSON parsing, MCU normalization, pin AF lookup, and conflict checks."""

import pytest

from stm32cube_cli.chip_db import (
    ChipInfo,
    MemoryRegion,
    PeripheralInfo,
    PinMuxOption,
    normalize_mcu_name,
    parse_chip_json,
    validate_pins,
)
from stm32cube_cli.config import Stm32Config


def _sample_chip() -> ChipInfo:
    raw = {
        "name": "STM32H723ZG",
        "family": "STM32H7",
        "line": "STM32H723/733",
        "packages": [{"name": "LQFP144"}],
        "memory": [
            [
                {"name": "ITCM", "kind": "ram", "address": 0x00000000, "size": 65536},
                {"name": "BANK_1", "kind": "flash", "address": 0x08000000, "size": 1048576},
                {"name": "DTCM", "kind": "ram", "address": 0x20000000, "size": 131072},
                {"name": "AXISRAM", "kind": "ram", "address": 0x24000000, "size": 327680},
            ]
        ],
        "cores": [
            {
                "name": "cm7",
                "interrupts": [{"name": "USART1", "number": 37}, {"name": "EXTI15_10", "number": 40}],
                "peripherals": [
                    {
                        "name": "USART1",
                        "address": 0x40011000,
                        "registers": {"kind": "usart", "version": "v4", "block": "USART"},
                        "rcc": {"enable": {"register": "APB2ENR", "field": "USART1EN"}},
                        "pins": [
                            {"pin": "PA9", "signal": "TX", "af": 7},
                            {"pin": "PA10", "signal": "RX", "af": 7},
                        ],
                        "interrupts": [{"signal": "GLOBAL", "interrupt": "USART1"}],
                    }
                ],
            }
        ],
    }
    return parse_chip_json(raw)


def test_normalize_mcu_name() -> None:
    assert normalize_mcu_name("stm32h723zgt6") == "STM32H723ZG"
    assert normalize_mcu_name("STM32F407VGTx") == "STM32F407VG"


def test_chip_memory_and_flags() -> None:
    chip = _sample_chip()
    assert chip.series == "h7"
    assert chip.primary_flash == MemoryRegion("FLASH", "flash", 0x08000000, 1048576)
    assert chip.primary_ram.address == 0x20000000
    assert chip.primary_ram.size == 131072
    assert [r.name for r in chip.extra_ram_regions] == ["ITCM", "AXISRAM"]
    assert "-mfpu=fpv5-d16" in chip.gcc_cpu_flags


def test_contiguous_flash_merging() -> None:
    chip = ChipInfo(
        name="STM32F407VG",
        family="STM32F4",
        line="STM32F407",
        core_name="cm4",
        memory_regions=[
            MemoryRegion("BANK_1_REGION_1", "flash", 0x08000000, 65536),
            MemoryRegion("BANK_1_REGION_2", "flash", 0x08010000, 65536),
            MemoryRegion("BANK_1_REGION_3", "flash", 0x08020000, 917504),
            MemoryRegion("OTP", "flash", 0x1FFF7800, 528),
            MemoryRegion("SRAM", "ram", 0x20000000, 114688),
            MemoryRegion("SRAM2", "ram", 0x2001C000, 16384),
        ],
        peripherals={},
        interrupts={},
    )
    assert chip.primary_flash.size == 1048576
    assert chip.primary_ram.size == 131072


def test_pin_af_lookup_and_conflict_detection() -> None:
    chip = _sample_chip()
    assert chip.find_pin_af("USART1", "TX", "PA9") == 7

    with pytest.raises(ValueError, match="Valid pins: PA9"):
        chip.find_pin_af("USART1", "TX", "PB0")

    cfg = Stm32Config.model_validate(
        {
            "project": {"name": "demo", "mcu": "STM32H723ZG"},
            "clock": {"source": "hse", "hse_hz": 25_000_000},
            "peripherals": {
                "gpio": {"led": {"pin": "PA9"}},
                "uart": {"USART1": {"tx": "PA9", "rx": "PA10"}},
            },
        }
    )
    with pytest.raises(ValueError, match="Pin conflict on PA9"):
        validate_pins(chip, cfg)


def test_h7_adc_inp_pin_validation() -> None:
    chip = ChipInfo(
        name="STM32H723VG",
        family="STM32H7",
        line="STM32H723/733",
        core_name="cm7",
        memory_regions=[
            MemoryRegion("FLASH", "flash", 0x08000000, 1048576),
            MemoryRegion("DTCM", "ram", 0x20000000, 131072),
        ],
        peripherals={
            "ADC1": PeripheralInfo(
                name="ADC1",
                address=0x40022000,
                kind="adc",
                version="v3",
                block="ADC",
                pins=[
                    PinMuxOption("PC4", "INP4", None),
                    PinMuxOption("PA3", "INP15", None),
                ],
            )
        },
        interrupts={},
    )
    cfg = Stm32Config.model_validate(
        {
            "project": {"name": "adc_demo", "mcu": "STM32H723VG"},
            "clock": {"source": "hse", "hse_hz": 25_000_000},
            "peripherals": {
                "adc": {"ADC1": {"channels": {4: "PC4", 15: "PA3"}}},
            },
        }
    )
    assignments = validate_pins(chip, cfg)
    assert [(a.pin, a.signal) for a in assignments] == [("PC4", "INP4"), ("PA3", "INP15")]


def test_find_pin_functions_and_offline_cache_miss(tmp_path, monkeypatch) -> None:
    from stm32cube_cli import chip_db as db_mod

    chip = _sample_chip()
    assert chip.find_pin_functions("pa9") == [("USART1", "TX", 7)]
    assert chip.find_pin_functions("PB12") == []

    monkeypatch.setattr(db_mod, "get_chips_cache_dir", lambda: tmp_path)
    monkeypatch.setattr(db_mod, "get_index_cache_dir", lambda: tmp_path)
    with pytest.raises(RuntimeError, match="Offline mode"):
        db_mod.get_chip_info("STM32F407VG", offline=True)
    with pytest.raises(RuntimeError, match="Offline mode"):
        db_mod.search_chips("F407", offline=True)
