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


def test_zero_init_mpu_cache_audit_and_freertos_heap(tmp_path: Path) -> None:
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
    env = _jinja_env()

    # 1) Full H7 D2 non-cacheable + zero_init + FreeRTOS default heap = 0x0
    cfg_ok = Stm32Config.model_validate(
        {
            "project": {"name": "h7_safe", "mcu": "STM32H723VG"},
            "clock": {"source": "hse", "hse_hz": 25_000_000},
            "hal": {"rtos": "freertos", "timebase": "TIM6"},
            "linker": {
                "primary_ram": "AXISRAM",
                "regions": {
                    "RAM_D2": {"origin": 0x30000000, "size": 32768, "kind": "ram", "cacheable": False},
                },
                "sections": {
                    "dma_buffer": {"region": "RAM_D2", "align": 32, "noload": True, "zero_init": True},
                },
            },
            "peripherals": {
                "uart": {"USART1": {"tx": "PA9", "rx": "PA10", "dma": {"rx": {"mode": "circular"}}}}
            },
        }
    )
    ctx_ok = _build_template_context(
        config=cfg_ok,
        chip=chip,
        clock=solve_clock(chip, cfg_ok.clock),
        packs=packs,
        cmsis_macro="STM32H723xx",
    )
    assert ctx_ok["warnings"] == []
    assert ctx_ok["heap_size_hex"] == "0x0"

    periph_c = env.get_template("board_periph.c.j2").render(**ctx_ok)
    header_h = env.get_template("board_config.h.j2").render(**ctx_ok)
    ld = env.get_template("linker.ld.j2").render(**ctx_ok)
    assert "_Min_Heap_Size = 0x0;" in ld
    assert "void board_mpu_init(void);" in header_h
    assert "void board_zero_noload_sections(void);" in header_h
    assert "__attribute__((weak)) void board_mpu_init(void)" in periph_c
    assert "MPU_REGION_SIZE_32KB" in periph_c
    assert "MPU_TEX_LEVEL1" in periph_c
    assert "MPU_ACCESS_NOT_CACHEABLE" in periph_c
    assert "__HAL_RCC_D2SRAM1_CLK_ENABLE();" in periph_c
    assert "extern uint8_t _sdma_buffer[];" in periph_c
    assert "extern uint8_t _edma_buffer[];" in periph_c
    assert "__DSB();" in periph_c

    core_body = periph_c.split("void board_core_init(void)", 1)[1].split("void board_init(void)", 1)[0]
    assert (
        core_body.index("board_mpu_init();")
        < core_body.index("board_pre_init();")
        < core_body.index("board_zero_noload_sections();")
        < core_body.index("SCB_EnableICache();")
        < core_body.index("SCB_EnableDCache();")
        < core_body.index("HAL_Init();")
    )
    assert "__attribute__((weak)) void board_init(void)" in periph_c
    init_body = periph_c.split("__attribute__((weak)) void board_init(void)", 1)[1]
    assert "board_core_init();" in init_body

    # 2) Bare-metal default heap = 0x400; explicit heap overrides FreeRTOS default
    cfg_bm = Stm32Config.model_validate(
        {
            "project": {"name": "bm", "mcu": "STM32H723VG"},
            "clock": {"source": "hse", "hse_hz": 25_000_000},
        }
    )
    assert _build_template_context(cfg_bm, chip, solve_clock(chip, cfg_bm.clock))["heap_size_hex"] == "0x400"

    cfg_rtos_override = Stm32Config.model_validate(
        {
            "project": {"name": "rtos_ovr", "mcu": "STM32H723VG"},
            "clock": {"source": "hse", "hse_hz": 25_000_000},
            "hal": {"rtos": "freertos", "timebase": "TIM6"},
            "build": {"heap_size": 0x800},
        }
    )
    assert (
        _build_template_context(cfg_rtos_override, chip, solve_clock(chip, cfg_rtos_override.clock))["heap_size_hex"]
        == "0x800"
    )

    # 3) Explicit [mpu.regions.*] overrides matching [linker.regions.*].cacheable
    cfg_override = Stm32Config.model_validate(
        {
            "project": {"name": "mpu_ovr", "mcu": "STM32H723VG"},
            "clock": {"source": "hse", "hse_hz": 25_000_000},
            "linker": {
                "regions": {"RAM_D2": {"origin": 0x30000000, "size": 32768, "kind": "ram", "cacheable": False}}
            },
            "mpu": {
                "regions": {
                    "ram_d2_wb": {
                        "origin": 0x30000000,
                        "size": 32768,
                        "cacheable": True,
                        "bufferable": True,
                        "shareable": True,
                        "access": "ro",
                    }
                }
            },
        }
    )
    ctx_ovr = _build_template_context(cfg_override, chip, solve_clock(chip, cfg_override.clock))
    assert len(ctx_ovr["mpu_regions"]) == 1
    assert ctx_ovr["mpu_regions"][0]["name"] == "ram_d2_wb"
    assert ctx_ovr["mpu_regions"][0]["cacheable"] is True
    assert ctx_ovr["mpu_regions"][0]["access_macro"] == "MPU_REGION_PRIV_RO_URO"

    # 4) Missing non-cacheable MPU emits both general DMA and targeted .dma_buffer warnings
    cfg_warn = Stm32Config.model_validate(
        {
            "project": {"name": "h7_warn", "mcu": "STM32H723VG"},
            "clock": {"source": "hse", "hse_hz": 25_000_000},
            "linker": {
                "regions": {"RAM_D2": {"origin": 0x30000000, "size": 32768, "kind": "ram"}},
                "sections": {"dma_buffer": {"region": "RAM_D2", "align": 32, "noload": True}},
            },
            "peripherals": {
                "uart": {"USART1": {"tx": "PA9", "rx": "PA10", "dma": {"rx": {"mode": "circular"}}}}
            },
        }
    )
    ctx_warn = _build_template_context(cfg_warn, chip, solve_clock(chip, cfg_warn.clock))
    assert any("no non-cacheable MPU region is declared" in w for w in ctx_warn["warnings"])
    assert any(".dma_buffer" in w and "RAM_D2" in w for w in ctx_warn["warnings"])

    # 5) Disabling D-Cache/I-Cache suppresses SCB_Enable*Cache() and warnings
    cfg_nocache = Stm32Config.model_validate(
        {
            "project": {"name": "h7_nc", "mcu": "STM32H723VG"},
            "clock": {"source": "hse", "hse_hz": 25_000_000},
            "hal": {"enable_icache": False, "enable_dcache": False},
            "linker": {
                "regions": {"RAM_D2": {"origin": 0x30000000, "size": 32768, "kind": "ram"}},
                "sections": {"dma_buffer": {"region": "RAM_D2", "align": 32, "noload": True}},
            },
            "peripherals": {
                "uart": {"USART1": {"tx": "PA9", "rx": "PA10", "dma": {"rx": {"mode": "circular"}}}}
            },
        }
    )
    ctx_nc = _build_template_context(cfg_nocache, chip, solve_clock(chip, cfg_nocache.clock))
    assert ctx_nc["warnings"] == []
    periph_nc = env.get_template("board_periph.c.j2").render(**ctx_nc)
    assert "SCB_EnableICache();" not in periph_nc
    assert "SCB_EnableDCache();" not in periph_nc

    # 6) Validation errors: zero_init on flash, cacheable on flash, bad size/align, cm0, overflow
    cfg_flash_zi = Stm32Config.model_validate(
        {
            "project": {"name": "bad1", "mcu": "STM32H723VG"},
            "clock": {"source": "hse", "hse_hz": 25_000_000},
            "linker": {
                "regions": {
                    "FLASH": {"origin": 0x08000000, "size": 917504, "kind": "flash"},
                    "FLASH_PARAM": {"origin": 0x080E0000, "size": 131072, "kind": "flash"},
                },
                "sections": {"param_store": {"region": "FLASH_PARAM", "zero_init": True}},
            },
        }
    )
    with pytest.raises(ValueError, match="zero_init is only supported on RAM regions"):
        _build_template_context(cfg_flash_zi, chip, solve_clock(chip, cfg_flash_zi.clock))

    cfg_flash_cache = Stm32Config.model_validate(
        {
            "project": {"name": "bad2", "mcu": "STM32H723VG"},
            "clock": {"source": "hse", "hse_hz": 25_000_000},
            "linker": {
                "regions": {"FLASH": {"origin": 0x08000000, "size": 917504, "kind": "flash", "cacheable": False}}
            },
        }
    )
    with pytest.raises(ValueError, match="only supported on RAM regions"):
        _build_template_context(cfg_flash_cache, chip, solve_clock(chip, cfg_flash_cache.clock))

    cfg_bad_size = Stm32Config.model_validate(
        {
            "project": {"name": "bad3", "mcu": "STM32H723VG"},
            "clock": {"source": "hse", "hse_hz": 25_000_000},
            "mpu": {"regions": {"r0": {"origin": 0x30000000, "size": 48000}}},
        }
    )
    with pytest.raises(ValueError, match="power of 2"):
        _build_template_context(cfg_bad_size, chip, solve_clock(chip, cfg_bad_size.clock))

    cfg_bad_align = Stm32Config.model_validate(
        {
            "project": {"name": "bad4", "mcu": "STM32H723VG"},
            "clock": {"source": "hse", "hse_hz": 25_000_000},
            "mpu": {"regions": {"r0": {"origin": 0x30001000, "size": 32768}}},
        }
    )
    with pytest.raises(ValueError, match="not aligned"):
        _build_template_context(cfg_bad_align, chip, solve_clock(chip, cfg_bad_align.clock))

    cfg_too_many_cm7 = Stm32Config.model_validate(
        {
            "project": {"name": "bad5", "mcu": "STM32H723VG"},
            "clock": {"source": "hse", "hse_hz": 25_000_000},
            "mpu": {"regions": {f"r{i}": {"origin": 0x30000000 + i * 1024, "size": 1024} for i in range(17)}},
        }
    )
    with pytest.raises(ValueError, match="limit of 16"):
        _build_template_context(cfg_too_many_cm7, chip, solve_clock(chip, cfg_too_many_cm7.clock))

    f4_chip = _make_f4_chip()
    cfg_too_many_cm4 = Stm32Config.model_validate(
        {
            "project": {"name": "bad6", "mcu": "STM32F407VG"},
            "clock": {"source": "hse", "hse_hz": 8_000_000},
            "mpu": {"regions": {f"r{i}": {"origin": 0x20000000 + i * 1024, "size": 1024} for i in range(9)}},
        }
    )
    with pytest.raises(ValueError, match="limit of 8"):
        _build_template_context(cfg_too_many_cm4, f4_chip, solve_clock(f4_chip, cfg_too_many_cm4.clock))

    cm0_chip = ChipInfo(
        name="STM32F030F4",
        family="STM32F0",
        line="STM32F030",
        core_name="cm0",
        memory_regions=[
            MemoryRegion("FLASH", "flash", 0x08000000, 16384),
            MemoryRegion("SRAM", "ram", 0x20000000, 4096),
        ],
        peripherals={},
        interrupts={},
    )
    cfg_cm0 = Stm32Config.model_validate(
        {
            "project": {"name": "bad7", "mcu": "STM32F030F4"},
            "clock": {"source": "hsi"},
            "mpu": {"regions": {"r0": {"origin": 0x20000000, "size": 1024}}},
        }
    )
    with pytest.raises(ValueError, match="not supported"):
        _build_template_context(cfg_cm0, cm0_chip, solve_clock(cm0_chip, cfg_cm0.clock))
