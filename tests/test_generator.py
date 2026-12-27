"""Tests for HAL conf patching, HAL source resolution, and C/CMake/linker rendering."""

from pathlib import Path

import pytest

from stm32cube_cli.chip_db import (
    ChipDmaChannel,
    ChipInfo,
    MemoryRegion,
    PeripheralDmaOption,
    PeripheralInfo,
    PinMuxOption,
)
from stm32cube_cli.clock_solver import solve_clock
from stm32cube_cli.config import CanConfig, Stm32Config
from stm32cube_cli.generator import (
    _build_template_context,
    _jinja_env,
    compute_i2c_v2_timing,
    decode_i2c_v2_speed_hz,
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
            "clock": {"source": "hse", "hse_hz": 25_000_000},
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
    assert "__attribute__((weak)) void Error_Handler(void)" in periph_c
    assert "board_pre_init();" in periph_c
    assert "HAL_UART_IRQHandler(&huart1);" in it_c
    assert "HAL_FDCAN_IRQHandler(&hfdcan1);" in it_c
    assert "HAL_GPIO_EXTI_IRQHandler(GPIO_PIN_13);" in it_c
    for handler in (
        "NMI_Handler",
        "HardFault_Handler",
        "MemManage_Handler",
        "BusFault_Handler",
        "UsageFault_Handler",
        "DebugMon_Handler",
    ):
        assert f"__attribute__((weak)) void {handler}(void)" in it_c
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
            "clock": {"source": "hse", "hse_hz": 25_000_000},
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
            "clock": {"source": "hse", "hse_hz": 25_000_000},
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
            "clock": {"source": "hse", "hse_hz": 25_000_000},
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
            "clock": {"source": "hse", "hse_hz": 25_000_000, "sysclk_hz": 550_000_000},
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


def test_peripheral_irq_priorities_and_bxcan_sjw_render(tmp_path: Path) -> None:
    chip = _make_full_h7_chip()
    cfg = Stm32Config.model_validate(
        {
            "project": {"name": "prio", "mcu": "STM32H723ZG"},
            "clock": {"source": "hse", "hse_hz": 25_000_000},
            "peripherals": {
                "gpio": {"btn": {"pin": "PC13", "mode": "exti_falling", "irq_priority": 1}},
                "spi": {"SPI1": {"sck": "PA5", "irq": True, "irq_priority": 2}},
                "i2c": {"I2C1": {"scl": "PB6", "sda": "PB7", "irq": True, "irq_priority": 3}},
                "tim": {
                    "TIM2": {"period": 999, "irq": True, "irq_priority": 4},
                    "TIM3": {"period": 999, "channels": {1: "PB4"}, "irq": True, "irq_priority": 6},
                },
                "can": {"FDCAN1": {"tx": "PD1", "rx": "PD0", "baud": 1_000_000, "irq": True, "irq_priority": 7}},
            },
        }
    )
    ctx = _build_template_context(
        config=cfg,
        chip=chip,
        clock=solve_clock(chip, cfg.clock),
        packs=_dummy_packs(tmp_path),
        cmsis_macro="STM32H723xx",
        startup_asm=tmp_path / "missing.s",
        system_c=tmp_path / "system.c",
        hal_sources=[],
    )
    periph_c = _jinja_env().get_template("board_periph.c.j2").render(**ctx)
    assert "HAL_NVIC_SetPriority(EXTI15_10_IRQn, 1, 0);" in periph_c
    assert "HAL_NVIC_SetPriority(SPI1_IRQn, 2, 0);" in periph_c
    assert "HAL_NVIC_SetPriority(I2C1_EV_IRQn, 3, 0);" in periph_c
    assert "HAL_NVIC_SetPriority(I2C1_ER_IRQn, 3, 0);" in periph_c
    assert "HAL_NVIC_SetPriority(TIM2_IRQn, 4, 0);" in periph_c
    assert "HAL_NVIC_SetPriority(TIM3_IRQn, 6, 0);" in periph_c
    assert "HAL_NVIC_SetPriority(FDCAN1_IT0_IRQn, 7, 0);" in periph_c

    # bxCAN SJW and custom irq_priority
    f4_chip = _make_f4_can_chip()
    f4_cfg = Stm32Config.model_validate(
        {
            "project": {"name": "f4can", "mcu": "STM32F407VG"},
            "clock": {"source": "hse", "hse_hz": 8_000_000, "sysclk_hz": 168_000_000},
            "peripherals": {
                "can": {
                    "CAN1": {
                        "tx": "PD1",
                        "rx": "PD0",
                        "baud": 1_000_000,
                        "prescaler": 3,
                        "seg1": 11,
                        "seg2": 2,
                        "sjw": 2,
                        "irq": True,
                        "irq_priority": 8,
                    }
                }
            },
        }
    )
    f4_ctx = _build_template_context(
        config=f4_cfg,
        chip=f4_chip,
        clock=solve_clock(f4_chip, f4_cfg.clock),
        packs=_dummy_packs(tmp_path, series="f4"),
        cmsis_macro="STM32F407xx",
        startup_asm=tmp_path / "missing.s",
        system_c=tmp_path / "system.c",
        hal_sources=[],
    )
    f4_periph_c = _jinja_env().get_template("board_periph.c.j2").render(**f4_ctx)
    assert "SyncJumpWidth = CAN_SJW_2TQ;" in f4_periph_c
    assert "HAL_NVIC_SetPriority(CAN1_RX0_IRQn, 8, 0);" in f4_periph_c


def test_shared_exti_vector_and_conflicts(tmp_path: Path) -> None:
    chip = _make_full_h7_chip()
    packs = _dummy_packs(tmp_path)

    # Matching priority on shared EXTI9_5 aggregates both callbacks and emits NVIC once
    cfg_shared = Stm32Config.model_validate(
        {
            "project": {"name": "exti", "mcu": "STM32H723ZG"},
            "clock": {"source": "hse", "hse_hz": 25_000_000},
            "peripherals": {
                "gpio": {
                    "btn_a": {"pin": "PA5", "mode": "exti_rising", "irq_priority": 3},
                    "btn_b": {"pin": "PB8", "mode": "exti_falling", "irq_priority": 3},
                }
            },
        }
    )
    ctx_shared = _build_template_context(
        config=cfg_shared,
        chip=chip,
        clock=solve_clock(chip, cfg_shared.clock),
        packs=packs,
        cmsis_macro="STM32H723xx",
        startup_asm=tmp_path / "missing.s",
        system_c=tmp_path / "system.c",
        hal_sources=[],
    )
    env = _jinja_env()
    periph_c = env.get_template("board_periph.c.j2").render(**ctx_shared)
    it_c = env.get_template("stm32_it.c.j2").render(**ctx_shared)
    assert periph_c.count("HAL_NVIC_SetPriority(EXTI9_5_IRQn, 3, 0);") == 1
    assert "void EXTI9_5_IRQHandler(void)" in it_c
    assert "HAL_GPIO_EXTI_IRQHandler(GPIO_PIN_5);" in it_c
    assert "HAL_GPIO_EXTI_IRQHandler(GPIO_PIN_8);" in it_c

    # Conflicting priority on shared EXTI9_5 raises ValueError
    cfg_prio_conflict = Stm32Config.model_validate(
        {
            "project": {"name": "exti_bad", "mcu": "STM32H723ZG"},
            "clock": {"source": "hse", "hse_hz": 25_000_000},
            "peripherals": {
                "gpio": {
                    "btn_a": {"pin": "PA5", "mode": "exti_rising", "irq_priority": 3},
                    "btn_b": {"pin": "PB8", "mode": "exti_falling", "irq_priority": 6},
                }
            },
        }
    )
    with pytest.raises(ValueError, match="NVIC priority conflict on EXTI9_5_IRQn"):
        _build_template_context(
            config=cfg_prio_conflict,
            chip=chip,
            clock=solve_clock(chip, cfg_prio_conflict.clock),
            packs=packs,
            cmsis_macro="STM32H723xx",
            startup_asm=tmp_path / "missing.s",
            system_c=tmp_path / "system.c",
            hal_sources=[],
        )

    # Cross-port same-line EXTI conflict (PA5 + PB5) raises ValueError
    cfg_line_conflict = Stm32Config.model_validate(
        {
            "project": {"name": "exti_line", "mcu": "STM32H723ZG"},
            "clock": {"source": "hse", "hse_hz": 25_000_000},
            "peripherals": {
                "gpio": {
                    "btn_a": {"pin": "PA5", "mode": "exti_rising"},
                    "btn_b": {"pin": "PB5", "mode": "exti_falling"},
                }
            },
        }
    )
    with pytest.raises(ValueError, match="EXTI line conflict on EXTI5"):
        _build_template_context(
            config=cfg_line_conflict,
            chip=chip,
            clock=solve_clock(chip, cfg_line_conflict.clock),
            packs=packs,
            cmsis_macro="STM32H723xx",
            startup_asm=tmp_path / "missing.s",
            system_c=tmp_path / "system.c",
            hal_sources=[],
        )


def test_h7_adc_multichannel_and_dma_modes(tmp_path: Path) -> None:
    chip = ChipInfo(
        name="STM32H723VG",
        family="STM32H7",
        line="STM32H723/733",
        core_name="cm7",
        memory_regions=[
            MemoryRegion("FLASH", "flash", 0x08000000, 1048576),
            MemoryRegion("DTCM", "ram", 0x20000000, 131072),
        ],
        dma_channels=[ChipDmaChannel("DMA1_CH0", "DMA1", 0, "DMAMUX1")],
        peripherals={
            "ADC1": PeripheralInfo(
                name="ADC1",
                address=0x40022000,
                kind="adc",
                version="v3",
                block="ADC",
                pins=[PinMuxOption("PC4", "INP4", None), PinMuxOption("PA3", "INP15", None)],
                dma_options=[PeripheralDmaOption("ADC1", dmamux="DMAMUX1", request=9)],
                rcc={"enable": {"field": "ADC12EN"}},
            )
        },
        interrupts={"DMA1_STR0": 11},
    )
    packs = _dummy_packs(tmp_path)
    env = _jinja_env()

    cfg_circ = Stm32Config.model_validate(
        {
            "project": {"name": "adc_circ", "mcu": "STM32H723VG"},
            "clock": {"source": "hse", "hse_hz": 25_000_000},
            "peripherals": {
                "adc": {
                    "ADC1": {
                        "channels": {4: "PC4", 15: "PA3"},
                        "dma": {"mode": "circular"},
                    }
                }
            },
        }
    )
    ctx_circ = _build_template_context(
        config=cfg_circ,
        chip=chip,
        clock=solve_clock(chip, cfg_circ.clock),
        packs=packs,
        cmsis_macro="STM32H723xx",
        startup_asm=tmp_path / "missing.s",
        system_c=tmp_path / "system.c",
        hal_sources=[],
    )
    periph_circ = env.get_template("board_periph.c.j2").render(**ctx_circ)
    assert "hadc1.Init.ScanConvMode = ADC_SCAN_ENABLE;" in periph_circ
    assert "hadc1.Init.ContinuousConvMode = ENABLE;" in periph_circ
    assert "hadc1.Init.NbrOfConversion = 2;" in periph_circ
    assert "hadc1.Init.ConversionDataManagement = ADC_CONVERSIONDATA_DMA_CIRCULAR;" in periph_circ
    assert "hadc1.Init.EOCSelection = ADC_EOC_SEQ_CONV;" in periph_circ

    cfg_normal = Stm32Config.model_validate(
        {
            "project": {"name": "adc_norm", "mcu": "STM32H723VG"},
            "clock": {"source": "hse", "hse_hz": 25_000_000},
            "peripherals": {
                "adc": {
                    "ADC1": {
                        "channels": {4: "PC4"},
                        "dma": {"mode": "normal"},
                    }
                }
            },
        }
    )
    ctx_normal = _build_template_context(
        config=cfg_normal,
        chip=chip,
        clock=solve_clock(chip, cfg_normal.clock),
        packs=packs,
        cmsis_macro="STM32H723xx",
        startup_asm=tmp_path / "missing.s",
        system_c=tmp_path / "system.c",
        hal_sources=[],
    )
    periph_normal = env.get_template("board_periph.c.j2").render(**ctx_normal)
    assert "hadc1.Init.ConversionDataManagement = ADC_CONVERSIONDATA_DMA_ONESHOT;" in periph_normal
    assert "hadc1.Init.ContinuousConvMode = DISABLE;" in periph_normal


def test_i2c_v2_timing_solver_and_manual_warning(tmp_path: Path) -> None:
    for clk_hz, speed_hz in ((120_000_000, 100_000), (120_000_000, 400_000), (170_000_000, 400_000)):
        timing, actual_hz = compute_i2c_v2_timing(clk_hz, speed_hz)
        assert abs(actual_hz - speed_hz) / speed_hz < 0.02
        assert abs(decode_i2c_v2_speed_hz(clk_hz, timing) - actual_hz) < 1e-6
        assert 0 <= ((timing >> 28) & 0xF) <= 15
        assert 0 <= ((timing >> 20) & 0xF) <= 15
        assert 0 <= ((timing >> 16) & 0xF) <= 15
        assert 0 <= ((timing >> 8) & 0xFF) <= 255
        assert 0 <= (timing & 0xFF) <= 255

    chip = _make_full_h7_chip()
    cfg_warn = Stm32Config.model_validate(
        {
            "project": {"name": "i2c_warn", "mcu": "STM32H723ZG"},
            "clock": {"source": "hse", "hse_hz": 25_000_000},
            "peripherals": {
                "i2c": {"I2C1": {"scl": "PB6", "sda": "PB7", "speed_hz": 400_000, "timing": 0x10909CEC}}
            },
        }
    )
    ctx_warn = _build_template_context(
        config=cfg_warn,
        chip=chip,
        clock=solve_clock(chip, cfg_warn.clock),
        packs=_dummy_packs(tmp_path),
        cmsis_macro="STM32H723xx",
        startup_asm=tmp_path / "missing.s",
        system_c=tmp_path / "system.c",
        hal_sources=[],
    )
    assert any("I2C1 manual timing=0x10909CEC" in w for w in ctx_warn["warnings"])


def test_g4_fdcan_clock_selection_render(tmp_path: Path) -> None:
    chip = ChipInfo(
        name="STM32G431CB",
        family="STM32G4",
        line="STM32G431",
        core_name="cm4",
        memory_regions=[
            MemoryRegion("FLASH", "flash", 0x08000000, 131072),
            MemoryRegion("SRAM", "ram", 0x20000000, 32768),
        ],
        peripherals={
            "FDCAN1": PeripheralInfo(
                name="FDCAN1",
                address=0x40006400,
                kind="can",
                version="fdcan_v1",
                block="FDCAN",
                pins=[PinMuxOption("PA12", "TX", 9), PinMuxOption("PA11", "RX", 9)],
                interrupts={"IT0": "FDCAN1_IT0"},
                rcc={"enable": {"field": "FDCANEN"}},
            )
        },
        interrupts={"FDCAN1_IT0": 21},
    )
    cfg = Stm32Config.model_validate(
        {
            "project": {"name": "g4can", "mcu": "STM32G431CB"},
            "clock": {"source": "hse", "hse_hz": 24_000_000},
            "peripherals": {"can": {"FDCAN1": {"tx": "PA12", "rx": "PA11", "baud": 1_000_000}}},
        }
    )
    ctx = _build_template_context(
        config=cfg,
        chip=chip,
        clock=solve_clock(chip, cfg.clock),
        packs=_dummy_packs(tmp_path, series="g4"),
        cmsis_macro="STM32G431xx",
        startup_asm=tmp_path / "missing.s",
        system_c=tmp_path / "system.c",
        hal_sources=[],
    )
    periph_c = _jinja_env().get_template("board_periph.c.j2").render(**ctx)
    assert "PeriphClkInitStruct.PeriphClockSelection = RCC_PERIPHCLK_FDCAN;" in periph_c
    assert "PeriphClkInitStruct.FdcanClockSelection = RCC_FDCANCLKSOURCE_PCLK1;" in periph_c


def test_generate_project_incremental_and_stale_cleanup(tmp_path: Path, monkeypatch) -> None:
    import os
    import time
    from stm32cube_cli import generator as gen_mod

    proj = tmp_path / "proj"
    proj.mkdir()
    toml = proj / "stm32.toml"
    toml.write_text(
        """
[project]
name = "inc"
mcu = "STM32H723VG"

[clock]
source = "hse"
hse_hz = 25000000

[hal]
timebase = "TIM6"
""",
        encoding="utf-8",
    )

    packs_dir = tmp_path / "packs"
    packs_dir.mkdir()
    (packs_dir / "stm32h7xx_hal_conf_template.h").write_text(
        "#define HAL_MODULE_ENABLED\n#define HSE_VALUE ((uint32_t)25000000)\n#define TICK_INT_PRIORITY 0U\n",
        encoding="utf-8",
    )
    (packs_dir / "stm32h7xx_hal.c").write_text("// stub", encoding="utf-8")
    startup = packs_dir / "startup_stm32h723xx.s"
    startup.write_text(".word TIM6_DAC_IRQHandler\n", encoding="utf-8")
    system_c = packs_dir / "system_stm32h7xx.c"
    system_c.write_text("// stub", encoding="utf-8")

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
            "TIM6": PeripheralInfo(
                name="TIM6",
                address=0x40001000,
                kind="timer",
                version="v1",
                block="TIM_BASIC",
                interrupts={"UP": "TIM6_DAC"},
                rcc={"bus_clock": "PCLK1", "enable": {"field": "TIM6EN"}},
            )
        },
        interrupts={"TIM6_DAC": 54},
    )
    monkeypatch.setattr(gen_mod, "get_chip_info_safe", lambda _mcu, offline=False: chip)
    monkeypatch.setattr(gen_mod, "ensure_series_packs", lambda *a, **kw: _dummy_packs(packs_dir))
    monkeypatch.setattr(gen_mod, "resolve_device_files", lambda _p, _m: ("STM32H723xx", startup, system_c))

    res1 = gen_mod.generate_project(proj)
    tb_file = proj / "generated" / "hal_timebase_tim.c"
    assert tb_file.is_file()
    assert len(res1.files_written) == 10
    assert (proj / "generated" / "stm32.schema.json").is_file()
    assert res1.files_unchanged == []

    # Backdate mtime to prove unchanged files are not rewritten
    old_ts = time.time() - 10.0
    periph_file = proj / "generated" / "board_periph.c"
    os.utime(periph_file, (old_ts, old_ts))
    mtime_before = periph_file.stat().st_mtime

    res2 = gen_mod.generate_project(proj)
    assert res2.files_written == []
    assert len(res2.files_unchanged) == 10
    assert periph_file.stat().st_mtime == mtime_before

    # Switch back to SysTick and add a stale hal_conf from another series
    stale_conf = proj / "generated" / "stm32f4xx_hal_conf.h"
    stale_conf.write_text("// stale", encoding="utf-8")
    toml.write_text(
        """
[project]
name = "inc"
mcu = "STM32H723VG"

[clock]
source = "hse"
hse_hz = 25000000

[hal]
timebase = "SysTick"
""",
        encoding="utf-8",
    )
    res3 = gen_mod.generate_project(proj)
    assert not tb_file.exists()
    assert not stale_conf.exists()
    assert tb_file in res3.files_removed
    assert stale_conf in res3.files_removed


def test_hsi_without_hse_hz_and_sysclk_error_warning(tmp_path: Path) -> None:
    chip = _make_full_h7_chip()
    cfg_hsi = Stm32Config.model_validate(
        {
            "project": {"name": "hsi_demo", "mcu": "STM32H723ZG"},
            "clock": {"source": "hsi"},
        }
    )
    clk = solve_clock(chip, cfg_hsi.clock)
    assert clk.hse_hz is None
    assert clk.sysclk_hz == 480_000_000
    ctx = _build_template_context(
        config=cfg_hsi,
        chip=chip,
        clock=clk,
        packs=_dummy_packs(tmp_path),
        cmsis_macro="STM32H723xx",
        startup_asm=tmp_path / "missing.s",
        system_c=tmp_path / "system.c",
        hal_sources=[],
    )
    cmake = _jinja_env().get_template("stm32_generated.cmake.j2").render(**ctx)
    assert "HSE_VALUE=" not in cmake
    assert "NoneU" not in cmake

    # patch_hal_conf preserves HSE_VALUE when hse_hz is None
    tpl = tmp_path / "stm32h7xx_hal_conf_template.h"
    tpl.write_text("#define HAL_MODULE_ENABLED\n#define HSE_VALUE    ((uint32_t)25000000)\n", encoding="utf-8")
    patched = patch_hal_conf(tpl, {"MODULE"}, None)
    assert "#define HSE_VALUE    ((uint32_t)25000000)" in patched

    # sysclk_hz with nonzero error triggers warning
    cfg_err = Stm32Config.model_validate(
        {
            "project": {"name": "clk_err", "mcu": "STM32H723ZG"},
            "clock": {"source": "hse", "hse_hz": 25_000_000, "sysclk_hz": 480_123_456},
        }
    )
    clk_err = solve_clock(chip, cfg_err.clock)
    assert clk_err.error_hz > 0
    ctx_err = _build_template_context(
        config=cfg_err,
        chip=chip,
        clock=clk_err,
        packs=_dummy_packs(tmp_path),
        cmsis_macro="STM32H723xx",
        startup_asm=tmp_path / "missing.s",
        system_c=tmp_path / "system.c",
        hal_sources=[],
    )
    assert any("deviates from target" in w for w in ctx_err["warnings"])


def test_project_fields_cpp_flags_and_gitignore(tmp_path: Path, monkeypatch) -> None:
    from stm32cube_cli import generator as gen_mod

    chip = _make_full_h7_chip()
    monkeypatch.setattr(gen_mod, "get_chip_info_safe", lambda _mcu, offline=False: chip)

    proj = tmp_path / "cpp_proj"
    written = gen_mod.init_project(proj, name="my_app", mcu="STM32H723ZG", clock_source="hsi", cpp=True)
    assert (proj / ".gitignore") in written
    gitignore = (proj / ".gitignore").read_text(encoding="utf-8")
    assert "build/" in gitignore
    assert "generated/" in gitignore
    assert "compile_commands.json" in gitignore

    cmake_root = (proj / "CMakeLists.txt").read_text(encoding="utf-8")
    assert "set(CMAKE_CXX_STANDARD 17)" in cmake_root
    assert "set(CMAKE_CXX_STANDARD_REQUIRED ON)" in cmake_root

    cfg = Stm32Config.model_validate(
        {
            "project": {
                "name": "renamed_fw",
                "mcu": "STM32H723ZG",
                "c_standard": "17",
                "cpp": True,
                "cxx_standard": "20",
            },
            "clock": {"source": "hsi"},
        }
    )
    ctx = _build_template_context(
        config=cfg,
        chip=chip,
        clock=solve_clock(chip, cfg.clock),
        packs=_dummy_packs(tmp_path),
        cmsis_macro="STM32H723xx",
        startup_asm=tmp_path / "missing.s",
        system_c=tmp_path / "system.c",
        hal_sources=[],
    )
    gen_cmake = _jinja_env().get_template("stm32_generated.cmake.j2").render(**ctx)
    assert 'set(_STM32_OUT_NAME "renamed_fw")' in gen_cmake
    assert 'OUTPUT_NAME "${_STM32_OUT_NAME}"' in gen_cmake
    assert "C_STANDARD 17" in gen_cmake
    assert "CXX_STANDARD 20" in gen_cmake
    assert "CXX_STANDARD_REQUIRED ON" in gen_cmake
    assert "$<$<COMPILE_LANGUAGE:CXX>:-fno-exceptions -fno-rtti -fno-threadsafe-statics>" in gen_cmake
    assert "-Wl,-Map=${CMAKE_BINARY_DIR}/${_STM32_OUT_NAME}.map" in gen_cmake
    assert "$<TARGET_FILE_BASE_NAME:${TARGET_NAME}>.bin" in gen_cmake
    assert "$<TARGET_FILE_BASE_NAME:${TARGET_NAME}>.hex" in gen_cmake


def test_relocatable_packs_dir_and_flexible_output_name(tmp_path: Path, monkeypatch) -> None:
    cache_root = tmp_path / "cache"
    packs_root = cache_root / "packs"
    cmsis_inc = packs_root / "cmsis-core" / "v5.9.0" / "Include"
    dev_dir = packs_root / "cmsis-device-h7" / "v1.10.8"
    hal_src = packs_root / "stm32h7xx-hal-driver" / "v1.11.7" / "Src"
    hal_inc = packs_root / "stm32h7xx-hal-driver" / "v1.11.7" / "Inc"
    for d in (cmsis_inc, dev_dir / "Include", hal_src, hal_inc / "Legacy"):
        d.mkdir(parents=True, exist_ok=True)
    hal_c = hal_src / "stm32h7xx_hal.c"
    hal_c.write_text("", encoding="utf-8")
    startup = dev_dir / "startup_stm32h723xx.s"
    startup.write_text("", encoding="utf-8")
    system_c = dev_dir / "system_stm32h7xx.c"
    system_c.write_text("", encoding="utf-8")

    external_inc = tmp_path / "external_extra"
    external_inc.mkdir()

    monkeypatch.setenv("STM32CUBE_CLI_CACHE_DIR", str(cache_root))

    chip = _make_full_h7_chip()
    cfg = Stm32Config.model_validate(
        {
            "project": {"name": "reloc_fw", "mcu": "STM32H723ZG"},
            "clock": {"source": "hsi"},
        }
    )
    packs = SeriesPacks(
        series="h7",
        cmsis_core_dir=cmsis_inc.parent,
        cmsis_core_include=cmsis_inc,
        cmsis_device_dir=dev_dir,
        cmsis_device_include=dev_dir / "Include",
        hal_driver_dir=hal_src.parent,
        hal_driver_include=hal_inc,
        hal_driver_src=hal_src,
        cmsis_core_version="v5.9.0",
        cmsis_device_version="v1.10.8",
        hal_driver_version="v1.11.7",
    )
    ctx = _build_template_context(
        config=cfg,
        chip=chip,
        clock=solve_clock(chip, cfg.clock),
        packs=packs,
        cmsis_macro="STM32H723xx",
        startup_asm=startup,
        system_c=system_c,
        hal_sources=[hal_c, external_inc],
    )
    gen_cmake = _jinja_env().get_template("stm32_generated.cmake.j2").render(**ctx)

    assert str(packs_root.resolve()) not in gen_cmake
    assert "${STM32CUBE_CLI_PACKS_DIR}/cmsis-core/v5.9.0/Include" in gen_cmake
    assert "${STM32CUBE_CLI_PACKS_DIR}/stm32h7xx-hal-driver/v1.11.7/Inc/Legacy" in gen_cmake
    assert "${STM32CUBE_CLI_PACKS_DIR}/stm32h7xx-hal-driver/v1.11.7/Src/stm32h7xx_hal.c" in gen_cmake
    assert "${STM32CUBE_CLI_PACKS_DIR}/cmsis-device-h7/v1.10.8/system_stm32h7xx.c" in gen_cmake
    assert "${STM32CUBE_CLI_PACKS_DIR}/cmsis-device-h7/v1.10.8/startup_stm32h723xx.s" in gen_cmake
    assert external_inc.as_posix() in gen_cmake

    assert "stm32cube_cli/stm32cube_cli/Cache/packs" in gen_cmake
    assert "stm32cube_cli/Cache/packs" in gen_cmake
    assert "cmake_parse_arguments(_STM32 \"\" \"OUTPUT_NAME\" \"\" ${ARGN})" in gen_cmake
    assert "elseif(STM32_OUTPUT_NAME)" in gen_cmake
    assert 'elseif("${TARGET_NAME}" STREQUAL "${CMAKE_PROJECT_NAME}")' in gen_cmake
    assert 'set(_STM32_OUT_NAME "reloc_fw")' in gen_cmake


def test_generate_project_pack_lock_precedence(tmp_path: Path, monkeypatch) -> None:
    from stm32cube_cli import generator as gen_mod

    proj = tmp_path / "lock_proj"
    proj.mkdir()
    packs_dir = tmp_path / "packs"
    packs_dir.mkdir()
    (packs_dir / "stm32h7xx_hal_conf_template.h").write_text(
        "#define HAL_MODULE_ENABLED\n#define HSE_VALUE ((uint32_t)25000000)\n#define TICK_INT_PRIORITY 0U\n",
        encoding="utf-8",
    )
    (packs_dir / "stm32h7xx_hal.c").write_text("// stub", encoding="utf-8")
    startup = packs_dir / "startup_stm32h723xx.s"
    startup.write_text("", encoding="utf-8")
    system_c = packs_dir / "system_stm32h7xx.c"
    system_c.write_text("// stub", encoding="utf-8")

    chip = _make_full_h7_chip()
    seen: list[dict[str, object]] = []

    def _fake_ensure(series, hal_version=None, cmsis_version=None, cmsis_device_version=None, refresh=False, offline=False):
        seen.append(
            {
                "series": series,
                "hal": hal_version,
                "core": cmsis_version,
                "dev": cmsis_device_version,
                "refresh": refresh,
            }
        )
        return SeriesPacks(
            series=series,
            cmsis_core_dir=packs_dir,
            cmsis_core_include=packs_dir,
            cmsis_device_dir=packs_dir,
            cmsis_device_include=packs_dir,
            hal_driver_dir=packs_dir,
            hal_driver_include=packs_dir,
            hal_driver_src=packs_dir,
            cmsis_core_version=cmsis_version or "v5.9.0",
            cmsis_device_version=cmsis_device_version or "v1.10.8",
            hal_driver_version=hal_version or "v1.11.7",
        )

    monkeypatch.setattr(gen_mod, "get_chip_info_safe", lambda _mcu, offline=False: chip)
    monkeypatch.setattr(gen_mod, "ensure_series_packs", _fake_ensure)
    monkeypatch.setattr(gen_mod, "resolve_device_files", lambda _p, _m: ("STM32H723xx", startup, system_c))

    # 1. Cold lock: resolves defaults and writes stm32.lock
    toml = proj / "stm32.toml"
    toml.write_text('[project]\nname = "lk"\nmcu = "STM32H723ZG"\n\n[clock]\nsource = "hsi"\n', encoding="utf-8")
    gen_mod.generate_project(proj)
    assert seen[-1] == {"series": "h7", "hal": None, "core": None, "dev": None, "refresh": False}
    assert (proj / "stm32.lock").is_file()

    # 2. Warm lock: passes locked versions
    gen_mod.generate_project(proj)
    assert seen[-1] == {"series": "h7", "hal": "v1.11.7", "core": "v5.9.0", "dev": "v1.10.8", "refresh": False}

    # 3. stm32.toml override wins over stm32.lock
    toml.write_text(
        '[project]\nname = "lk"\nmcu = "STM32H723ZG"\nhal_version = "v1.11.5"\n'
        'cmsis_device_version = "v1.10.6"\n\n[clock]\nsource = "hsi"\n',
        encoding="utf-8",
    )
    gen_mod.generate_project(proj)
    assert seen[-1] == {"series": "h7", "hal": "v1.11.5", "core": "v5.9.0", "dev": "v1.10.6", "refresh": False}

    # 4. refresh_packs=True skips lock (but keeps stm32.toml overrides)
    gen_mod.generate_project(proj, refresh_packs=True)
    assert seen[-1] == {"series": "h7", "hal": "v1.11.5", "core": None, "dev": "v1.10.6", "refresh": True}

    # 5. Mismatched series lock is ignored
    (proj / "stm32.lock").write_text(
        'version = 1\nseries = "f4"\n\n[packs]\ncmsis_core = "v5.9.0"\ncmsis_device = "v2.6.9"\nhal_driver = "v1.8.6"\n',
        encoding="utf-8",
    )
    toml.write_text('[project]\nname = "lk"\nmcu = "STM32H723ZG"\n\n[clock]\nsource = "hsi"\n', encoding="utf-8")
    gen_mod.generate_project(proj)
    assert seen[-1] == {"series": "h7", "hal": None, "core": None, "dev": None, "refresh": False}


def test_shared_timebase_and_user_tim_irq_merged(tmp_path: Path) -> None:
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
            "TIM8": PeripheralInfo(
                name="TIM8",
                address=0x40010400,
                kind="timer",
                version="v1",
                block="TIM_ADV",
                interrupts={"UP": "TIM8_UP_TIM13"},
                rcc={"bus_clock": "PCLK2", "enable": {"field": "TIM8EN"}},
            ),
            "TIM13": PeripheralInfo(
                name="TIM13",
                address=0x40001C00,
                kind="timer",
                version="v1",
                block="TIM_GP16",
                interrupts={"GLOBAL": "TIM8_UP_TIM13"},
                rcc={"bus_clock": "PCLK1", "enable": {"field": "TIM13EN"}},
            ),
        },
        interrupts={"TIM8_UP_TIM13": 44},
    )
    cfg = Stm32Config.model_validate(
        {
            "project": {"name": "tb_shared", "mcu": "STM32H723VG"},
            "clock": {"source": "hsi"},
            "hal": {"timebase": "TIM13", "timebase_irq_priority": 5},
            "peripherals": {"tim": {"TIM8": {"period": 999, "irq": True, "irq_priority": 5}}},
        }
    )
    ctx = _build_template_context(
        config=cfg,
        chip=chip,
        clock=solve_clock(chip, cfg.clock),
        packs=_dummy_packs(tmp_path),
        cmsis_macro="STM32H723xx",
        startup_asm=tmp_path / "missing.s",
        system_c=tmp_path / "system.c",
        hal_sources=[],
    )
    it_c = _jinja_env().get_template("stm32_it.c.j2").render(**ctx)
    assert it_c.count("void TIM8_UP_TIM13_IRQHandler(void)") == 1
    assert "HAL_TIM_IRQHandler(&htim13);" in it_c
    assert "HAL_TIM_IRQHandler(&htim8);" in it_c


def test_config_stamp_and_needs_regeneration(tmp_path: Path, monkeypatch) -> None:
    from stm32cube_cli import generator as gen_mod

    proj = tmp_path / "stamp_proj"
    proj.mkdir()
    packs_dir = tmp_path / "packs"
    packs_dir.mkdir()
    (packs_dir / "stm32h7xx_hal_conf_template.h").write_text(
        "#define HAL_MODULE_ENABLED\n#define HSE_VALUE ((uint32_t)25000000)\n#define TICK_INT_PRIORITY 0U\n",
        encoding="utf-8",
    )
    (packs_dir / "stm32h7xx_hal.c").write_text("// stub", encoding="utf-8")
    startup = packs_dir / "startup_stm32h723xx.s"
    startup.write_text("", encoding="utf-8")
    system_c = packs_dir / "system_stm32h7xx.c"
    system_c.write_text("// stub", encoding="utf-8")

    monkeypatch.setattr(gen_mod, "get_chip_info_safe", lambda _mcu, offline=False: _make_full_h7_chip())
    monkeypatch.setattr(gen_mod, "ensure_series_packs", lambda *a, **kw: _dummy_packs(packs_dir))
    monkeypatch.setattr(gen_mod, "resolve_device_files", lambda _p, _m: ("STM32H723xx", startup, system_c))

    toml = proj / "stm32.toml"
    toml.write_text('[project]\nname = "st"\nmcu = "STM32H723ZG"\n\n[clock]\nsource = "hsi"\n', encoding="utf-8")
    assert gen_mod.needs_regeneration(proj) is True

    gen_mod.generate_project(proj)
    assert (proj / "generated" / gen_mod.STAMP_FILENAME).is_file()
    assert gen_mod.needs_regeneration(proj) is False

    # Editing stm32.toml triggers regeneration
    toml.write_text(
        '[project]\nname = "st2"\nmcu = "STM32H723ZG"\n\n[clock]\nsource = "hsi"\n',
        encoding="utf-8",
    )
    assert gen_mod.needs_regeneration(proj) is True

    gen_mod.generate_project(proj)
    assert gen_mod.needs_regeneration(proj) is False

    # Editing stm32.lock also triggers regeneration
    lock = proj / "stm32.lock"
    lock.write_text(lock.read_text(encoding="utf-8") + "\n# changed\n", encoding="utf-8")
    assert gen_mod.needs_regeneration(proj) is True


def test_console_redirection_and_physical_timing(tmp_path: Path) -> None:
    from stm32cube_cli.generator import solve_spi_prescaler, solve_tim_freq

    # SPI max_freq_hz solver
    assert solve_spi_prescaler(80_000_000.0, 10_000_000) == (8, 10_000_000.0)
    assert solve_spi_prescaler(80_000_000.0, 12_000_000) == (8, 10_000_000.0)
    with pytest.raises(ValueError, match="Cannot meet SPI max_freq_hz"):
        solve_spi_prescaler(80_000_000.0, 100_000)

    # TIM freq_hz solver (16-bit and 32-bit)
    psc16, arr16, freq16 = solve_tim_freq(240_000_000.0, 1000.0, is_32bit=False)
    assert 0 <= psc16 <= 65535 and 1 <= arr16 <= 65535
    assert abs(freq16 - 1000.0) < 1e-6

    psc32, arr32, freq32 = solve_tim_freq(240_000_000.0, 1000.0, is_32bit=True)
    assert psc32 == 0 and arr32 == 239_999
    assert abs(freq32 - 1000.0) < 1e-6

    with pytest.raises(ValueError, match="too high"):
        solve_tim_freq(1_000_000.0, 1_000_000.0)
    with pytest.raises(ValueError, match="too low"):
        solve_tim_freq(240_000_000.0, 0.01, is_32bit=False)

    # UART console redirection + SPI.max_freq_hz + TIM.freq_hz rendering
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
            "USART1": PeripheralInfo(
                name="USART1",
                address=0x40011000,
                kind="usart",
                version="v4",
                block="USART",
                pins=[PinMuxOption("PA9", "TX", 7), PinMuxOption("PA10", "RX", 7)],
                rcc={"enable": {"field": "USART1EN"}},
            ),
            "SPI1": PeripheralInfo(
                name="SPI1",
                address=0x40013000,
                kind="spi",
                version="v3",
                block="SPI",
                pins=[PinMuxOption("PA5", "SCK", 5)],
                rcc={"enable": {"field": "SPI1EN"}},
            ),
            "TIM2": PeripheralInfo(
                name="TIM2",
                address=0x40000000,
                kind="timer",
                version="v1",
                block="TIM_GP32",
                rcc={"bus_clock": "PCLK1", "enable": {"field": "TIM2EN"}},
            ),
        },
        interrupts={},
    )
    cfg = Stm32Config.model_validate(
        {
            "project": {"name": "con_demo", "mcu": "STM32H723VG"},
            "clock": {"source": "hsi"},
            "console": {"target": "USART1", "crlf": True, "timeout_ms": 50},
            "peripherals": {
                "uart": {"USART1": {"tx": "PA9", "rx": "PA10"}},
                "spi": {"SPI1": {"sck": "PA5", "max_freq_hz": 12_000_000}},
                "tim": {"TIM2": {"freq_hz": 1000.0}},
            },
        }
    )
    ctx = _build_template_context(
        config=cfg,
        chip=chip,
        clock=solve_clock(chip, cfg.clock),
        packs=_dummy_packs(tmp_path),
        cmsis_macro="STM32H723xx",
        startup_asm=tmp_path / "missing.s",
        system_c=tmp_path / "system.c",
        hal_sources=[],
    )
    assert ctx["spis"][0]["prescaler_macro"] == "SPI_BAUDRATEPRESCALER_8"
    assert ctx["tims"][0]["prescaler"] == 0 and ctx["tims"][0]["period"] == 239_999
    syscalls_c = _jinja_env().get_template("syscalls.c.j2").render(**ctx)
    assert "HAL_UART_Transmit(&huart1," in syscalls_c
    assert "50U" in syscalls_c
    assert "ptr[i - 1] != '\\r'" in syscalls_c

    # ITM console rendering
    cfg_itm = Stm32Config.model_validate(
        {"project": {"name": "itm", "mcu": "STM32H723VG"}, "clock": {"source": "hsi"}, "console": {"target": "itm"}}
    )
    ctx_itm = _build_template_context(cfg_itm, chip, solve_clock(chip, cfg_itm.clock))
    assert "ITM_SendChar" in _jinja_env().get_template("syscalls.c.j2").render(**ctx_itm)

    # ITM rejected on Cortex-M0
    cm0_chip = ChipInfo(
        name="STM32F030F4",
        family="STM32F0",
        line="STM32F030",
        core_name="cm0",
        memory_regions=[MemoryRegion("FLASH", "flash", 0x08000000, 16384), MemoryRegion("SRAM", "ram", 0x20000000, 4096)],
        peripherals={},
        interrupts={},
    )
    with pytest.raises(ValueError, match="no SWO/ITM"):
        _build_template_context(cfg_itm, cm0_chip, solve_clock(cm0_chip, cfg_itm.clock))

    # RX-only UART rejected for console
    cfg_rx = Stm32Config.model_validate(
        {
            "project": {"name": "rx", "mcu": "STM32H723VG"},
            "clock": {"source": "hsi"},
            "console": {"target": "USART1"},
            "peripherals": {"uart": {"USART1": {"mode": "rx", "rx": "PA10"}}},
        }
    )
    with pytest.raises(ValueError, match="must enable TX"):
        _build_template_context(cfg_rx, chip, solve_clock(chip, cfg_rx.clock))


def test_granular_and_per_peripheral_init_api(tmp_path: Path) -> None:
    chip = ChipInfo(
        name="STM32H723VG",
        family="STM32H7",
        line="STM32H723/733",
        core_name="cm7",
        memory_regions=[
            MemoryRegion("FLASH", "flash", 0x08000000, 1048576),
            MemoryRegion("DTCM", "ram", 0x20000000, 131072),
        ],
        dma_channels=[ChipDmaChannel("DMA1_CH0", "DMA1", 0, "DMAMUX1")],
        peripherals={
            "USART1": PeripheralInfo(
                name="USART1",
                address=0x40011000,
                kind="usart",
                version="v4",
                block="USART",
                pins=[PinMuxOption("PA9", "TX", 7), PinMuxOption("PA10", "RX", 7)],
                interrupts={"GLOBAL": "USART1"},
                rcc={"enable": {"field": "USART1EN"}},
                dma_options=[PeripheralDmaOption("RX", dmamux="DMAMUX1", request=41)],
            ),
            "SPI2": PeripheralInfo(
                name="SPI2",
                address=0x40003800,
                kind="spi",
                version="v3",
                block="SPI",
                pins=[PinMuxOption("PB13", "SCK", 5)],
                rcc={"enable": {"field": "SPI2EN"}},
            ),
            "I2C1": PeripheralInfo(
                name="I2C1",
                address=0x40005400,
                kind="i2c",
                version="v2",
                block="I2C",
                pins=[PinMuxOption("PB6", "SCL", 4), PinMuxOption("PB7", "SDA", 4)],
                rcc={"enable": {"field": "I2C1EN"}},
            ),
            "TIM2": PeripheralInfo(
                name="TIM2",
                address=0x40000000,
                kind="timer",
                version="v1",
                block="TIM_GP32",
                rcc={"bus_clock": "PCLK1", "enable": {"field": "TIM2EN"}},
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
            "ADC1": PeripheralInfo(
                name="ADC1",
                address=0x40022000,
                kind="adc",
                version="v3",
                block="ADC",
                pins=[PinMuxOption("PC4", "INP4", None)],
                rcc={"enable": {"field": "ADC12EN"}},
            ),
        },
        interrupts={"USART1": 37, "FDCAN1_IT0": 19},
    )
    cfg = Stm32Config.model_validate(
        {
            "project": {"name": "granular", "mcu": "STM32H723VG"},
            "clock": {"source": "hse", "hse_hz": 25_000_000},
            "peripherals": {
                "uart": {"USART1": {"tx": "PA9", "rx": "PA10", "dma": {"rx": {"mode": "circular", "irq": True}}}},
                "spi": {"SPI2": {"sck": "PB13"}},
                "i2c": {"I2C1": {"scl": "PB6", "sda": "PB7"}},
                "tim": {"TIM2": {"freq_hz": 1000.0}},
                "can": {"FDCAN1": {"tx": "PD1", "rx": "PD0", "baud": 1_000_000}},
                "adc": {"ADC1": {"channels": {4: "PC4"}}},
            },
        }
    )
    ctx = _build_template_context(cfg, chip, solve_clock(chip, cfg.clock), packs=_dummy_packs(tmp_path))
    env = _jinja_env()
    header_h = env.get_template("board_config.h.j2").render(**ctx)
    periph_c = env.get_template("board_periph.c.j2").render(**ctx)

    for decl in (
        "void board_core_init(void);",
        "void board_gpio_init(void);",
        "void board_dma_init(void);",
        "void board_uart_init(void);",
        "void board_init_usart1(void);",
        "void board_spi_init(void);",
        "void board_init_spi2(void);",
        "void board_i2c_init(void);",
        "void board_init_i2c1(void);",
        "void board_tim_init(void);",
        "void board_init_tim2(void);",
        "void board_can_init(void);",
        "void board_init_fdcan1(void);",
        "void board_adc_init(void);",
        "void board_init_adc1(void);",
    ):
        assert decl in header_h

    assert "static void board_" not in periph_c
    assert "__attribute__((weak)) void board_init(void)" in periph_c

    dma_fn = periph_c.split("void board_dma_init(void)", 1)[1].split("void board_init_usart1(void)", 1)[0]
    assert "__HAL_RCC_DMA1_CLK_ENABLE();" in dma_fn
    assert "HAL_NVIC_EnableIRQ" not in dma_fn

    uart_msp = periph_c.split("void HAL_UART_MspInit(", 1)[1].split("void board_init_spi2(", 1)[0]
    assert (
        uart_msp.index("__HAL_RCC_DMA1_CLK_ENABLE();")
        < uart_msp.index("HAL_DMA_Init(&hdma_usart1_rx)")
        < uart_msp.index("__HAL_LINKDMA(huart, hdmarx, hdma_usart1_rx);")
        < uart_msp.index("HAL_NVIC_SetPriority(DMA1_STREAM0_IRQn, 5, 0);")
        < uart_msp.index("HAL_NVIC_EnableIRQ(DMA1_STREAM0_IRQn);")
    )

    for call in (
        "board_init_usart1();",
        "board_init_spi2();",
        "board_init_i2c1();",
        "board_init_tim2();",
        "board_init_fdcan1();",
        "board_init_adc1();",
    ):
        assert call in periph_c
