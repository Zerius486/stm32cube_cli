"""Curated board presets for common STM32 development boards."""

from __future__ import annotations

import difflib
from dataclasses import dataclass


@dataclass(frozen=True)
class BoardPreset:
    id: str
    description: str
    mcu: str
    clock_source: str  # "hse" | "hsi"
    hse_hz: int | None
    sysclk_hz: int | None
    led_pin: str
    led_initial: str = "low"
    console_uart: str = "USART1"
    console_tx: str = "PA9"
    console_rx: str = "PA10"
    console_baud: int = 115200


BOARD_PRESETS: dict[str, BoardPreset] = {
    "nucleo-h723zg": BoardPreset(
        id="nucleo-h723zg",
        description="ST NUCLEO-H723ZG (8 MHz HSE, ST-Link VCP on USART3 PD8/PD9)",
        mcu="STM32H723ZG",
        clock_source="hse",
        hse_hz=8_000_000,
        sysclk_hz=480_000_000,
        led_pin="PB0",
        led_initial="low",
        console_uart="USART3",
        console_tx="PD8",
        console_rx="PD9",
    ),
    "weact-h723vg": BoardPreset(
        id="weact-h723vg",
        description="WeAct Studio MiniSTM32H723VG (25 MHz HSE, LED PE3, USART1 PA9/PA10)",
        mcu="STM32H723VG",
        clock_source="hse",
        hse_hz=25_000_000,
        sysclk_hz=480_000_000,
        led_pin="PE3",
        led_initial="low",
        console_uart="USART1",
        console_tx="PA9",
        console_rx="PA10",
    ),
    "nucleo-f446re": BoardPreset(
        id="nucleo-f446re",
        description="ST NUCLEO-F446RE (8 MHz HSE, ST-Link VCP on USART2 PA2/PA3)",
        mcu="STM32F446RE",
        clock_source="hse",
        hse_hz=8_000_000,
        sysclk_hz=180_000_000,
        led_pin="PA5",
        led_initial="low",
        console_uart="USART2",
        console_tx="PA2",
        console_rx="PA3",
    ),
    "nucleo-f401re": BoardPreset(
        id="nucleo-f401re",
        description="ST NUCLEO-F401RE (8 MHz HSE, ST-Link VCP on USART2 PA2/PA3)",
        mcu="STM32F401RE",
        clock_source="hse",
        hse_hz=8_000_000,
        sysclk_hz=84_000_000,
        led_pin="PA5",
        led_initial="low",
        console_uart="USART2",
        console_tx="PA2",
        console_rx="PA3",
    ),
    "blackpill-f411ce": BoardPreset(
        id="blackpill-f411ce",
        description="WeAct Black Pill STM32F411CE (25 MHz HSE, active-low LED PC13, USART1)",
        mcu="STM32F411CE",
        clock_source="hse",
        hse_hz=25_000_000,
        sysclk_hz=100_000_000,
        led_pin="PC13",
        led_initial="high",
        console_uart="USART1",
        console_tx="PA9",
        console_rx="PA10",
    ),
    "robomaster-c": BoardPreset(
        id="robomaster-c",
        description="DJI RoboMaster Development Board Type C (STM32F407IG, 12 MHz HSE)",
        mcu="STM32F407IG",
        clock_source="hse",
        hse_hz=12_000_000,
        sysclk_hz=168_000_000,
        led_pin="PH12",
        led_initial="low",
        console_uart="USART1",
        console_tx="PA9",
        console_rx="PB7",
    ),
    "nucleo-g431rb": BoardPreset(
        id="nucleo-g431rb",
        description="ST NUCLEO-G431RB (24 MHz HSE, ST-Link VCP on USART2 PA2/PA3)",
        mcu="STM32G431RB",
        clock_source="hse",
        hse_hz=24_000_000,
        sysclk_hz=170_000_000,
        led_pin="PA5",
        led_initial="low",
        console_uart="USART2",
        console_tx="PA2",
        console_rx="PA3",
    ),
    "bluepill-f103c8": BoardPreset(
        id="bluepill-f103c8",
        description="Blue Pill STM32F103C8 (8 MHz HSE, active-low LED PC13, USART1)",
        mcu="STM32F103C8",
        clock_source="hse",
        hse_hz=8_000_000,
        sysclk_hz=72_000_000,
        led_pin="PC13",
        led_initial="high",
        console_uart="USART1",
        console_tx="PA9",
        console_rx="PA10",
    ),
}


def list_board_presets() -> list[BoardPreset]:
    """Return all curated board presets sorted by ID."""
    return [BOARD_PRESETS[k] for k in sorted(BOARD_PRESETS)]


def get_board_preset(board_id: str) -> BoardPreset:
    """Lookup a board preset by ID (case-insensitive) with fuzzy suggestion on miss."""
    key = board_id.strip().lower()
    if key in BOARD_PRESETS:
        return BOARD_PRESETS[key]
    matches = difflib.get_close_matches(key, list(BOARD_PRESETS.keys()), n=3, cutoff=0.4)
    hint = f" Did you mean: {', '.join(matches)}?" if matches else ""
    avail = ", ".join(sorted(BOARD_PRESETS))
    raise ValueError(f"Unknown board preset '{board_id}'.{hint} Available: {avail}")
