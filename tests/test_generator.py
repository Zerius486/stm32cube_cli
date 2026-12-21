"""Tests for HAL conf patching, HAL source resolution, and C/CMake/linker rendering."""

from pathlib import Path

import pytest

from stm32cube_cli.chip_db import ChipInfo, MemoryRegion, PeripheralInfo, PinMuxOption
from stm32cube_cli.clock_solver import solve_clock
from stm32cube_cli.config import CanConfig, Stm32Config
from stm32cube_cli.generator import (
    _build_template_context,
    _jinja_env,
    determine_enabled_hal_modules,
    patch_hal_conf,
    resolve_can_timing,
    resolve_hal_sources,
)
from stm32cube_cli.packs import SeriesPacks


def test_patch_hal_conf_and_resolve_hal_sources(tmp_path: Path) -> None:
    tpl = tmp_path / "stm32h7xx_hal_conf_template.h"
    tpl.write_text(
        """
#define HAL_MODULE_ENABLED
#define HAL_ADC_MODULE_ENABLED
#define HAL_GPIO_MODULE_ENABLED
/* #define HAL_UART_MODULE_ENABLED */
#define HAL_SPI_MODULE_ENABLED
#define HSE_VALUE    ((uint32_t)25000000)
""",
        encoding="utf-8",
    )
    patched = patch_hal_conf(tpl, {"MODULE", "GPIO", "UART"}, 8_000_000)
    assert "#define HAL_GPIO_MODULE_ENABLED" in patched
    assert "#define HAL_UART_MODULE_ENABLED" in patched
    assert "/* #define HAL_ADC_MODULE_ENABLED */" in patched
    assert "/* #define HAL_SPI_MODULE_ENABLED */" in patched
    assert "#define HSE_VALUE    ((uint32_t)8000000U)" in patched

    src_dir = tmp_path / "Src"
    src_dir.mkdir()
    for name in (
        "stm32h7xx_hal.c",
        "stm32h7xx_hal_gpio.c",
        "stm32h7xx_hal_uart.c",
        "stm32h7xx_hal_uart_ex.c",
        "stm32h7xx_hal_spi.c",
        "stm32h7xx_hal_msp_template.c",
        "stm32h7xx_ll_usart.c",
    ):
        (src_dir / name).write_text("// stub", encoding="utf-8")

    selected = [p.name for p in resolve_hal_sources(src_dir, "h7", {"MODULE", "GPIO", "UART"})]
    assert selected == [
        "stm32h7xx_hal.c",
        "stm32h7xx_hal_gpio.c",
        "stm32h7xx_hal_uart.c",
        "stm32h7xx_hal_uart_ex.c",
    ]


def test_render_h7_and_f1_templates(tmp_path: Path) -> None:
    chip = ChipInfo(
        name="STM32H723ZG",
        family="STM32H7",
        line="STM32H723/733",
        core_name="cm7",
        memory_regions=[
            MemoryRegion("FLASH", "flash", 0x08000000, 1048576),
            MemoryRegion("DTCM", "ram", 0x20000000, 131072),
            MemoryRegion("AXISRAM", "ram", 0x24000000, 327680),
        ],
        peripherals={
            "USART1": PeripheralInfo(
                name="USART1",
                address=0x40011000,
                kind="usart",
                version="v4",
                block="USART",
                pins=[
                    PinMuxOption("PA9", "TX", 7),
                    PinMuxOption("PA10", "RX", 7),
                    PinMuxOption("PA12", "DE", 7),
                ],
                interrupts={"GLOBAL": "USART1"},
                rcc={"enable": {"field": "USART1EN"}},
            ),
            "FDCAN1": PeripheralInfo(
                name="FDCAN1",
                address=0x4000A000,
                kind="can",
                version="fdcan_v1",
                block="FDCAN",
                pins=[PinMuxOption("PD1", "TX", 9), PinMuxOption("PD0", "RX", 9)],
                interrupts={"IT0": "FDCAN1_IT0"},
                rcc={"enable": {"field": "FDCANEN"}},
            ),
        },
        interrupts={"USART1": 37, "FDCAN1_IT0": 19, "EXTI15_10": 40},
    )
    cfg = Stm32Config.model_validate(
        {
            "project": {"name": "bot", "mcu": "STM32H723ZG"},
            "peripherals": {
                "gpio": {"btn": {"pin": "PC13", "mode": "exti_falling", "pull": "up"}},
                "uart": {"USART1": {"tx": "PA9", "rx": "PA10", "rs485_de": "PA12", "baud": 921600, "irq": True}},
                "can": {"FDCAN1": {"tx": "PD1", "rx": "PD0", "baud": 1000000, "irq": True}},
            },
        }
    )
    packs = SeriesPacks(
        series="h7",
        cmsis_core_dir=tmp_path,
        cmsis_core_include=tmp_path,
        cmsis_device_dir=tmp_path,
        cmsis_device_include=tmp_path,
        hal_driver_dir=tmp_path,
        hal_driver_include=tmp_path,
        hal_driver_src=tmp_path,
        cmsis_core_version="v5.9.0",
        cmsis_device_version="v1.9.0",
        hal_driver_version="v1.9.0",
    )
    clk = solve_clock(chip, cfg.clock)
    modules = determine_enabled_hal_modules(cfg, chip)
    assert "FDCAN" in modules and "UART" in modules

    ctx = _build_template_context(
        config=cfg,
        chip=chip,
        clock=clk,
        packs=packs,
        cmsis_macro="STM32H723xx",
        startup_asm=tmp_path / "startup_stm32h723xx.s",
        system_c=tmp_path / "system_stm32h7xx.c",
        hal_sources=[tmp_path / "stm32h7xx_hal.c"],
    )
    env = _jinja_env()
    periph_c = env.get_template("board_periph.c.j2").render(**ctx)
    it_c = env.get_template("stm32_it.c.j2").render(**ctx)
    ld = env.get_template("linker.ld.j2").render(**ctx)
    cmake = env.get_template("stm32_generated.cmake.j2").render(**ctx)

    assert "__HAL_RCC_FDCAN_CLK_ENABLE();" in periph_c
    assert "HAL_RS485Ex_Init(&huart1, UART_DE_POLARITY_HIGH, 0, 0)" in periph_c
    assert "board_pre_init();" in periph_c
    assert "HAL_UART_IRQHandler(&huart1);" in it_c
    assert "HAL_FDCAN_IRQHandler(&hfdcan1);" in it_c
    assert "HAL_GPIO_EXTI_IRQHandler(GPIO_PIN_13);" in it_c
    assert "AXISRAM (xrw)" in ld
    assert "STM32H723xx" in cmake


def _make_full_h7_chip() -> ChipInfo:
    return ChipInfo(
        name="STM32H723ZG",
        family="STM32H7",
        line="STM32H723/733",
        core_name="cm7",
        memory_regions=[
            MemoryRegion("FLASH", "flash", 0x08000000, 1048576),
            MemoryRegion("DTCM", "ram", 0x20000000, 131072),
            MemoryRegion("AXISRAM", "ram", 0x24000000, 327680),
        ],
        peripherals={
            "SPI1": PeripheralInfo(
                name="SPI1",
                address=0x40013000,
                kind="spi",
                version="v3",
                block="SPI",
                pins=[PinMuxOption("PA5", "SCK", 5)],
                interrupts={"GLOBAL": "SPI1"},
                rcc={"enable": {"field": "SPI1EN"}},
            ),
            "I2C1": PeripheralInfo(
                name="I2C1",
                address=0x40005400,
                kind="i2c",
                version="v2",
                block="I2C",
                pins=[PinMuxOption("PB6", "SCL", 4), PinMuxOption("PB7", "SDA", 4)],
                interrupts={"EV": "I2C1_EV", "ER": "I2C1_ER"},
                rcc={"enable": {"field": "I2C1EN"}},
            ),
            "TIM2": PeripheralInfo(
                name="TIM2",
                address=0x40000000,
                kind="timer",
                version="v1",
                block="TIM_GP32",
                pins=[PinMuxOption("PA0", "CH1", 1)],
                interrupts={"GLOBAL": "TIM2"},
                rcc={"enable": {"field": "TIM2EN"}},
            ),
            "TIM3": PeripheralInfo(
                name="TIM3",
                address=0x40000400,
                kind="timer",
                version="v1",
                block="TIM_GP16",
                pins=[PinMuxOption("PB4", "CH1", 2)],
                interrupts={"GLOBAL": "TIM3"},
                rcc={"enable": {"field": "TIM3EN"}},
            ),
            "FDCAN1": PeripheralInfo(
                name="FDCAN1",
                address=0x4000A000,
                kind="can",
                version="fdcan_v1",
                block="FDCAN",
                pins=[PinMuxOption("PD1", "TX", 9), PinMuxOption("PD0", "RX", 9)],
                interrupts={"IT0": "FDCAN1_IT0"},
                rcc={"enable": {"field": "FDCANEN"}},
            ),
        },
        interrupts={
            "SPI1": 35,
            "I2C1_EV": 31,
            "I2C1_ER": 32,
            "TIM2": 28,
            "TIM3": 29,
            "FDCAN1_IT0": 19,
            "EXTI9_5": 23,
            "EXTI15_10": 40,
        },
    )


def _make_f4_can_chip() -> ChipInfo:
    return ChipInfo(
        name="STM32F407VG",
        family="STM32F4",
        line="STM32F407",
        core_name="cm4",
        memory_regions=[
            MemoryRegion("FLASH", "flash", 0x08000000, 1048576),
            MemoryRegion("SRAM", "ram", 0x20000000, 131072),
        ],
        peripherals={
            "CAN1": PeripheralInfo(
                name="CAN1",
                address=0x40006400,
                kind="can",
                version="bxcan",
                block="CAN",
                pins=[PinMuxOption("PD1", "TX", 9), PinMuxOption("PD0", "RX", 9)],
                interrupts={"RX0": "CAN1_RX0"},
                rcc={"enable": {"field": "CAN1EN"}},
            ),
        },
        interrupts={"CAN1_RX0": 20},
    )


def _dummy_packs(tmp_path: Path, series: str = "h7") -> SeriesPacks:
    return SeriesPacks(
        series=series,
        cmsis_core_dir=tmp_path,
        cmsis_core_include=tmp_path,
        cmsis_device_dir=tmp_path,
        cmsis_device_include=tmp_path,
        hal_driver_dir=tmp_path,
        hal_driver_include=tmp_path,
        hal_driver_src=tmp_path,
        cmsis_core_version="v5.9.0",
        cmsis_device_version="v1.9.0",
        hal_driver_version="v1.9.0",
    )


def test_can_manual_timing_validation_and_auto_solve(tmp_path: Path) -> None:
    chip = _make_full_h7_chip()
    packs = _dummy_packs(tmp_path)

    # Manual 3/29/10 on 80 MHz PLL1Q yields 666666.67 bps (-33.33% vs 1 Mbps) -> ValueError
    cfg_bad = Stm32Config.model_validate(
        {
            "project": {"name": "bot", "mcu": "STM32H723ZG"},
            "peripherals": {
                "can": {
                    "FDCAN1": {
                        "tx": "PD1",
                        "rx": "PD0",
                        "baud": 1_000_000,
                        "prescaler": 3,
                        "seg1": 29,
                        "seg2": 10,
                    }
                }
            },
        }
    )
    with pytest.raises(ValueError, match=r"666666.*-33\.33%"):
        _build_template_context(
            config=cfg_bad,
            chip=chip,
            clock=solve_clock(chip, cfg_bad.clock),
            packs=packs,
            cmsis_macro="STM32H723xx",
            startup_asm=tmp_path / "missing.s",
            system_c=tmp_path / "system.c",
            hal_sources=[],
        )

    # Partial manual override (prescaler=5 alone at 80 MHz -> 800 kbps) -> ValueError
    cfg_partial = Stm32Config.model_validate(
        {
            "project": {"name": "bot", "mcu": "STM32H723ZG"},
            "peripherals": {"can": {"FDCAN1": {"tx": "PD1", "rx": "PD0", "baud": 1_000_000, "prescaler": 5}}},
        }
    )
    with pytest.raises(ValueError, match="manual bit timing mismatch"):
        _build_template_context(
            config=cfg_partial,
            chip=chip,
            clock=solve_clock(chip, cfg_partial.clock),
            packs=packs,
            cmsis_macro="STM32H723xx",
            startup_asm=tmp_path / "missing.s",
            system_c=tmp_path / "system.c",
            hal_sources=[],
        )

    # Valid manual override (4/15/4 -> 1 Mbps exact on 80 MHz)
    cfg_ok = Stm32Config.model_validate(
        {
            "project": {"name": "bot", "mcu": "STM32H723ZG"},
            "peripherals": {
                "can": {
                    "FDCAN1": {
                        "tx": "PD1",
                        "rx": "PD0",
                        "baud": 1_000_000,
                        "prescaler": 4,
                        "seg1": 15,
                        "seg2": 4,
                        "sjw": 2,
                    }
                }
            },
        }
    )
    ctx_ok = _build_template_context(
        config=cfg_ok,
        chip=chip,
        clock=solve_clock(chip, cfg_ok.clock),
        packs=packs,
        cmsis_macro="STM32H723xx",
        startup_asm=tmp_path / "missing.s",
        system_c=tmp_path / "system.c",
        hal_sources=[],
    )
    periph_ok = _jinja_env().get_template("board_periph.c.j2").render(**ctx_ok)
    assert "NominalPrescaler = 4;" in periph_ok
    assert "NominalTimeSeg1 = 15;" in periph_ok
    assert "NominalTimeSeg2 = 4;" in periph_ok
    assert "NominalSyncJumpWidth = 2;" in periph_ok
    assert ctx_ok["warnings"] == []

    # sjw > seg2 rejected
    with pytest.raises(ValueError, match="sjw=5 exceeds seg2=4"):
        resolve_can_timing(
            "FDCAN1",
            CanConfig(tx="PD1", rx="PD0", baud=1_000_000, prescaler=4, seg1=15, seg2=4, sjw=5),
            80_000_000.0,
            "PLL1Q",
            True,
        )

    # bxCAN seg1=29 out of range rejected
    with pytest.raises(ValueError, match="seg1=29 is out of hardware range 1..16"):
        resolve_can_timing(
            "CAN1",
            CanConfig(tx="PD1", rx="PD0", baud=1_000_000, prescaler=1, seg1=29, seg2=4),
            42_000_000.0,
            "PCLK1",
            False,
        )

    # H723 @ 550 MHz (PLL1Q = 78.571 MHz) auto-solves 1 Mbps within <= 1% with zero warnings
    cfg_550 = Stm32Config.model_validate(
        {
            "project": {"name": "bot", "mcu": "STM32H723ZG"},
            "clock": {"sysclk_hz": 550_000_000},
            "peripherals": {"can": {"FDCAN1": {"tx": "PD1", "rx": "PD0", "baud": 1_000_000}}},
        }
    )
    ctx_550 = _build_template_context(
        config=cfg_550,
        chip=chip,
        clock=solve_clock(chip, cfg_550.clock),
        packs=packs,
        cmsis_macro="STM32H723xx",
        startup_asm=tmp_path / "missing.s",
        system_c=tmp_path / "system.c",
        hal_sources=[],
    )
    assert ctx_550["warnings"] == []

    # Impossible auto-computed clock emits warning instead of crashing
    _, _, _, _, _, warn = resolve_can_timing(
        "FDCAN1",
        CanConfig(tx="PD1", rx="PD0", baud=5_000_000),
        12_000_000.0,
        "PLL1Q",
        True,
    )
    assert warn is not None and "auto-computed bit timing" in warn
