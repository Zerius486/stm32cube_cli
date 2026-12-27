"""Tests for stm32.toml configuration loading and validation."""

from pathlib import Path
import pytest
from pydantic import ValidationError

from stm32cube_cli.config import load_config


def test_load_valid_config(tmp_path: Path) -> None:
    toml_file = tmp_path / "stm32.toml"
    toml_file.write_text(
        """
[project]
name = "demo"
mcu = "STM32H723ZG"

[clock]
source = "hse"
hse_hz = 25000000
sysclk_hz = 550000000

[peripherals.gpio.led]
pin = "pc13"
mode = "output_pp"
initial = "high"

[peripherals.uart.USART1]
baud = 921600
tx = "pa9"
rx = "pa10"
irq = true

[peripherals.tim.TIM2]
prescaler = 274
period = 999
channels = { 1 = "pa0" }
""",
        encoding="utf-8",
    )
    cfg = load_config(toml_file)
    assert cfg.project.name == "demo"
    assert cfg.peripherals.gpio["led"].pin == "PC13"
    assert cfg.peripherals.uart["USART1"].tx == "PA9"
    assert cfg.peripherals.tim["TIM2"].channels[1] == "PA0"


def test_invalid_pin_rejected(tmp_path: Path) -> None:
    toml_file = tmp_path / "stm32.toml"
    toml_file.write_text(
        """
[project]
name = "bad"
mcu = "STM32F407VG"

[clock]
source = "hse"
hse_hz = 8000000

[peripherals.gpio.led]
pin = "PZ99"
""",
        encoding="utf-8",
    )
    with pytest.raises(ValidationError, match="Invalid pin name"):
        load_config(toml_file)


def test_extra_keys_forbidden(tmp_path: Path) -> None:
    toml_file = tmp_path / "stm32.toml"
    toml_file.write_text(
        """
[project]
name = "bad"
mcu = "STM32F407VG"
unknown_key = 123

[clock]
source = "hsi"
""",
        encoding="utf-8",
    )
    with pytest.raises(ValidationError):
        load_config(toml_file)


def test_peripheral_irq_priority_defaults_and_bounds() -> None:
    from stm32cube_cli.config import Stm32Config

    cfg = Stm32Config.model_validate(
        {
            "project": {"name": "prio_demo", "mcu": "STM32H723ZG"},
            "clock": {"source": "hse", "hse_hz": 25_000_000},
            "peripherals": {
                "gpio": {"btn": {"pin": "PC13", "mode": "exti_falling"}},
                "spi": {"SPI1": {"sck": "PA5"}},
                "i2c": {"I2C1": {"scl": "PB6", "sda": "PB7"}},
                "tim": {"TIM2": {"period": 999}},
                "can": {"FDCAN1": {"tx": "PD1", "rx": "PD0"}},
            },
        }
    )
    assert cfg.peripherals.gpio["btn"].irq_priority == 5
    assert cfg.peripherals.spi["SPI1"].irq_priority == 5
    assert cfg.peripherals.i2c["I2C1"].irq_priority == 5
    assert cfg.peripherals.tim["TIM2"].irq_priority == 5
    assert cfg.peripherals.can["FDCAN1"].irq_priority == 5

    cfg_custom = Stm32Config.model_validate(
        {
            "project": {"name": "prio_custom", "mcu": "STM32H723ZG"},
            "clock": {"source": "hse", "hse_hz": 25_000_000},
            "peripherals": {
                "gpio": {"btn": {"pin": "PC13", "mode": "exti_falling", "irq_priority": 0}},
                "spi": {"SPI1": {"sck": "PA5", "irq_priority": 2}},
                "i2c": {"I2C1": {"scl": "PB6", "sda": "PB7", "irq_priority": 7}},
                "tim": {"TIM2": {"period": 999, "irq_priority": 11}},
                "can": {"FDCAN1": {"tx": "PD1", "rx": "PD0", "irq_priority": 15}},
            },
        }
    )
    assert cfg_custom.peripherals.gpio["btn"].irq_priority == 0
    assert cfg_custom.peripherals.spi["SPI1"].irq_priority == 2
    assert cfg_custom.peripherals.i2c["I2C1"].irq_priority == 7
    assert cfg_custom.peripherals.tim["TIM2"].irq_priority == 11
    assert cfg_custom.peripherals.can["FDCAN1"].irq_priority == 15

    cases = [
        ("gpio", {"btn": {"pin": "PC13", "mode": "exti_falling", "irq_priority": -1}}),
        ("gpio", {"btn": {"pin": "PC13", "mode": "exti_falling", "irq_priority": 16}}),
        ("spi", {"SPI1": {"sck": "PA5", "irq_priority": -1}}),
        ("spi", {"SPI1": {"sck": "PA5", "irq_priority": 16}}),
        ("i2c", {"I2C1": {"scl": "PB6", "sda": "PB7", "irq_priority": -1}}),
        ("i2c", {"I2C1": {"scl": "PB6", "sda": "PB7", "irq_priority": 16}}),
        ("tim", {"TIM2": {"period": 999, "irq_priority": -1}}),
        ("tim", {"TIM2": {"period": 999, "irq_priority": 16}}),
        ("can", {"FDCAN1": {"tx": "PD1", "rx": "PD0", "irq_priority": -1}}),
        ("can", {"FDCAN1": {"tx": "PD1", "rx": "PD0", "irq_priority": 16}}),
    ]
    for section, payload in cases:
        with pytest.raises(ValidationError):
            Stm32Config.model_validate(
                {
                    "project": {"name": "bad_prio", "mcu": "STM32H723ZG"},
                    "clock": {"source": "hse", "hse_hz": 25_000_000},
                    "peripherals": {section: payload},
                }
            )


def test_clock_required_and_hse_validation(tmp_path: Path) -> None:
    missing_clock = tmp_path / "missing_clock.toml"
    missing_clock.write_text('[project]\nname = "no_clk"\nmcu = "STM32H723VG"\n', encoding="utf-8")
    with pytest.raises(ValidationError, match="clock"):
        load_config(missing_clock)

    hse_no_hz = tmp_path / "hse_no_hz.toml"
    hse_no_hz.write_text(
        '[project]\nname = "hse"\nmcu = "STM32H723VG"\n\n[clock]\nsource = "hse"\n',
        encoding="utf-8",
    )
    with pytest.raises(ValidationError, match="clock.hse_hz is required"):
        load_config(hse_no_hz)

    hsi_ok = tmp_path / "hsi_ok.toml"
    hsi_ok.write_text(
        '[project]\nname = "hsi"\nmcu = "STM32H723VG"\n\n[clock]\nsource = "hsi"\n',
        encoding="utf-8",
    )
    cfg = load_config(hsi_ok)
    assert cfg.clock.source == "hsi"
    assert cfg.clock.hse_hz is None


def test_spi_tim_mutual_exclusion_and_schema_export() -> None:
    from stm32cube_cli.config import Stm32Config, export_json_schema

    with pytest.raises(ValidationError, match="either SPI 'prescaler' or 'max_freq_hz'"):
        Stm32Config.model_validate(
            {
                "project": {"name": "x", "mcu": "STM32H723VG"},
                "clock": {"source": "hsi"},
                "peripherals": {"spi": {"SPI1": {"sck": "PA5", "prescaler": 8, "max_freq_hz": 10_000_000}}},
            }
        )

    with pytest.raises(ValidationError, match="either TIM 'freq_hz' or manual"):
        Stm32Config.model_validate(
            {
                "project": {"name": "x", "mcu": "STM32H723VG"},
                "clock": {"source": "hsi"},
                "peripherals": {"tim": {"TIM2": {"freq_hz": 1000.0, "period": 999}}},
            }
        )

    schema = export_json_schema()
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert "console" in schema["properties"]
    assert "mpu" in schema["properties"]


def test_mpu_cache_zero_init_and_heap_config() -> None:
    from stm32cube_cli.cli import _format_config_error
    from stm32cube_cli.config import Stm32Config

    cfg = Stm32Config.model_validate(
        {
            "project": {"name": "h7_mpu", "mcu": "STM32H723VG"},
            "clock": {"source": "hse", "hse_hz": 25_000_000},
            "hal": {"rtos": "freertos", "enable_icache": True, "enable_dcache": False},
            "linker": {
                "regions": {
                    "RAM_D2": {"origin": 0x30000000, "size": 32768, "kind": "ram", "cacheable": False},
                },
                "sections": {
                    "dma_buffer": {"region": "RAM_D2", "align": 32, "noload": True, "zero_init": True},
                },
            },
            "mpu": {
                "regions": {
                    "qspi_nc": {
                        "origin": 0x90000000,
                        "size": 1024 * 1024,
                        "cacheable": False,
                        "bufferable": False,
                        "shareable": True,
                        "exec": False,
                        "access": "ro",
                    }
                }
            },
        }
    )
    assert cfg.build.heap_size is None
    assert cfg.hal.enable_dcache is False
    assert cfg.linker.regions["RAM_D2"].cacheable is False
    assert cfg.linker.sections["dma_buffer"].zero_init is True
    assert cfg.mpu.regions["qspi_nc"].access == "ro"

    with pytest.raises(ValidationError) as exc_info:
        Stm32Config.model_validate(
            {
                "project": {"name": "bad_mpu", "mcu": "STM32H723VG"},
                "clock": {"source": "hsi"},
                "mpu": {
                    "regions": {
                        "r0": {"origin": 0x30000000, "size": 32768, "cachable": False},
                    }
                },
            }
        )
    formatted = _format_config_error(exc_info.value)
    assert "cacheable" in formatted
