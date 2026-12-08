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
""",
        encoding="utf-8",
    )
    with pytest.raises(ValidationError):
        load_config(toml_file)
