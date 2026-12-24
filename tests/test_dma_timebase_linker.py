"""Tests for DMA/DMAMUX resolution, HAL TIM timebase, FreeRTOS IT handling, and linker overrides."""

from pathlib import Path

import pytest

from stm32cube_cli.chip_db import (
    ChipDmaChannel,
    ChipInfo,
    MemoryRegion,
    PeripheralDmaOption,
    PeripheralInfo,
    PinMuxOption,
    resolve_dma_assignments,
)
from stm32cube_cli.clock_solver import solve_clock
from stm32cube_cli.config import Stm32Config
from stm32cube_cli.generator import _build_template_context, _jinja_env, patch_hal_conf
from stm32cube_cli.packs import SeriesPacks, parse_startup_irq_handlers


def _make_h7_chip() -> ChipInfo:
    return ChipInfo(
        name="STM32H723VG",
        family="STM32H7",
        line="STM32H723/733",
        core_name="cm7",
        memory_regions=[
            MemoryRegion("FLASH", "flash", 0x08000000, 1048576),
            MemoryRegion("DTCM", "ram", 0x20000000, 131072),
            MemoryRegion("AXISRAM", "ram", 0x24000000, 327680),
            MemoryRegion("SRAM1", "ram", 0x30000000, 16384),
            MemoryRegion("SRAM2", "ram", 0x30004000, 16384),
        ],
        dma_channels=[
            ChipDmaChannel("DMA1_CH0", "DMA1", 0, "DMAMUX1"),
            ChipDmaChannel("DMA1_CH1", "DMA1", 1, "DMAMUX1"),
            ChipDmaChannel("DMA2_CH0", "DMA2", 0, "DMAMUX1"),
        ],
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
                dma_options=[
                    PeripheralDmaOption("RX", dmamux="DMAMUX1", request=41),
                    PeripheralDmaOption("TX", dmamux="DMAMUX1", request=42),
                ],
            ),
            "UART5": PeripheralInfo(
                name="UART5",
                address=0x40005000,
                kind="usart",
                version="v4",
                block="USART",
                pins=[PinMuxOption("PD2", "RX", 8)],
                interrupts={"GLOBAL": "UART5"},
                rcc={"enable": {"field": "UART5EN"}},
                dma_options=[PeripheralDmaOption("RX", dmamux="DMAMUX1", request=65)],
            ),
            "TIM6": PeripheralInfo(
                name="TIM6",
                address=0x40001000,
                kind="timer",
                version="v1",
                block="TIM_BASIC",
                interrupts={"UP": "TIM6_DAC"},
                rcc={"bus_clock": "PCLK1", "enable": {"field": "TIM6EN"}},
            ),
        },
        interrupts={"USART1": 37, "UART5": 53, "TIM6_DAC": 54},
    )


def _make_f4_chip() -> ChipInfo:
    return ChipInfo(
        name="STM32F407VG",
        family="STM32F4",
        line="STM32F407",
        core_name="cm4",
        memory_regions=[
            MemoryRegion("FLASH", "flash", 0x08000000, 1048576),
            MemoryRegion("SRAM", "ram", 0x20000000, 131072),
        ],
        dma_channels=[
            ChipDmaChannel("DMA2_CH2", "DMA2", 2),
            ChipDmaChannel("DMA2_CH5", "DMA2", 5),
            ChipDmaChannel("DMA2_CH7", "DMA2", 7),
        ],
        peripherals={
            "USART1": PeripheralInfo(
                name="USART1",
                address=0x40011000,
                kind="usart",
                version="v2",
                block="USART",
                pins=[PinMuxOption("PA9", "TX", 7), PinMuxOption("PA10", "RX", 7)],
                interrupts={"GLOBAL": "USART1"},
                rcc={"enable": {"field": "USART1EN"}},
                dma_options=[
                    PeripheralDmaOption("RX", channel="DMA2_CH2", request=4),
                    PeripheralDmaOption("RX", channel="DMA2_CH5", request=4),
                    PeripheralDmaOption("TX", channel="DMA2_CH7", request=4),
                ],
            ),
        },
        interrupts={"USART1": 37},
    )


def test_h7_dma_auto_and_conflict() -> None:
    chip = _make_h7_chip()
    cfg = Stm32Config.model_validate(
        {
            "project": {"name": "demo", "mcu": "STM32H723VG"},
            "clock": {"source": "hse", "hse_hz": 25_000_000},
            "peripherals": {
                "uart": {
                    "USART1": {
                        "tx": "PA9",
                        "rx": "PA10",
                        "dma": {"rx": {"mode": "circular"}, "tx": {"stream": "DMA2_Stream0"}},
                    },
                    "UART5": {"mode": "rx", "rx": "PD2", "dma": {"rx": {}}},
                }
            },
        }
    )
    resolved = resolve_dma_assignments(chip, cfg)
    assert [(r.owner_periph, r.signal, r.instance_macro, r.request_int) for r in resolved] == [
        ("USART1", "RX", "DMA1_Stream0", 41),
        ("USART1", "TX", "DMA2_Stream0", 42),
        ("UART5", "RX", "DMA1_Stream1", 65),
    ]

    conflict_cfg = Stm32Config.model_validate(
        {
            "project": {"name": "bad", "mcu": "STM32H723VG"},
            "clock": {"source": "hse", "hse_hz": 25_000_000},
            "peripherals": {
                "uart": {
                    "USART1": {"tx": "PA9", "rx": "PA10", "dma": {"rx": {"stream": "DMA1_Stream0"}}},
                    "UART5": {"mode": "rx", "rx": "PD2", "dma": {"rx": {"stream": "DMA1_Stream0"}}},
                }
            },
        }
    )
    with pytest.raises(ValueError, match="DMA conflict on DMA1_Stream0"):
        resolve_dma_assignments(chip, conflict_cfg)


def test_f4_dma_stream_and_channel_mapping() -> None:
    chip = _make_f4_chip()
    cfg = Stm32Config.model_validate(
        {
            "project": {"name": "f4", "mcu": "STM32F407VG"},
            "clock": {"source": "hse", "hse_hz": 8_000_000},
            "peripherals": {
                "uart": {
                    "USART1": {
                        "tx": "PA9",
                        "rx": "PA10",
                        "dma": {"rx": {}, "tx": {"stream": "DMA2_Stream7"}},
                    }
                }
            },
        }
    )
    resolved = resolve_dma_assignments(chip, cfg)
    assert resolved[0].instance_macro == "DMA2_Stream2"
    assert resolved[0].is_f4_stream is True
    assert resolved[0].request_int == 4
    assert resolved[1].instance_macro == "DMA2_Stream7"


def test_startup_irq_casing_and_timebase_linker_render(tmp_path: Path) -> None:
    startup = tmp_path / "startup_stm32h723xx.s"
    startup.write_text(
        """
  .word DMA1_Stream0_IRQHandler
  .word TIM6_DAC_IRQHandler
  .word USART1_IRQHandler
""",
        encoding="utf-8",
    )
    irq_map = parse_startup_irq_handlers(startup)
    assert irq_map["DMA1_STREAM0"] == "DMA1_Stream0"
    assert irq_map["TIM6_DAC"] == "TIM6_DAC"

    hal_tpl = tmp_path / "stm32h7xx_hal_conf_template.h"
    hal_tpl.write_text("#define HAL_MODULE_ENABLED\n#define TICK_INT_PRIORITY 0U\n", encoding="utf-8")
    patched = patch_hal_conf(hal_tpl, {"MODULE"}, 24_000_000, tick_int_priority=15)
    assert "#define TICK_INT_PRIORITY    ((uint32_t)15U)" in patched

    chip = _make_h7_chip()
    cfg = Stm32Config.model_validate(
        {
            "project": {"name": "h7", "mcu": "STM32H723VG"},
            "clock": {"source": "hse", "hse_hz": 25_000_000},
            "hal": {"timebase": "TIM6", "timebase_irq_priority": 15, "rtos": "freertos"},
            "linker": {
                "primary_ram": "AXISRAM",
                "regions": {"RAM_D2": {"origin": 0x30000000, "size": 32768, "kind": "ram"}},
                "sections": {"dma_buffer": {"region": "RAM_D2", "align": 32, "noload": True}},
            },
            "peripherals": {
                "uart": {"USART1": {"tx": "PA9", "rx": "PA10", "irq": True, "dma": {"rx": {"mode": "circular"}}}}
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
        system_c=tmp_path / "system_stm32h7xx.c",
        hal_sources=[tmp_path / "stm32h7xx_hal.c"],
    )
    env = _jinja_env()
    it_c = env.get_template("stm32_it.c.j2").render(**ctx)
    tb_c = env.get_template("hal_timebase_tim.c.j2").render(**ctx)
    periph_c = env.get_template("board_periph.c.j2").render(**ctx)
    ld = env.get_template("linker.ld.j2").render(**ctx)

    assert "void SysTick_Handler(" not in it_c
    assert "void PendSV_Handler(" not in it_c
    assert "void TIM6_DAC_IRQHandler(void)" in it_c
    assert "void DMA1_Stream0_IRQHandler(void)" in it_c
    assert "RCC_APB1_DIV1" in tb_c
    assert "__HAL_LINKDMA(huart, hdmarx, hdma_usart1_rx);" in periph_c
    assert "UART_HandleTypeDef huart1;" in periph_c
    assert "board_pre_init();" in periph_c
    assert "RAM (xrw)       : ORIGIN = 0x24000000, LENGTH = 327680" in ld
    assert "RAM_D2 (xrw)    : ORIGIN = 0x30000000, LENGTH = 32768" in ld
    assert ".dma_buffer (NOLOAD) : ALIGN(32)" in ld
    assert "_sdma_buffer = .;" in ld


def test_multi_flash_regions_and_overlap_error(tmp_path: Path) -> None:
    chip = _make_h7_chip()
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
        cmsis_device_version="v1.10.8",
        hal_driver_version="v1.11.7",
    )
    cfg = Stm32Config.model_validate(
        {
            "project": {"name": "flash_param", "mcu": "STM32H723VG"},
            "clock": {"source": "hse", "hse_hz": 25_000_000},
            "linker": {
                "regions": {
                    "FLASH": {"origin": 0x08000000, "size": 917504, "kind": "flash"},
                    "FLASH_PARAM": {"origin": 0x080E0000, "size": 131072, "kind": "flash"},
                },
                "sections": {
                    "param_store": {"region": "FLASH_PARAM", "align": 4, "noload": True},
                },
            },
        }
    )
    ctx = _build_template_context(
        config=cfg,
        chip=chip,
        clock=solve_clock(chip, cfg.clock),
        packs=packs,
        cmsis_macro="STM32H723xx",
        startup_asm=tmp_path / "missing.s",
        system_c=tmp_path / "system.c",
        hal_sources=[],
    )
    ld = _jinja_env().get_template("linker.ld.j2").render(**ctx)
    assert "FLASH (rx)      : ORIGIN = 0x08000000, LENGTH = 917504" in ld
    assert "FLASH_PARAM (rx) : ORIGIN = 0x080E0000, LENGTH = 131072" in ld
    assert ld.index("FLASH (rx)") < ld.index("FLASH_PARAM (rx)")
    assert ".param_store (NOLOAD) : ALIGN(4)" in ld
    assert "} >FLASH_PARAM" in ld

    cfg_overlap = Stm32Config.model_validate(
        {
            "project": {"name": "flash_bad", "mcu": "STM32H723VG"},
            "clock": {"source": "hse", "hse_hz": 25_000_000},
            "linker": {
                "regions": {
                    "FLASH_PARAM": {"origin": 0x080E0000, "size": 131072, "kind": "flash"},
                },
            },
        }
    )
    with pytest.raises(ValueError, match="Overlapping flash regions"):
        _build_template_context(
            config=cfg_overlap,
            chip=chip,
            clock=solve_clock(chip, cfg_overlap.clock),
            packs=packs,
            cmsis_macro="STM32H723xx",
            startup_asm=tmp_path / "missing.s",
            system_c=tmp_path / "system.c",
            hal_sources=[],
        )
