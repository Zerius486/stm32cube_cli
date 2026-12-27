"""End-to-end arm-none-eabi-gcc cross-compilation test for generated STM32H7 firmware."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from stm32cube_cli.boards import get_board_preset
from stm32cube_cli.builder import run_build
from stm32cube_cli.generator import check_project, generate_project, init_project
from stm32cube_cli.paths import get_chips_cache_dir, get_packs_cache_dir
from stm32cube_cli.size_analyzer import analyze_elf_size


def _series_e2e_ready(chip_id: str, series: str, require_gxx: bool = False) -> bool:
    tools = ["arm-none-eabi-gcc", "cmake", "ninja", "arm-none-eabi-nm", "arm-none-eabi-size"]
    if require_gxx:
        tools.append("arm-none-eabi-g++")
    for tool in tools:
        if not shutil.which(tool):
            return False
    if not (get_chips_cache_dir() / f"{chip_id}.json").is_file():
        return False
    packs_root = get_packs_cache_dir()
    for repo in ("cmsis-core", f"cmsis-device-{series}", f"stm32{series}xx-hal-driver"):
        repo_dir = packs_root / repo
        if not repo_dir.is_dir() or not any(d.is_dir() and any(d.iterdir()) for d in repo_dir.iterdir()):
            return False
    return True


def _h7_e2e_ready() -> bool:
    return _series_e2e_ready("STM32H723VG", "h7")


def _h7_cpp_e2e_ready() -> bool:
    return _series_e2e_ready("STM32H723VG", "h7", require_gxx=True)


def _all_series_e2e_ready() -> bool:
    return (
        _series_e2e_ready("STM32H723VG", "h7", require_gxx=True)
        and _series_e2e_ready("STM32F407VG", "f4")
        and _series_e2e_ready("STM32G431CB", "g4")
        and _series_e2e_ready("STM32F103C8", "f1")
    )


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

[console]
target = "USART1"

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
cacheable = false

[linker.sections.param_store]
region = "FLASH_PARAM"
align = 4
noload = true

[linker.sections.dma_buffer]
region = "RAM_D2"
align = 32
noload = true
zero_init = true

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
max_freq_hz = 10000000
irq = true
irq_priority = 4

[peripherals.i2c.I2C1]
scl = "PB6"
sda = "PB7"
speed_hz = 400000
irq = true
irq_priority = 6

[peripherals.tim.TIM2]
freq_hz = 1000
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
#include <stdio.h>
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
    printf("boot %lu\\n", (unsigned long)HAL_GetTick());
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
    assert len(res1.files_written) == 10
    assert res1.warnings == []
    assert (proj / "stm32.lock").is_file()
    assert (proj / "generated" / ".stm32_stamp").is_file()
    assert (proj / "generated" / "stm32.schema.json").is_file()
    gen_cmake = (proj / "generated" / "stm32_generated.cmake").read_text(encoding="utf-8")
    assert "${STM32CUBE_CLI_PACKS_DIR}" in gen_cmake
    assert str(Path.home()) not in gen_cmake

    res2 = generate_project(proj)
    assert res2.files_written == []
    assert len(res2.files_unchanged) == 10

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
    assert " W _write\n" in nm_out
    assert " W board_mpu_init\n" in nm_out
    assert " W board_zero_noload_sections\n" in nm_out
    assert " T board_core_init\n" in nm_out
    assert " T board_init_usart1\n" in nm_out
    assert " T board_init_fdcan1\n" in nm_out
    assert (proj / "compile_commands.json").exists()

    # Editing stm32.toml triggers automatic regeneration during run_build without manual gen
    toml_path = proj / "stm32.toml"
    old_stamp = (proj / "generated" / ".stm32_stamp").read_text(encoding="utf-8")
    toml_path.write_text(
        toml_path.read_text(encoding="utf-8").replace('name = "h7_e2e"', 'name = "h7_e2e_v2"'),
        encoding="utf-8",
    )
    build2 = run_build(proj, preset="Debug")
    assert (proj / "generated" / ".stm32_stamp").read_text(encoding="utf-8") != old_stamp
    assert build2.elf_path.name == "h7_e2e_v2.elf"


@pytest.mark.skipif(not _h7_cpp_e2e_ready(), reason="arm-none-eabi-g++/cmake/ninja or cached H7 pack not available")
def test_h723_cpp_e2e_no_unwind_and_output_name(tmp_path: Path) -> None:
    proj = tmp_path / "h7_cpp"
    init_project(proj, name="cpp_init", mcu="STM32H723VG", clock_source="hsi", cpp=True)

    # Rename project.name in stm32.toml and verify run_build auto-generates & outputs renamed artifacts
    toml_path = proj / "stm32.toml"
    toml_path.write_text(
        toml_path.read_text(encoding="utf-8").replace('name = "cpp_init"', 'name = "cpp_renamed"'),
        encoding="utf-8",
    )
    (proj / "src" / "main.cpp").write_text(
        """
extern "C" {
#include "board_config.h"
}

namespace demo {
struct Motor {
    volatile int32_t pos = 0;
    __attribute__((noinline)) void step(int32_t delta) { pos += delta; }
};
static Motor g_motor;
}

int main(void)
{
    board_init();
    while (1) {
        demo::g_motor.step(1);
    }
}
""",
        encoding="utf-8",
    )

    build = run_build(proj, preset="Debug")
    assert build.elf_path.name == "cpp_renamed.elf"
    assert build.bin_path is not None and build.bin_path.name == "cpp_renamed.bin"
    assert build.map_path is not None and build.map_path.name == "cpp_renamed.map"
    assert (proj / "stm32.lock").is_file()

    nm_out = subprocess.run(
        ["arm-none-eabi-nm", "-C", str(build.elf_path)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "demo::Motor::step(" in nm_out
    assert "__gnu_unwind_execute" not in nm_out

    report = analyze_elf_size(proj, build.elf_path, top_n=20)
    assert "FLASH" in [r.name for r in report.regions]


@pytest.mark.skipif(not _h7_e2e_ready(), reason="H7 toolchain or cache not available")
def test_weact_h723vg_board_preset_e2e(tmp_path: Path) -> None:
    b = get_board_preset("weact-h723vg")
    proj = tmp_path / "weact_h723"
    init_project(
        proj,
        name="weact_h723",
        mcu=b.mcu,
        clock_source=b.clock_source,
        hse_hz=b.hse_hz,
        sysclk_hz=b.sysclk_hz,
        board=b,
        offline=True,
    )
    (proj / "src" / "main.c").write_text(
        '#include <stdio.h>\n#include "board_config.h"\nint main(void) { board_init(); printf("ok\\n"); while (1) {} }\n',
        encoding="utf-8",
    )
    build = run_build(proj, preset="Debug", offline=True)
    assert build.elf_path.name == "weact_h723.elf"
    assert build.bin_path is not None and build.bin_path.is_file()


@pytest.mark.skipif(not _series_e2e_ready("STM32F407VG", "f4"), reason="F4 pack/chip metadata not cached")
def test_f407_e2e_console_and_physical_timing(tmp_path: Path) -> None:
    proj = tmp_path / "f407_e2e"
    init_project(proj, name="f407_e2e", mcu="STM32F407VG", clock_source="hse", hse_hz=8_000_000, offline=True)
    (proj / "stm32.toml").write_text(
        """
[project]
name = "f407_e2e"
mcu = "STM32F407VG"

[clock]
source = "hse"
hse_hz = 8000000

[console]
target = "USART1"

[peripherals.uart.USART1]
baud = 115200
tx = "PA9"
rx = "PA10"

[peripherals.spi.SPI1]
mode = "master"
sck = "PA5"
miso = "PA6"
mosi = "PA7"
max_freq_hz = 12000000

[peripherals.tim.TIM2]
freq_hz = 1000
""",
        encoding="utf-8",
    )
    (proj / "src" / "main.c").write_text(
        '#include <stdio.h>\n#include "board_config.h"\nint main(void) { board_init(); printf("f4\\n"); while (1) {} }\n',
        encoding="utf-8",
    )
    build = run_build(proj, preset="Debug", offline=True)
    assert build.elf_path.is_file()


@pytest.mark.skipif(not _series_e2e_ready("STM32G431CB", "g4"), reason="G4 pack/chip metadata not cached")
def test_g431_e2e_fdcan_and_console(tmp_path: Path) -> None:
    proj = tmp_path / "g431_e2e"
    init_project(proj, name="g431_e2e", mcu="STM32G431CB", clock_source="hse", hse_hz=24_000_000, offline=True)
    (proj / "stm32.toml").write_text(
        """
[project]
name = "g431_e2e"
mcu = "STM32G431CB"

[clock]
source = "hse"
hse_hz = 24000000

[console]
target = "USART1"

[peripherals.uart.USART1]
baud = 115200
tx = "PA9"
rx = "PA10"

[peripherals.can.FDCAN1]
tx = "PA12"
rx = "PA11"
baud = 1000000

[peripherals.tim.TIM2]
freq_hz = 500
""",
        encoding="utf-8",
    )
    (proj / "src" / "main.c").write_text(
        '#include <stdio.h>\n#include "board_config.h"\nint main(void) { board_init(); printf("g4\\n"); while (1) {} }\n',
        encoding="utf-8",
    )
    build = run_build(proj, preset="Debug", offline=True)
    assert build.elf_path.is_file()


@pytest.mark.skipif(not _series_e2e_ready("STM32F103C8", "f1"), reason="F1 pack/chip metadata not cached")
def test_f103_e2e_bluepill_preset(tmp_path: Path) -> None:
    b = get_board_preset("bluepill-f103c8")
    proj = tmp_path / "f103_e2e"
    init_project(
        proj,
        name="f103_e2e",
        mcu=b.mcu,
        clock_source=b.clock_source,
        hse_hz=b.hse_hz,
        sysclk_hz=b.sysclk_hz,
        board=b,
        offline=True,
    )
    (proj / "src" / "main.c").write_text(
        '#include <stdio.h>\n#include "board_config.h"\nint main(void) { board_init(); printf("f1\\n"); while (1) {} }\n',
        encoding="utf-8",
    )
    build = run_build(proj, preset="Debug", offline=True)
    assert build.elf_path.is_file()


@pytest.mark.skipif(not _h7_e2e_ready(), reason="arm-none-eabi-gcc/cmake/ninja or cached H7 pack not available")
def test_h723_e2e_minimal_bringup_and_multitarget_output_name(tmp_path: Path) -> None:
    proj = tmp_path / "h7_multi"
    init_project(proj, name="h7_multi", mcu="STM32H723VG", clock_source="hse", hse_hz=25_000_000, sysclk_hz=480_000_000)

    (proj / "stm32.toml").write_text(
        """
[project]
name = "h7_multi"
mcu = "STM32H723VG"

[clock]
source = "hse"
hse_hz = 25000000
sysclk_hz = 480000000

[linker]
primary_ram = "AXISRAM"

[linker.regions.RAM_D2]
origin = 0x30000000
size = 32768
kind = "ram"
cacheable = false

[linker.sections.dma_buffer]
region = "RAM_D2"
align = 32
noload = true
zero_init = true

[peripherals.uart.USART1]
baud = 921600
tx = "PA9"
rx = "PA10"
irq = true

[peripherals.uart.USART1.dma.rx]
mode = "circular"

[peripherals.can.FDCAN1]
tx = "PD1"
rx = "PD0"
baud = 1000000
irq = true
""",
        encoding="utf-8",
    )

    demos_dir = proj / "demos"
    demos_dir.mkdir()
    (demos_dir / "demo_uart1.c").write_text(
        """
#include "board_config.h"

__attribute__((section(".dma_buffer"))) static uint8_t g_rx_buf[32];

int main(void)
{
    board_core_init();
    board_init_usart1();
    (void)g_rx_buf;
    while (1) {}
}
""",
        encoding="utf-8",
    )

    cmake_path = proj / "CMakeLists.txt"
    cmake_path.write_text(
        cmake_path.read_text(encoding="utf-8")
        + "\nadd_executable(demo_uart1 demos/demo_uart1.c)\n"
        + "stm32_configure_target(demo_uart1)\n",
        encoding="utf-8",
    )

    chk = check_project(proj, offline=True)
    assert chk.warnings == []

    build = run_build(proj, preset="Debug", offline=True)
    assert build.elf_path.name == "h7_multi.elf"
    build_dir = build.elf_path.parent
    for ext in ("elf", "bin", "hex", "map"):
        assert (build_dir / f"demo_uart1.{ext}").is_file()

    demo_nm = subprocess.run(
        ["arm-none-eabi-nm", str(build_dir / "demo_uart1.elf")],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert " T board_core_init\n" in demo_nm
    assert " T board_init_usart1\n" in demo_nm
    assert " W board_mpu_init\n" in demo_nm
    assert " W board_zero_noload_sections\n" in demo_nm
    assert "board_init_fdcan1" not in demo_nm
