"""Tests for ST HAL/CMSIS pack macro matching and source filtering."""

from pathlib import Path

from stm32cube_cli.packs import match_device_macro, parse_device_macros


def test_match_device_macros() -> None:
    h7_macros = ["STM32H743xx", "STM32H723xx", "STM32H750xx"]
    assert match_device_macro("STM32H723ZG", h7_macros) == "STM32H723xx"

    f4_macros = ["STM32F405xx", "STM32F407xx", "STM32F429xx"]
    assert match_device_macro("STM32F407VG", f4_macros) == "STM32F407xx"

    f1_macros = ["STM32F103x6", "STM32F103xB", "STM32F103xE", "STM32F103xG"]
    assert match_device_macro("STM32F103C8", f1_macros) == "STM32F103xB"
    assert match_device_macro("STM32F103ZE", f1_macros) == "STM32F103xE"


def test_parse_device_macros_from_header(tmp_path: Path) -> None:
    hdr = tmp_path / "stm32h7xx.h"
    hdr.write_text(
        """
#if defined(STM32H743xx)
#elif defined(STM32H723xx)
#elif defined(STM32H750xx)
#endif
""",
        encoding="utf-8",
    )
    assert parse_device_macros(hdr) == ["STM32H743xx", "STM32H723xx", "STM32H750xx"]
