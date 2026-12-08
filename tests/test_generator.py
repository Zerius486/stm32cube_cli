"""Tests for HAL conf patching, HAL source resolution, and C/CMake/linker rendering."""

from pathlib import Path

from stm32cube_cli.chip_db import ChipInfo, MemoryRegion, PeripheralInfo, PinMuxOption
from stm32cube_cli.clock_solver import solve_clock
from stm32cube_cli.config import Stm32Config
from stm32cube_cli.generator import (
    _build_template_context,
    _jinja_env,
    determine_enabled_hal_modules,
    patch_hal_conf,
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
