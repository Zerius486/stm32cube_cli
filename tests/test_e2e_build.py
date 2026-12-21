"""End-to-end arm-none-eabi-gcc cross-compilation test for generated STM32H7 firmware."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from stm32cube_cli.builder import run_build
from stm32cube_cli.generator import check_project, generate_project, init_project
from stm32cube_cli.paths import get_chips_cache_dir, get_packs_cache_dir
from stm32cube_cli.size_analyzer import analyze_elf_size


def _h7_e2e_ready() -> bool:
    for tool in ("arm-none-eabi-gcc", "cmake", "ninja", "arm-none-eabi-nm", "arm-none-eabi-size"):
        if not shutil.which(tool):
            return False
    if not (get_chips_cache_dir() / "STM32H723VG.json").is_file():
        return False
    packs_root = get_packs_cache_dir()
    for repo in ("cmsis-core", "cmsis-device-h7", "stm32h7xx-hal-driver"):
        repo_dir = packs_root / repo
        if not repo_dir.is_dir() or not any(d.is_dir() and any(d.iterdir()) for d in repo_dir.iterdir()):
            return False
    return True


@pytest.mark.skipif(not _h7_e2e_ready(), reason="arm-none-eabi-gcc/cmake/ninja or cached H7 pack not available")
def test_h723_e2e_gen_build_size_and_weak_overrides(tmp_path: Path) -> None:
    proj = tmp_path / "h7_e2e"
    init_project(proj, name="h7_e2e", mcu="STM32H723VG", clock_source="hse", hse_hz=25_000_000, sysclk_hz=480_000_000)

    (proj / "stm32.toml").write_text(
        """
[project]
name = "h7_e2e"
mcu = "STM32H723VG"
c_standard = "11"
cpp = false

[clock]
source = "hse"
hse_hz = 25000000
sysclk_hz = 480000000

[hal]
timebase = "TIM6"
timebase_irq_priority = 15

[linker]
primary_ram = "AXISRAM"

[linker.regions.FLASH]
origin = 0x08000000
size = 917504
kind = "flash"

[linker.regions.FLASH_PARAM]
origin = 0x080E0000
size = 131072
kind = "flash"

[linker.regions.RAM_D2]
origin = 0x30000000
size = 32768
kind = "ram"

[linker.sections.param_store]
region = "FLASH_PARAM"
align = 4
noload = true

[linker.sections.dma_buffer]
region = "RAM_D2"
align = 32
noload = true

[peripherals.gpio.led]
pin = "PC13"
mode = "output_pp"
initial = "low"

[peripherals.gpio.btn_a]
pin = "PA5"
mode = "exti_rising"
pull = "up"
irq_priority = 3

[peripherals.gpio.btn_b]
pin = "PB8"
mode = "exti_falling"
pull = "up"
irq_priority = 3

[peripherals.uart.USART1]
baud = 921600
tx = "PA9"
rx = "PA10"
rs485_de = "PA12"
irq = true
irq_priority = 5

[peripherals.uart.USART1.dma.rx]
mode = "circular"
irq_priority = 5

[peripherals.spi.SPI2]
mode = "master"
sck = "PB13"
miso = "PB14"
mosi = "PB15"
prescaler = 8
irq = true
irq_priority = 4

[peripherals.i2c.I2C1]
scl = "PB6"
sda = "PB7"
speed_hz = 400000
irq = true
irq_priority = 6

[peripherals.tim.TIM2]
prescaler = 239
period = 999
irq = true
irq_priority = 7

[peripherals.tim.TIM3]
prescaler = 239
period = 999
channels = { 1 = "PB4" }
irq = true
irq_priority = 8

[peripherals.can.FDCAN1]
tx = "PD1"
rx = "PD0"
baud = 1000000
irq = true
irq_priority = 2

[peripherals.adc.ADC1]
resolution = 12
channels = { 4 = "PC4", 15 = "PA3" }

[peripherals.adc.ADC1.dma]
mode = "circular"
irq_priority = 9

[build]
preset = "Debug"
""",
        encoding="utf-8",
    )

    # Override weak handlers with strong definitions in user code
    (proj / "src" / "main.c").write_text(
        """
#include "board_config.h"

__attribute__((section(".dma_buffer"))) static uint8_t g_dma_buf[64];
__attribute__((section(".param_store"))) const uint32_t g_param_slot;

volatile uint32_t g_fault_hit = 0;

void HardFault_Handler(void)
{
    g_fault_hit = 1;
    while (1) {}
}

void Error_Handler(void)
{
    g_fault_hit = 2;
    __disable_irq();
    while (1) {}
}

int main(void)
{
    board_init();
    (void)g_dma_buf;
    (void)g_param_slot;
    while (1) {}
}
""",
        encoding="utf-8",
    )

    chk = check_project(proj)
    assert chk.warnings == []
    assert any(inst == "FDCAN1" for inst, _, _ in chk.periph_summary)
    assert any(inst == "ADC1" and "2ch" in detail for inst, _, detail in chk.periph_summary)

    res1 = generate_project(proj)
    assert len(res1.files_written) == 9
    assert res1.warnings == []

    res2 = generate_project(proj)
    assert res2.files_written == []
    assert len(res2.files_unchanged) == 9

    build = run_build(proj, preset="Debug")
    assert build.elf_path.is_file()
    assert build.bin_path is not None and build.bin_path.is_file()

    report = analyze_elf_size(proj, build.elf_path, top_n=5)
    reg_names = [r.name for r in report.regions]
    assert "FLASH" in reg_names

    nm_out = subprocess.run(
        ["arm-none-eabi-nm", str(build.elf_path)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert " T Error_Handler\n" in nm_out
    assert " T HardFault_Handler\n" in nm_out
