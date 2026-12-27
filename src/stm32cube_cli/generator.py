"""Code, linker script, HAL config, and CMake generator for stm32cube_cli."""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from jinja2 import Environment, PackageLoader

from stm32cube_cli import __version__

from stm32cube_cli.chip_db import (
    ChipInfo,
    MemoryRegion,
    PeripheralInfo,
    ResolvedDma,
    resolve_dma_assignments,
    validate_pins,
)
from stm32cube_cli.clock_solver import ClockSolution, _default_target_sysclk, solve_clock
from stm32cube_cli.config import CanConfig, Stm32Config, export_json_schema, load_config
from stm32cube_cli.packs import (
    SeriesPacks,
    ensure_series_packs,
    load_pack_lock,
    parse_startup_irq_handlers,
    resolve_device_files,
    resolve_irq_base,
    write_pack_lock,
)
from stm32cube_cli.paths import get_packs_cache_dir

_HAL_MODULE_DEFINE_RE = re.compile(
    r"^(\s*)(?:/\*\s*)?#define\s+(HAL_[A-Z0-9_]+_MODULE_ENABLED)\b.*$"
)
CAN_BAUD_TOLERANCE = 0.01
STAMP_FILENAME = ".stm32_stamp"


def compute_config_stamp(project_root: Path) -> str:
    """Compute a deterministic hash of stm32.toml, optional stm32.lock, and CLI version."""
    hasher = hashlib.sha256()
    toml_path = project_root / "stm32.toml"
    lock_path = project_root / "stm32.lock"
    if toml_path.is_file():
        hasher.update(toml_path.read_bytes())
    hasher.update(b"\0")
    if lock_path.is_file():
        hasher.update(lock_path.read_bytes())
    hasher.update(b"\0")
    hasher.update(__version__.encode("utf-8"))
    return hasher.hexdigest()


def needs_regeneration(project_root: Path) -> bool:
    """Return True if generated/ is missing or stm32.toml / stm32.lock / CLI version changed."""
    gen_dir = project_root / "generated"
    if not (gen_dir / "stm32_generated.cmake").is_file():
        return True
    stamp_path = gen_dir / STAMP_FILENAME
    if not stamp_path.is_file():
        return True
    return stamp_path.read_text(encoding="utf-8").strip() != compute_config_stamp(project_root)


@dataclass(frozen=True)
class GenerateResult:
    output_dir: Path
    files_written: list[Path]
    chip: ChipInfo
    clock: ClockSolution
    cmsis_device_macro: str
    packs: SeriesPacks
    warnings: list[str] = field(default_factory=list)
    files_unchanged: list[Path] = field(default_factory=list)
    files_removed: list[Path] = field(default_factory=list)


@dataclass(frozen=True)
class CheckResult:
    chip: ChipInfo
    clock: ClockSolution
    periph_summary: list[tuple[str, str, str]]
    nvic_summary: list[tuple[int, str, str]]
    dma_summary: list[tuple[str, str, str, str, int]]
    warnings: list[str] = field(default_factory=list)


def _format_pack_path(path: Path, packs_root: Path) -> str:
    """Relativize paths under packs_root to ${STM32CUBE_CLI_PACKS_DIR}/<rel>."""
    resolved = path.resolve()
    root = packs_root.resolve()
    try:
        rel = resolved.relative_to(root)
    except ValueError:
        return path.as_posix()
    return f"${{STM32CUBE_CLI_PACKS_DIR}}/{rel.as_posix()}"


def _jinja_env() -> Environment:
    return Environment(
        loader=PackageLoader("stm32cube_cli", "templates"),
        trim_blocks=True,
        lstrip_blocks=True,
        keep_trailing_newline=True,
    )


def _split_pin(pin: str) -> tuple[str, int, str, str]:
    """Return (port_name, pin_num, port_macro, pin_macro), e.g. ('GPIOA', 5, 'GPIOA', 'GPIO_PIN_5')."""
    up = pin.strip().upper()
    port_letter = up[1]
    pin_num = int(up[2:])
    return f"GPIO{port_letter}", pin_num, f"GPIO{port_letter}", f"GPIO_PIN_{pin_num}"


def _rcc_enable_macro(periph: PeripheralInfo, series: str) -> str:
    """Derive __HAL_RCC_<UNIT>_CLK_ENABLE() from chip_db rcc metadata or sensible defaults."""
    enable = periph.rcc.get("enable") or {}
    field = str(enable.get("field", "")).upper()
    if field.endswith("EN") and len(field) > 2:
        unit = field[:-2]
        # ST HAL uses ADC12 / ADC3 on H7 and ADC12 / ADC345 on G4
        if series == "h7" and unit == "ADC12":
            return "__HAL_RCC_ADC12_CLK_ENABLE()"
        if series == "g4" and unit in ("ADC12", "ADC345"):
            return f"__HAL_RCC_{unit}_CLK_ENABLE()"
        return f"__HAL_RCC_{unit}_CLK_ENABLE()"

    name = periph.name.upper()
    if name.startswith("FDCAN"):
        return "__HAL_RCC_FDCAN_CLK_ENABLE()"
    if series == "h7" and name in ("ADC1", "ADC2"):
        return "__HAL_RCC_ADC12_CLK_ENABLE()"
    if series == "g4" and name in ("ADC1", "ADC2"):
        return "__HAL_RCC_ADC12_CLK_ENABLE()"
    if series == "g4" and name in ("ADC3", "ADC4", "ADC5"):
        return "__HAL_RCC_ADC345_CLK_ENABLE()"
    return f"__HAL_RCC_{name}_CLK_ENABLE()"


def _find_exti_irq(chip: ChipInfo, pin_num: int) -> str | None:
    """Resolve the EXTI IRQ enum prefix (without _IRQn) for pin_num from chip interrupts."""
    irqs = list(chip.interrupts.keys())
    exact = f"EXTI{pin_num}"
    if exact in irqs:
        return f"{exact}_IRQn"
    if 5 <= pin_num <= 9 and "EXTI9_5" in irqs:
        return "EXTI9_5_IRQn"
    if 10 <= pin_num <= 15 and "EXTI15_10" in irqs:
        return "EXTI15_10_IRQn"
    for name in irqs:
        if not name.startswith("EXTI"):
            continue
        nums = [int(n) for n in re.findall(r"\d+", name)]
        if len(nums) == 2 and nums[1] <= pin_num <= nums[0]:
            return f"{name}_IRQn"
        if len(nums) == 2 and nums[0] <= pin_num <= nums[1]:
            return f"{name}_IRQn"
    return None


def _can_clock_hz(clock: ClockSolution, is_fdcan: bool, series: str) -> tuple[float, str]:
    """Return (kernel_clock_hz, source_label) for a CAN/FDCAN peripheral."""
    if is_fdcan and series == "h7":
        return (clock.input_hz * clock.plln) / (clock.pllm * clock.pllq), "PLL1Q"
    return float(clock.pclk1_hz), "PCLK1"


def _compute_can_timing(clock_hz: float, baud: int, is_fdcan: bool) -> tuple[int, int, int, int]:
    """Compute a valid (prescaler, seg1, seg2, sjw) tuple for target CAN baud rate."""
    max_presc = 512 if is_fdcan else 1024
    max_seg1 = 256 if is_fdcan else 16
    max_seg2 = 128 if is_fdcan else 8

    for tq_total in (20, 16, 10, 8):
        ideal_p = clock_hz / (baud * tq_total)
        rounded_p = round(ideal_p)
        if 1 <= rounded_p <= max_presc and abs(ideal_p - rounded_p) < 1e-9:
            seg1 = int(round((tq_total - 1) * 0.75))
            seg2 = (tq_total - 1) - seg1
            if 2 <= seg1 <= max_seg1 and 1 <= seg2 <= max_seg2:
                return int(rounded_p), seg1, seg2, 1

    # Nearest integer approximation across legal TQ range
    tq_range = range(8, 41) if is_fdcan else range(8, 26)
    preferred_tq = 16 if is_fdcan else 10
    best: tuple[float, int, int, int, int] | None = None
    for tq_total in tq_range:
        seg1 = int(round((tq_total - 1) * 0.75))
        seg2 = (tq_total - 1) - seg1
        if not (2 <= seg1 <= max_seg1 and 1 <= seg2 <= max_seg2):
            continue
        ideal_p = clock_hz / (baud * tq_total)
        cand_prescs = {
            max(1, min(max_presc, math.floor(ideal_p))),
            max(1, min(max_presc, math.ceil(ideal_p))),
        }
        for presc in cand_prescs:
            actual_baud = clock_hz / (presc * tq_total)
            rel_err = abs(actual_baud - baud) / baud
            score = (rel_err, abs(tq_total - preferred_tq), presc)
            if best is None or score < best[:3]:
                best = (*score, seg1, seg2)

    if best is not None:
        _, _, presc, seg1, seg2 = best
        return presc, seg1, seg2, 1

    tq_total = preferred_tq
    prescaler = max(1, min(max_presc, round(clock_hz / (baud * tq_total))))
    seg1 = min(max_seg1, int(round((tq_total - 1) * 0.75)))
    seg2 = max(1, min(max_seg2, (tq_total - 1) - seg1))
    return prescaler, seg1, seg2, 1


def resolve_can_timing(
    instance: str,
    can_cfg: CanConfig,
    can_clk_hz: float,
    clk_source: str,
    is_fdcan: bool,
) -> tuple[int, int, int, int, float, str | None]:
    """Resolve and validate CAN/FDCAN bit timing against hardware limits and declared baud rate."""
    auto_presc, auto_seg1, auto_seg2, _ = _compute_can_timing(can_clk_hz, can_cfg.baud, is_fdcan)
    has_manual = any(v is not None for v in (can_cfg.prescaler, can_cfg.seg1, can_cfg.seg2))

    presc = can_cfg.prescaler if can_cfg.prescaler is not None else auto_presc
    seg1 = can_cfg.seg1 if can_cfg.seg1 is not None else auto_seg1
    seg2 = can_cfg.seg2 if can_cfg.seg2 is not None else auto_seg2
    sjw = can_cfg.sjw

    if is_fdcan:
        kind = "FDCAN"
        max_presc, max_seg1, max_seg2, max_sjw = 512, 256, 128, 128
    else:
        kind = "bxCAN"
        max_presc, max_seg1, max_seg2, max_sjw = 1024, 16, 8, 4

    if not (1 <= presc <= max_presc):
        raise ValueError(f"{instance} ({kind}) prescaler={presc} is out of hardware range 1..{max_presc}")
    if not (1 <= seg1 <= max_seg1):
        raise ValueError(f"{instance} ({kind}) seg1={seg1} is out of hardware range 1..{max_seg1}")
    if not (1 <= seg2 <= max_seg2):
        raise ValueError(f"{instance} ({kind}) seg2={seg2} is out of hardware range 1..{max_seg2}")
    if not (1 <= sjw <= max_sjw):
        raise ValueError(f"{instance} ({kind}) sjw={sjw} is out of hardware range 1..{max_sjw}")
    if sjw > seg2:
        raise ValueError(f"{instance} ({kind}) sjw={sjw} exceeds seg2={seg2} (must satisfy sjw <= seg2)")
    if sjw > seg1:
        raise ValueError(f"{instance} ({kind}) sjw={sjw} exceeds seg1={seg1} (must satisfy sjw <= seg1)")

    tq_total = 1 + seg1 + seg2
    actual_baud = can_clk_hz / (presc * tq_total)
    rel_err = abs(actual_baud - can_cfg.baud) / can_cfg.baud
    err_pct = (actual_baud - can_cfg.baud) / can_cfg.baud * 100.0

    warning: str | None = None
    if has_manual and rel_err > CAN_BAUD_TOLERANCE:
        raise ValueError(
            f"{instance} manual bit timing mismatch: prescaler={presc}, seg1={seg1}, seg2={seg2} "
            f"({tq_total} TQ) on {clk_source}={can_clk_hz / 1e6:.3f} MHz produces "
            f"{actual_baud:.2f} bps ({err_pct:+.2f}% vs declared baud={can_cfg.baud}, limit ±{CAN_BAUD_TOLERANCE * 100:.1f}%). "
            f"Fix by removing manual prescaler/seg1/seg2 to auto-solve, adjusting [clock] / pllq or timing values, "
            f"or updating baud to match."
        )
    if not has_manual and rel_err > CAN_BAUD_TOLERANCE:
        warning = (
            f"{instance} auto-computed bit timing (prescaler={presc}, seg1={seg1}, seg2={seg2}, "
            f"{tq_total} TQ) on {clk_source}={can_clk_hz / 1e6:.3f} MHz produces "
            f"{actual_baud:.2f} bps ({err_pct:+.2f}% vs target baud={can_cfg.baud})."
        )

    return presc, seg1, seg2, sjw, actual_baud, warning


def decode_i2c_v2_speed_hz(i2c_clk_hz: int, timing: int) -> float:
    """Estimate actual I2C v2 SCL frequency (Hz) from a TIMINGR register value."""
    presc = (timing >> 28) & 0xF
    sclh = (timing >> 8) & 0xFF
    scll = timing & 0xFF
    cycles = (presc + 1) * (sclh + scll + 2) + 4
    return i2c_clk_hz / cycles


def compute_i2c_v2_timing(i2c_clk_hz: int, speed_hz: int) -> tuple[int, float]:
    """Compute a valid STM32 I2C v2 TIMINGR register value and estimated SCL frequency."""
    if speed_hz <= 100_000:
        t_low_min, t_high_min, t_scldel_min, t_sdadel_min, low_ratio = (
            4.7e-6,
            4.0e-6,
            1.25e-6,
            0.5e-6,
            0.55,
        )
    elif speed_hz <= 400_000:
        t_low_min, t_high_min, t_scldel_min, t_sdadel_min, low_ratio = (
            1.3e-6,
            0.6e-6,
            0.5e-6,
            0.1e-6,
            0.64,
        )
    else:
        t_low_min, t_high_min, t_scldel_min, t_sdadel_min, low_ratio = (
            0.5e-6,
            0.26e-6,
            0.25e-6,
            0.0,
            0.64,
        )

    best: tuple[float, int, int, float] | None = None
    for presc in range(16):
        t_presc = (presc + 1) / i2c_clk_hz
        scldel = max(0, math.ceil(t_scldel_min / t_presc) - 1)
        sdadel = max(0, math.ceil(t_sdadel_min / t_presc))
        if scldel > 15 or sdadel > 15:
            continue
        total_ticks = round((1.0 / speed_hz - 4.0 / i2c_clk_hz) / t_presc)
        if not (2 <= total_ticks <= 512):
            continue
        scll_p1 = max(math.ceil(t_low_min / t_presc), round(total_ticks * low_ratio))
        sclh_p1 = max(math.ceil(t_high_min / t_presc), total_ticks - scll_p1)
        if scll_p1 < 1 or sclh_p1 < 1 or scll_p1 > 256 or sclh_p1 > 256:
            continue
        timing = (presc << 28) | (scldel << 20) | (sdadel << 16) | ((sclh_p1 - 1) << 8) | (scll_p1 - 1)
        actual_hz = decode_i2c_v2_speed_hz(i2c_clk_hz, timing)
        rel_err = abs(actual_hz - speed_hz) / speed_hz
        score = (rel_err, presc)
        if best is None or score < best[:2]:
            best = (*score, timing, actual_hz)

    if best is not None:
        return best[2], best[3]

    legacy = 0x00B03FDB if speed_hz >= 400_000 else 0x10909CEC
    return legacy, decode_i2c_v2_speed_hz(i2c_clk_hz, legacy)


def solve_spi_prescaler(spi_clk_hz: float, max_freq_hz: int) -> tuple[int, float]:
    """Choose the smallest power-of-2 SPI prescaler (2..256) such that SCK <= max_freq_hz."""
    for div in (2, 4, 8, 16, 32, 64, 128, 256):
        actual = spi_clk_hz / div
        if actual <= max_freq_hz:
            return div, actual
    raise ValueError(
        f"Cannot meet SPI max_freq_hz={max_freq_hz} Hz on clock {spi_clk_hz / 1e6:.3f} MHz "
        f"(minimum with /256 is {spi_clk_hz / 256:.1f} Hz)"
    )


def solve_tim_freq(tim_clk_hz: float, freq_hz: float, is_32bit: bool = False) -> tuple[int, int, float]:
    """Compute optimal (prescaler, period, actual_freq_hz) for a target timer update frequency."""
    max_arr = 0xFFFFFFFF if is_32bit else 0xFFFF
    total_ticks = tim_clk_hz / freq_hz
    if total_ticks < 2:
        raise ValueError(
            f"Target TIM freq_hz={freq_hz} is too high for timer clock {tim_clk_hz / 1e6:.3f} MHz"
        )
    min_psc = max(0, math.ceil(total_ticks / (max_arr + 1)) - 1)
    if min_psc > 65535:
        raise ValueError(
            f"Target TIM freq_hz={freq_hz} is too low for timer clock {tim_clk_hz / 1e6:.3f} MHz"
        )
    best: tuple[float, int, int, float] | None = None
    for psc in range(min_psc, min(65535, min_psc + 64) + 1):
        arr = max(1, min(max_arr, round(total_ticks / (psc + 1)) - 1))
        actual = tim_clk_hz / ((psc + 1) * (arr + 1))
        rel_err = abs(actual - freq_hz) / freq_hz
        score = (rel_err, psc)
        if best is None or score < best[:2]:
            best = (*score, arr, actual)
        if rel_err == 0.0:
            break
    assert best is not None
    return best[1], best[2], best[3]


def determine_enabled_hal_modules(config: Stm32Config, chip: ChipInfo) -> set[str]:
    """Return the set of HAL module identifiers (e.g. 'GPIO', 'UART', 'FDCAN') to enable."""
    modules = {"MODULE", "CORTEX", "DMA", "EXTI", "FLASH", "GPIO", "PWR", "RCC"}

    if config.peripherals.uart:
        modules.add("UART")
        modules.add("USART")
    if config.peripherals.spi:
        modules.add("SPI")
    if config.peripherals.i2c:
        modules.add("I2C")
    if config.peripherals.tim or config.hal.timebase.strip().upper() != "SYSTICK":
        modules.add("TIM")
    if config.peripherals.adc:
        modules.add("ADC")
    for inst in config.peripherals.can:
        periph = chip.get_peripheral(inst)
        if periph.version == "fdcan_v1" or periph.name.startswith("FDCAN"):
            modules.add("FDCAN")
        else:
            modules.add("CAN")

    for mod in config.project.extra_hal_modules:
        clean = mod.strip().upper().removeprefix("HAL_").removesuffix("_MODULE_ENABLED")
        if clean:
            modules.add(clean)

    return modules


def patch_hal_conf(
    template_path: Path,
    enabled_modules: set[str],
    hse_hz: int | None,
    tick_int_priority: int = 15,
) -> str:
    """Transform ST's hal_conf_template.h into a trimmed stm32<series>xx_hal_conf.h."""
    lines = template_path.read_text(encoding="utf-8", errors="ignore").splitlines(keepends=True)
    out: list[str] = []

    for line in lines:
        m_mod = _HAL_MODULE_DEFINE_RE.match(line.rstrip("\r\n"))
        if m_mod:
            indent, macro = m_mod.group(1), m_mod.group(2)
            mod_name = macro.removeprefix("HAL_").removesuffix("_MODULE_ENABLED")
            newline = "\n" if line.endswith("\n") else ""
            if mod_name in enabled_modules or macro == "HAL_MODULE_ENABLED":
                out.append(f"{indent}#define {macro}{newline}")
            else:
                out.append(f"{indent}/* #define {macro} */{newline}")
            continue

        if hse_hz is not None and re.match(r"^\s*#define\s+HSE_VALUE\b", line):
            out.append(f"#define HSE_VALUE    ((uint32_t){hse_hz}U)\n")
            continue

        if re.match(r"^\s*#define\s+TICK_INT_PRIORITY\b", line):
            out.append(f"#define TICK_INT_PRIORITY    ((uint32_t){tick_int_priority}U)\n")
            continue

        out.append(line)

    return "".join(out)


def resolve_hal_sources(hal_src_dir: Path, series: str, enabled_modules: set[str]) -> list[Path]:
    """Return sorted list of HAL .c driver files needed for enabled_modules."""
    s = series.lower()
    core_file = hal_src_dir / f"stm32{s}xx_hal.c"
    selected: list[Path] = []
    if core_file.is_file():
        selected.append(core_file)

    # Map enabled module tokens to HAL filename stems
    stem_tokens: set[str] = set()
    for mod in enabled_modules:
        if mod == "MODULE":
            continue
        low = mod.lower()
        stem_tokens.add(low)
        if low == "uart":
            stem_tokens.add("uart")
        if low == "usart":
            stem_tokens.add("usart")

    for src in sorted(hal_src_dir.glob(f"stm32{s}xx_hal_*.c")):
        name = src.name
        if "_template.c" in name or "_ll_" in name:
            continue
        suffix = name.removeprefix(f"stm32{s}xx_hal_").removesuffix(".c")
        base = suffix[:-3] if suffix.endswith("_ex") else suffix
        if base in stem_tokens:
            selected.append(src)

    return selected


def init_project(
    target_dir: Path,
    name: str,
    mcu: str,
    clock_source: str,
    hse_hz: int | None = None,
    sysclk_hz: int | None = None,
    cpp: bool = False,
    force: bool = False,
    offline: bool = False,
    board: Any = None,
) -> list[Path]:
    """Scaffold a new STM32 project directory with stm32.toml, CMake, clangd, and src/main.c."""
    src = clock_source.strip().lower()
    if src not in ("hse", "hsi"):
        raise ValueError(f"Invalid clock source '{clock_source}'; expected 'hse' or 'hsi'")
    if src == "hse" and (hse_hz is None or hse_hz <= 0):
        raise ValueError("clock_source='hse' requires a positive hse_hz (e.g. --hse 25000000)")
    if src == "hsi" and hse_hz is not None:
        raise ValueError("hse_hz cannot be specified when clock_source='hsi'")

    env = _jinja_env()
    target_dir = target_dir.resolve()
    target_dir.mkdir(parents=True, exist_ok=True)

    # Verify MCU exists in chip_db upfront
    chip = get_chip_info_safe(mcu, offline=offline)

    ctx = {
        "name": name,
        "mcu": chip.name,
        "c_standard": "11",
        "cpp": cpp,
        "cxx_standard": "17",
        "clock_source": src,
        "hse_hz": hse_hz,
        "sysclk_hz": sysclk_hz,
        "default_sysclk_hz": _default_target_sysclk(chip),
        "board": board,
    }

    files_spec = [
        ("init_stm32.toml.j2", target_dir / "stm32.toml"),
        ("init_CMakeLists.txt.j2", target_dir / "CMakeLists.txt"),
        ("init_CMakePresets.json.j2", target_dir / "CMakePresets.json"),
        ("init_toolchain.cmake.j2", target_dir / "cmake" / "gcc-arm-none-eabi.cmake"),
        ("init_clangd.j2", target_dir / ".clangd"),
        ("init_gitignore.j2", target_dir / ".gitignore"),
        ("init_main.c.j2", target_dir / "src" / ("main.cpp" if cpp else "main.c")),
    ]

    written: list[Path] = []
    for tpl_name, dest in files_spec:
        if dest.exists() and not force:
            raise FileExistsError(f"File already exists: {dest} (use --force to overwrite)")

    for tpl_name, dest in files_spec:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(env.get_template(tpl_name).render(**ctx), encoding="utf-8")
        written.append(dest)

    return written


def get_chip_info_safe(mcu: str, offline: bool = False) -> ChipInfo:
    from stm32cube_cli.chip_db import get_chip_info

    return get_chip_info(mcu, offline=offline)


def check_project(project_root: Path, offline: bool = False) -> CheckResult:
    """Validate stm32.toml (pins, clock, CAN/I2C timing, DMA, NVIC, linker) without writing files or fetching packs."""
    toml_path = project_root / "stm32.toml"
    if not toml_path.is_file():
        raise FileNotFoundError(f"Missing stm32.toml in {project_root}")

    config = load_config(toml_path)
    chip = get_chip_info_safe(config.project.mcu, offline=offline)
    validate_pins(chip, config)
    clock = solve_clock(chip, config.clock)
    ctx = _build_template_context(config=config, chip=chip, clock=clock)
    return CheckResult(
        chip=chip,
        clock=clock,
        periph_summary=ctx["periph_summary"],
        nvic_summary=ctx["nvic_summary"],
        dma_summary=ctx["dma_summary"],
        warnings=ctx["warnings"],
    )


def generate_project(
    project_root: Path,
    refresh_packs: bool = False,
    offline: bool = False,
) -> GenerateResult:
    """Generate all BSP, HAL conf, linker script, and CMake files into generated/."""
    toml_path = project_root / "stm32.toml"
    if not toml_path.is_file():
        raise FileNotFoundError(f"Missing stm32.toml in {project_root}")

    config = load_config(toml_path)
    chip = get_chip_info_safe(config.project.mcu, offline=offline)
    validate_pins(chip, config)

    clock = solve_clock(chip, config.clock)
    lock = None if refresh_packs else load_pack_lock(project_root)
    if lock is not None and lock.series != chip.series:
        lock = None
    packs = ensure_series_packs(
        chip.series,
        hal_version=config.project.hal_version or (lock.hal_driver if lock else None),
        cmsis_version=config.project.cmsis_version or (lock.cmsis_core if lock else None),
        cmsis_device_version=config.project.cmsis_device_version or (lock.cmsis_device if lock else None),
        refresh=refresh_packs,
        offline=offline,
    )
    write_pack_lock(project_root, packs)
    cmsis_macro, startup_asm, system_c = resolve_device_files(packs, chip.name)
    enabled_modules = determine_enabled_hal_modules(config, chip)

    hal_conf_tpl = packs.hal_driver_include / f"stm32{chip.series}xx_hal_conf_template.h"
    if not hal_conf_tpl.is_file():
        raise FileNotFoundError(f"Missing HAL conf template: {hal_conf_tpl}")

    hal_conf_text = patch_hal_conf(
        hal_conf_tpl,
        enabled_modules,
        config.clock.hse_hz,
        tick_int_priority=config.hal.timebase_irq_priority,
    )
    hal_sources = resolve_hal_sources(packs.hal_driver_src, chip.series, enabled_modules)

    ctx = _build_template_context(
        config=config,
        chip=chip,
        clock=clock,
        packs=packs,
        cmsis_macro=cmsis_macro,
        startup_asm=startup_asm,
        system_c=system_c,
        hal_sources=hal_sources,
    )

    gen_dir = project_root / "generated"
    gen_dir.mkdir(parents=True, exist_ok=True)

    env = _jinja_env()
    rendered: dict[Path, str] = {
        gen_dir / f"stm32{chip.series}xx_hal_conf.h": hal_conf_text,
        gen_dir / "linker.ld": env.get_template("linker.ld.j2").render(**ctx),
        gen_dir / "board_config.h": env.get_template("board_config.h.j2").render(**ctx),
        gen_dir / "board_clock.c": env.get_template("board_clock.c.j2").render(**ctx),
        gen_dir / "board_periph.c": env.get_template("board_periph.c.j2").render(**ctx),
        gen_dir / "stm32_it.c": env.get_template("stm32_it.c.j2").render(**ctx),
        gen_dir / "syscalls.c": env.get_template("syscalls.c.j2").render(**ctx),
        gen_dir / "stm32_generated.cmake": env.get_template("stm32_generated.cmake.j2").render(**ctx),
        gen_dir / "stm32.schema.json": json.dumps(export_json_schema(), indent=2) + "\n",
    }
    if ctx["has_tim_timebase"]:
        rendered[gen_dir / "hal_timebase_tim.c"] = env.get_template("hal_timebase_tim.c.j2").render(**ctx)

    written: list[Path] = []
    unchanged: list[Path] = []
    for path, content in rendered.items():
        if path.is_file() and path.read_text(encoding="utf-8") == content:
            unchanged.append(path)
            continue
        path.write_text(content, encoding="utf-8")
        written.append(path)

    removed: list[Path] = []
    stale_tb = gen_dir / "hal_timebase_tim.c"
    if not ctx["has_tim_timebase"] and stale_tb.is_file():
        stale_tb.unlink()
        removed.append(stale_tb)
    expected_conf = f"stm32{chip.series}xx_hal_conf.h"
    for stale_conf in sorted(gen_dir.glob("stm32*xx_hal_conf.h")):
        if stale_conf.name != expected_conf:
            stale_conf.unlink()
            removed.append(stale_conf)

    (gen_dir / STAMP_FILENAME).write_text(compute_config_stamp(project_root) + "\n", encoding="utf-8")

    return GenerateResult(
        output_dir=gen_dir,
        files_written=written,
        chip=chip,
        clock=clock,
        cmsis_device_macro=cmsis_macro,
        packs=packs,
        warnings=ctx["warnings"],
        files_unchanged=unchanged,
        files_removed=removed,
    )


def _mpu_region_size_macro(size: int) -> str:
    """Convert a power-of-2 MPU region byte size (32..4GB) into ST HAL MPU_REGION_SIZE_*."""
    if size < 32 or size > (1 << 32) or (size & (size - 1)) != 0:
        raise ValueError(
            f"MPU region size {size} (0x{size:X}) must be a power of 2 between 32 B and 4 GB"
        )
    if size < 1024:
        return f"MPU_REGION_SIZE_{size}B"
    if size < 1024 * 1024:
        return f"MPU_REGION_SIZE_{size // 1024}KB"
    if size < 1024 * 1024 * 1024:
        return f"MPU_REGION_SIZE_{size // (1024 * 1024)}MB"
    return f"MPU_REGION_SIZE_{size // (1024 * 1024 * 1024)}GB"


def _resolve_mpu_regions(chip: ChipInfo, config: Stm32Config) -> list[dict[str, Any]]:
    """Merge linker.regions.*.cacheable hints with explicit mpu.regions.* declarations."""
    access_map = {
        "full": "MPU_REGION_FULL_ACCESS",
        "ro": "MPU_REGION_PRIV_RO_URO",
        "none": "MPU_REGION_NO_ACCESS",
    }
    by_range: dict[tuple[int, int], dict[str, Any]] = {}

    for reg_name, reg_cfg in config.linker.regions.items():
        if reg_cfg.cacheable is None:
            continue
        if reg_cfg.kind != "ram":
            raise ValueError(
                f"linker.regions.{reg_name}.cacheable is only supported on RAM regions (got kind='{reg_cfg.kind}')"
            )
        by_range[(reg_cfg.origin, reg_cfg.size)] = {
            "name": reg_name,
            "origin": reg_cfg.origin,
            "size": reg_cfg.size,
            "cacheable": reg_cfg.cacheable,
            "bufferable": reg_cfg.cacheable,
            "shareable": False,
            "exec": False,
            "access": "full",
        }

    for reg_name, mpu_cfg in config.mpu.regions.items():
        by_range[(mpu_cfg.origin, mpu_cfg.size)] = {
            "name": reg_name,
            "origin": mpu_cfg.origin,
            "size": mpu_cfg.size,
            "cacheable": mpu_cfg.cacheable,
            "bufferable": mpu_cfg.bufferable,
            "shareable": mpu_cfg.shareable,
            "exec": mpu_cfg.exec,
            "access": mpu_cfg.access,
        }

    if not by_range:
        return []

    core = chip.core_name.lower()
    if core in ("cm0", "cm0p"):
        raise ValueError(f"MPU configuration is not supported on {chip.name} ({chip.core_name})")

    max_regions = 16 if core == "cm7" else 8
    if len(by_range) > max_regions:
        raise ValueError(
            f"Configured {len(by_range)} MPU regions, exceeding {chip.name} ({chip.core_name}) limit of {max_regions}"
        )

    resolved: list[dict[str, Any]] = []
    for idx, entry in enumerate(by_range.values()):
        origin = int(entry["origin"])
        size = int(entry["size"])
        size_macro = _mpu_region_size_macro(size)
        if origin % size != 0:
            raise ValueError(
                f"MPU region '{entry['name']}' base 0x{origin:08X} is not aligned to its size {size} (0x{size:X})"
            )
        resolved.append(
            {
                "number": idx,
                "name": entry["name"],
                "origin": origin,
                "size": size,
                "size_macro": size_macro,
                "cacheable": bool(entry["cacheable"]),
                "bufferable": bool(entry["bufferable"]),
                "shareable": bool(entry["shareable"]),
                "exec": bool(entry["exec"]),
                "access_macro": access_map[str(entry["access"])],
            }
        )
    return resolved


def _resolve_linker_layout(
    chip: ChipInfo,
    config: Stm32Config,
) -> tuple[MemoryRegion, list[MemoryRegion], MemoryRegion, list[MemoryRegion], list[dict[str, Any]]]:
    """Resolve effective FLASH, extra FLASHs, primary RAM, extra RAMs, and custom linker sections."""
    linker = config.linker
    primary_flash = chip.primary_flash
    extra_flashes: list[MemoryRegion] = []
    default_primary = chip.primary_ram
    ram_pool: list[MemoryRegion] = [default_primary, *chip.extra_ram_regions]

    for reg_name, reg_cfg in linker.regions.items():
        clean_name = reg_name.strip().upper()
        r_start = reg_cfg.origin
        r_end = reg_cfg.origin + reg_cfg.size
        if reg_cfg.kind == "flash":
            if clean_name == "FLASH":
                primary_flash = MemoryRegion(name="FLASH", kind="flash", address=r_start, size=reg_cfg.size)
            elif clean_name == "RAM":
                raise ValueError("Flash region cannot be named 'RAM'")
            else:
                extra_flashes = [r for r in extra_flashes if r.name.upper() != clean_name]
                extra_flashes.append(MemoryRegion(name=clean_name, kind="flash", address=r_start, size=reg_cfg.size))
            continue
        # Remove regions covered by or matching the custom RAM region
        filtered: list[MemoryRegion] = []
        for existing in ram_pool:
            e_start = existing.address
            e_end = existing.address + existing.size
            if existing.name.upper() == clean_name or (e_start >= r_start and e_end <= r_end):
                continue
            filtered.append(existing)
        filtered.append(MemoryRegion(name=clean_name, kind="ram", address=r_start, size=reg_cfg.size))
        ram_pool = sorted(filtered, key=lambda r: r.address)

    extra_flashes = sorted(extra_flashes, key=lambda r: r.address)
    all_flashes = sorted([primary_flash, *extra_flashes], key=lambda r: r.address)
    for a, b in zip(all_flashes, all_flashes[1:]):
        if a.address + a.size > b.address:
            raise ValueError(
                f"Overlapping flash regions '{a.name}' (0x{a.address:08X}..0x{a.address + a.size:08X}) "
                f"and '{b.name}' (0x{b.address:08X}..0x{b.address + b.size:08X})"
            )

    if linker.primary_ram:
        target = linker.primary_ram.strip().upper()
        matched = next((r for r in ram_pool if r.name.upper() == target), None)
        if matched is None:
            avail = ", ".join(r.name for r in ram_pool)
            raise ValueError(f"Unknown linker.primary_ram '{linker.primary_ram}'. Available RAM regions: {avail}")
        primary_ram = matched
    else:
        primary_ram = next((r for r in ram_pool if r.address == default_primary.address), ram_pool[0])

    extra_rams = [r for r in ram_pool if r.name != primary_ram.name]

    region_lookup: dict[str, tuple[str, MemoryRegion]] = {
        "FLASH": ("FLASH", primary_flash),
        "RAM": ("RAM", primary_ram),
        primary_ram.name.upper(): ("RAM", primary_ram),
    }
    for f in extra_flashes:
        region_lookup[f.name.upper()] = (f.name, f)
    for r in extra_rams:
        region_lookup[r.name.upper()] = (r.name, r)

    custom_sections: list[dict[str, Any]] = []
    for sec_name, sec_cfg in linker.sections.items():
        clean_sec = sec_name.strip().lstrip(".")
        matched = region_lookup.get(sec_cfg.region.strip().upper())
        if matched is None:
            avail = ", ".join(
                sorted({"FLASH", "RAM", primary_ram.name, *(f.name for f in extra_flashes), *(r.name for r in extra_rams)})
            )
            raise ValueError(
                f"Linker section '.{clean_sec}' references unknown region '{sec_cfg.region}'. Available: {avail}"
            )
        target_reg, reg_obj = matched
        if sec_cfg.zero_init and reg_obj.kind != "ram":
            raise ValueError(
                f"Linker section '.{clean_sec}' sets zero_init=true on non-RAM region '{target_reg}'; "
                f"zero_init is only supported on RAM regions."
            )
        custom_sections.append(
            {
                "name": clean_sec,
                "sym": re.sub(r"[^A-Za-z0-9_]", "_", clean_sec),
                "region": target_reg,
                "align": sec_cfg.align,
                "noload": sec_cfg.noload,
                "zero_init": sec_cfg.zero_init,
                "region_origin": reg_obj.address,
                "region_size": reg_obj.size,
                "region_kind": reg_obj.kind,
            }
        )

    return primary_flash, extra_flashes, primary_ram, extra_rams, custom_sections


def _dma_to_ctx(d: ResolvedDma, startup_irqs: dict[str, str]) -> dict[str, Any]:
    """Convert ResolvedDma to template-ready dictionary."""
    width_p_map = {
        "byte": "DMA_PDATAALIGN_BYTE",
        "halfword": "DMA_PDATAALIGN_HALFWORD",
        "word": "DMA_PDATAALIGN_WORD",
    }
    width_m_map = {
        "byte": "DMA_MDATAALIGN_BYTE",
        "halfword": "DMA_MDATAALIGN_HALFWORD",
        "word": "DMA_MDATAALIGN_WORD",
    }
    prio_map = {
        "low": "DMA_PRIORITY_LOW",
        "medium": "DMA_PRIORITY_MEDIUM",
        "high": "DMA_PRIORITY_HIGH",
        "very_high": "DMA_PRIORITY_VERY_HIGH",
    }
    fifo_thresh_map = {
        "1quarter": "DMA_FIFO_THRESHOLD_1QUARTERFULL",
        "half": "DMA_FIFO_THRESHOLD_HALFFULL",
        "3quarters": "DMA_FIFO_THRESHOLD_3QUARTERSFULL",
        "full": "DMA_FIFO_THRESHOLD_FULL",
    }
    return {
        "owner_periph": d.owner_periph,
        "signal": d.signal,
        "direction": d.direction,
        "link_member": d.link_member,
        "handle_name": d.handle_name,
        "instance_macro": d.instance_macro,
        "controller": d.controller,
        "irq_base": resolve_irq_base(d.irq_upper, startup_irqs),
        "request_int": d.request_int,
        "is_dmamux": d.is_dmamux,
        "is_f4_stream": d.is_f4_stream,
        "direction_macro": "DMA_MEMORY_TO_PERIPH" if d.direction == "tx" else "DMA_PERIPH_TO_MEMORY",
        "periph_align_macro": width_p_map[d.config.data_width],
        "mem_align_macro": width_m_map[d.config.data_width],
        "mode_macro": "DMA_CIRCULAR" if d.config.mode == "circular" else "DMA_NORMAL",
        "priority_macro": prio_map[d.config.priority],
        "fifo": d.config.fifo,
        "fifo_threshold_macro": fifo_thresh_map[d.config.fifo_threshold],
        "irq": d.config.irq,
        "irq_priority": d.config.irq_priority,
    }


def _build_template_context(
    config: Stm32Config,
    chip: ChipInfo,
    clock: ClockSolution,
    packs: SeriesPacks | None = None,
    cmsis_macro: str = "",
    startup_asm: Path | None = None,
    system_c: Path | None = None,
    hal_sources: list[Path] | None = None,
) -> dict[str, Any]:
    series = chip.series
    startup_irqs = (
        parse_startup_irq_handlers(startup_asm)
        if startup_asm is not None and startup_asm.is_file()
        else {}
    )
    warnings: list[str] = []
    if clock.error_hz > 0:
        target_hz = config.clock.sysclk_hz or _default_target_sysclk(chip)
        warnings.append(
            f"Solved SYSCLK={clock.sysclk_hz} Hz deviates from target {target_hz} Hz "
            f"by {clock.error_hz} Hz ({clock.error_hz / target_hz * 100:.2f}%)."
        )
    periph_summary: list[tuple[str, str, str]] = []
    nvic_summary: list[tuple[int, str, str]] = []
    dma_summary: list[tuple[str, str, str, str, int]] = []
    irq_handlers: list[dict[str, Any]] = []
    irq_handlers_map: dict[str, dict[str, Any]] = {}
    nvic_priorities: dict[str, tuple[int, str]] = {}

    def _add_irq(irq_name: str, body: str) -> str:
        exact_base = resolve_irq_base(irq_name, startup_irqs)
        handler_name = f"{exact_base}_IRQHandler"
        if handler_name not in irq_handlers_map:
            entry: dict[str, Any] = {"handler_name": handler_name, "bodies": [body]}
            irq_handlers_map[handler_name] = entry
            irq_handlers.append(entry)
        elif body not in irq_handlers_map[handler_name]["bodies"]:
            irq_handlers_map[handler_name]["bodies"].append(body)
        return exact_base

    def _register_nvic_priority(irq_base: str, priority: int, owner: str) -> None:
        key = irq_base.upper()
        if key in nvic_priorities and nvic_priorities[key][0] != priority:
            prev_prio, prev_owner = nvic_priorities[key]
            raise ValueError(
                f"NVIC priority conflict on {irq_base}_IRQn: '{prev_owner}' sets irq_priority={prev_prio} "
                f"while '{owner}' sets irq_priority={priority}. Shared IRQ vectors must use the same irq_priority."
            )
        nvic_priorities[key] = (priority, owner)
        nvic_summary.append((priority, f"{irq_base}_IRQn", owner))

    # Linker regions, custom sections & MPU
    primary_flash, extra_flashes, primary_ram, extra_rams, custom_sections = _resolve_linker_layout(chip, config)
    mpu_regions = _resolve_mpu_regions(chip, config)
    zero_init_sections = [s for s in custom_sections if s["zero_init"]]
    zero_init_needs_h7_d2_clk = series == "h7" and any(
        s["region_origin"] < 0x30048000 and (s["region_origin"] + s["region_size"]) > 0x30000000
        for s in zero_init_sections
    )
    effective_heap = (
        (0 if config.hal.rtos == "freertos" else 0x400)
        if config.build.heap_size is None
        else config.build.heap_size
    )

    # HAL Timebase
    tb_upper = config.hal.timebase.strip().upper()
    has_tim_timebase = tb_upper != "SYSTICK"
    timebase_instance = ""
    timebase_handle = ""
    timebase_irq = ""
    timebase_rcc_enable = ""
    timebase_apb = 1
    if has_tim_timebase:
        if tb_upper in {k.upper() for k in config.peripherals.tim}:
            raise ValueError(f"HAL timebase '{tb_upper}' conflicts with [peripherals.tim.{tb_upper}]")
        tb_periph = chip.get_peripheral(tb_upper)
        tb_irq_raw = tb_periph.interrupts.get("UP") or tb_periph.interrupts.get("GLOBAL") or tb_periph.name
        timebase_irq = resolve_irq_base(tb_irq_raw, startup_irqs)
        _register_nvic_priority(
            timebase_irq, config.hal.timebase_irq_priority, f"hal.timebase.{tb_periph.name}"
        )
        timebase_instance = tb_periph.name
        timebase_handle = f"h{tb_periph.name.lower()}"
        _add_irq(timebase_irq, f"HAL_TIM_IRQHandler(&{timebase_handle})")
        timebase_rcc_enable = _rcc_enable_macro(tb_periph, series)
        tb_bus = str(tb_periph.rcc.get("bus_clock", "PCLK1")).upper()
        timebase_apb = 2 if "PCLK2" in tb_bus else 1

    # DMA channels
    resolved_dmas = resolve_dma_assignments(chip, config)
    dma_ctx_list = [_dma_to_ctx(d, startup_irqs) for d in resolved_dmas]
    dma_by_owner: dict[str, list[dict[str, Any]]] = {}
    for d, d_ctx in zip(resolved_dmas, dma_ctx_list):
        dma_by_owner.setdefault(d_ctx["owner_periph"], []).append(d_ctx)
        dma_summary.append(
            (
                d_ctx["instance_macro"],
                f"{d_ctx['owner_periph']}.{d_ctx['signal']}",
                d.config.mode,
                d.config.data_width,
                d_ctx["irq_priority"],
            )
        )
        if d_ctx["irq"]:
            _register_nvic_priority(
                d_ctx["irq_base"],
                d_ctx["irq_priority"],
                f"dma.{d_ctx['owner_periph']}.{d_ctx['signal']}",
            )
            _add_irq(d_ctx["irq_base"], f"HAL_DMA_IRQHandler(&{d_ctx['handle_name']})")
    dma_controllers = sorted({d["controller"] for d in dma_ctx_list})

    # GPIO
    gpio_ports: set[str] = set()
    gpios: list[dict[str, Any]] = []
    exti_line_owners: dict[int, str] = {}
    exti_irqs: list[dict[str, Any]] = []
    seen_exti_irqs: set[str] = set()
    mode_map = {
        "output_pp": "GPIO_MODE_OUTPUT_PP",
        "output_od": "GPIO_MODE_OUTPUT_OD",
        "input": "GPIO_MODE_INPUT",
        "exti_rising": "GPIO_MODE_IT_RISING",
        "exti_falling": "GPIO_MODE_IT_FALLING",
        "exti_both": "GPIO_MODE_IT_RISING_FALLING",
    }
    pull_map = {"none": "GPIO_NOPULL", "up": "GPIO_PULLUP", "down": "GPIO_PULLDOWN"}
    speed_map = {
        "low": "GPIO_SPEED_FREQ_LOW",
        "medium": "GPIO_SPEED_FREQ_MEDIUM",
        "high": "GPIO_SPEED_FREQ_HIGH",
        "very_high": "GPIO_SPEED_FREQ_HIGH" if series == "f1" else "GPIO_SPEED_FREQ_VERY_HIGH",
    }

    for name, g in config.peripherals.gpio.items():
        port, pin_num, _, pin_macro = _split_pin(g.pin)
        gpio_ports.add(port)
        macro_prefix = re.sub(r"[^A-Za-z0-9_]", "_", (g.label or name).upper())
        is_output = g.mode in ("output_pp", "output_od")
        exti_irq = None
        if g.mode.startswith("exti_"):
            owner_label = f"gpio.{name} ({g.pin})"
            if pin_num in exti_line_owners:
                raise ValueError(
                    f"EXTI line conflict on EXTI{pin_num}: both '{exti_line_owners[pin_num]}' "
                    f"and '{owner_label}' use pin number {pin_num}"
                )
            exti_line_owners[pin_num] = owner_label
            exti_irq = _find_exti_irq(chip, pin_num)
            if exti_irq:
                irq_base = resolve_irq_base(exti_irq.removesuffix("_IRQn"), startup_irqs)
                exti_irq = f"{irq_base}_IRQn"
                _register_nvic_priority(irq_base, g.irq_priority, owner_label)
                _add_irq(irq_base, f"HAL_GPIO_EXTI_IRQHandler({pin_macro})")
                if irq_base.upper() not in seen_exti_irqs:
                    seen_exti_irqs.add(irq_base.upper())
                    exti_irqs.append({"irq": exti_irq, "irq_priority": g.irq_priority})
        gpios.append(
            {
                "name": name,
                "macro_prefix": macro_prefix,
                "port": port,
                "pin_macro": pin_macro,
                "is_output": is_output,
                "initial_state": "GPIO_PIN_SET" if g.initial == "high" else "GPIO_PIN_RESET",
                "mode_macro": mode_map[g.mode],
                "pull_macro": pull_map[g.pull],
                "speed_macro": speed_map[g.speed],
                "exti_irq": exti_irq,
                "irq_priority": g.irq_priority,
            }
        )

    # UART
    uarts: list[dict[str, Any]] = []
    uart_mode_map = {"tx_rx": "UART_MODE_TX_RX", "rx": "UART_MODE_RX", "tx": "UART_MODE_TX"}
    for inst, u in config.peripherals.uart.items():
        periph = chip.get_peripheral(inst)
        ports: list[str] = []
        tx_port = tx_pin_macro = tx_af_macro = None
        rx_port = rx_pin_macro = rx_af_macro = None
        if u.tx and u.mode in ("tx_rx", "tx"):
            tx_port, _, _, tx_pin_macro = _split_pin(u.tx)
            tx_af = chip.find_pin_af(periph.name, "TX", u.tx)
            tx_af_macro = f"(uint8_t){tx_af}U" if tx_af is not None else "0U"
            ports.append(tx_port)
        if u.rx and u.mode in ("tx_rx", "rx"):
            rx_port, _, _, rx_pin_macro = _split_pin(u.rx)
            rx_af = chip.find_pin_af(periph.name, "RX", u.rx)
            rx_af_macro = f"(uint8_t){rx_af}U" if rx_af is not None else "0U"
            if rx_port not in ports:
                ports.append(rx_port)
        handle = f"h{re.sub(r'^usart', 'uart', periph.name.lower())}"
        de_port = de_pin_macro = de_af_macro = None
        if u.rs485_de:
            de_port, _, _, de_pin_macro = _split_pin(u.rs485_de)
            de_af = chip.find_pin_af(periph.name, "DE", u.rs485_de)
            de_af_macro = f"(uint8_t){de_af}U" if de_af is not None else "0U"
            if de_port not in ports:
                ports.append(de_port)
        irq_name = resolve_irq_base(periph.interrupts.get("GLOBAL", periph.name), startup_irqs)
        if u.irq:
            _register_nvic_priority(irq_name, u.irq_priority, f"uart.{periph.name}")
            _add_irq(irq_name, f"HAL_UART_IRQHandler(&{handle})")
        uarts.append(
            {
                "instance": periph.name,
                "handle": handle,
                "baud": u.baud,
                "mode_macro": uart_mode_map[u.mode],
                "word_length_macro": "UART_WORDLENGTH_9B" if u.word_length == 9 else "UART_WORDLENGTH_8B",
                "stop_bits_macro": "UART_STOPBITS_2" if u.stop_bits == 2 else "UART_STOPBITS_1",
                "parity_macro": {"none": "UART_PARITY_NONE", "even": "UART_PARITY_EVEN", "odd": "UART_PARITY_ODD"}[
                    u.parity
                ],
                "rcc_enable": _rcc_enable_macro(periph, series),
                "ports": ports,
                "tx_port": tx_port,
                "tx_pin_macro": tx_pin_macro,
                "tx_af_macro": tx_af_macro,
                "rx_port": rx_port,
                "rx_pin_macro": rx_pin_macro,
                "rx_af_macro": rx_af_macro,
                "de_port": de_port,
                "de_pin_macro": de_pin_macro,
                "de_af_macro": de_af_macro,
                "rs485_polarity_macro": "UART_DE_POLARITY_LOW" if u.rs485_polarity == "low" else "UART_DE_POLARITY_HIGH",
                "irq": u.irq,
                "irq_name": irq_name,
                "irq_priority": u.irq_priority,
                "dmas": dma_by_owner.get(periph.name, []),
            }
        )
        periph_summary.append(
            (periph.name, "UART", f"{u.baud} bps ({u.mode}{', RS485' if u.rs485_de else ''})")
        )

    # SPI
    spis: list[dict[str, Any]] = []
    for inst, s in config.peripherals.spi.items():
        periph = chip.get_peripheral(inst)
        handle = f"h{periph.name.lower()}"
        pins_ctx: list[dict[str, str]] = []
        ports = []
        for sig, pin_val in (("SCK", s.sck), ("MISO", s.miso), ("MOSI", s.mosi)):
            if not pin_val:
                continue
            port, _, _, pin_macro = _split_pin(pin_val)
            af = chip.find_pin_af(periph.name, sig, pin_val)
            if port not in ports:
                ports.append(port)
            pins_ctx.append(
                {
                    "port": port,
                    "pin_macro": pin_macro,
                    "af_macro": f"(uint8_t){af}U" if af is not None else "0U",
                }
            )
        if series == "h7" and periph.name in ("SPI1", "SPI2", "SPI3"):
            spi_clk = (clock.input_hz * clock.plln) / (clock.pllm * clock.pllq)
        elif series == "h7" and periph.name in ("SPI4", "SPI5", "SPI6"):
            spi_clk = float(clock.pclk2_hz)
        else:
            spi_bus = str(periph.rcc.get("bus_clock", "PCLK1")).upper()
            spi_clk = float(clock.pclk2_hz if "PCLK2" in spi_bus else clock.pclk1_hz)
        if s.max_freq_hz is not None:
            prescaler, sck_hz = solve_spi_prescaler(spi_clk, s.max_freq_hz)
        else:
            prescaler = s.prescaler if s.prescaler is not None else 16
            sck_hz = spi_clk / prescaler
        irq_name = resolve_irq_base(periph.interrupts.get("GLOBAL", periph.name), startup_irqs)
        if s.irq:
            _register_nvic_priority(irq_name, s.irq_priority, f"spi.{periph.name}")
            _add_irq(irq_name, f"HAL_SPI_IRQHandler(&{handle})")
        spis.append(
            {
                "instance": periph.name,
                "handle": handle,
                "mode_macro": "SPI_MODE_MASTER" if s.mode == "master" else "SPI_MODE_SLAVE",
                "data_size_macro": "SPI_DATASIZE_16BIT" if s.data_size == 16 else "SPI_DATASIZE_8BIT",
                "cpol_macro": "SPI_POLARITY_HIGH" if s.cpol == "high" else "SPI_POLARITY_LOW",
                "cpha_macro": "SPI_PHASE_2EDGE" if s.cpha == "2edge" else "SPI_PHASE_1EDGE",
                "prescaler_macro": f"SPI_BAUDRATEPRESCALER_{prescaler}",
                "rcc_enable": _rcc_enable_macro(periph, series),
                "ports": ports,
                "pins": pins_ctx,
                "irq": s.irq,
                "irq_name": irq_name,
                "irq_priority": s.irq_priority,
                "dmas": dma_by_owner.get(periph.name, []),
            }
        )
        periph_summary.append(
            (periph.name, "SPI", f"SCK={sck_hz / 1e6:.3f} MHz (/{prescaler}, {s.mode})")
        )

    # I2C
    i2cs: list[dict[str, Any]] = []
    for inst, ic in config.peripherals.i2c.items():
        periph = chip.get_peripheral(inst)
        handle = f"h{periph.name.lower()}"
        scl_port, _, _, scl_pin_macro = _split_pin(ic.scl)
        sda_port, _, _, sda_pin_macro = _split_pin(ic.sda)
        scl_af = chip.find_pin_af(periph.name, "SCL", ic.scl)
        sda_af = chip.find_pin_af(periph.name, "SDA", ic.sda)
        version = periph.version or ("v1" if series in ("f1", "f4") else "v2")
        if version != "v1":
            if ic.timing is None:
                timing_val, actual_i2c_hz = compute_i2c_v2_timing(clock.pclk1_hz, ic.speed_hz)
            else:
                timing_val = ic.timing
                actual_i2c_hz = decode_i2c_v2_speed_hz(clock.pclk1_hz, timing_val)
                rel_err = abs(actual_i2c_hz - ic.speed_hz) / ic.speed_hz
                if rel_err > 0.20:
                    err_pct = (actual_i2c_hz - ic.speed_hz) / ic.speed_hz * 100.0
                    warnings.append(
                        f"{periph.name} manual timing=0x{timing_val:08X} on PCLK1={clock.pclk1_hz / 1e6:.2f} MHz "
                        f"estimates SCL≈{actual_i2c_hz / 1e3:.1f} kHz ({err_pct:+.1f}% vs speed_hz={ic.speed_hz})."
                    )
        else:
            timing_val = ic.timing or 0
            actual_i2c_hz = float(ic.speed_hz)
        ev_irq = resolve_irq_base(periph.interrupts.get("EV", f"{periph.name}_EV"), startup_irqs)
        er_irq = resolve_irq_base(periph.interrupts.get("ER", f"{periph.name}_ER"), startup_irqs)
        if ic.irq:
            _register_nvic_priority(ev_irq, ic.irq_priority, f"i2c.{periph.name}.EV")
            _register_nvic_priority(er_irq, ic.irq_priority, f"i2c.{periph.name}.ER")
            _add_irq(ev_irq, f"HAL_I2C_EV_IRQHandler(&{handle})")
            _add_irq(er_irq, f"HAL_I2C_ER_IRQHandler(&{handle})")
        i2cs.append(
            {
                "instance": periph.name,
                "handle": handle,
                "version": version,
                "speed_hz": ic.speed_hz,
                "actual_speed_hz": actual_i2c_hz,
                "timing_hex": f"0x{timing_val:08X}U",
                "rcc_enable": _rcc_enable_macro(periph, series),
                "scl_port": scl_port,
                "scl_pin_macro": scl_pin_macro,
                "scl_af_macro": f"(uint8_t){scl_af}U" if scl_af is not None else "0U",
                "sda_port": sda_port,
                "sda_pin_macro": sda_pin_macro,
                "sda_af_macro": f"(uint8_t){sda_af}U" if sda_af is not None else "0U",
                "irq": ic.irq,
                "ev_irq_name": ev_irq,
                "er_irq_name": er_irq,
                "irq_priority": ic.irq_priority,
                "dmas": dma_by_owner.get(periph.name, []),
            }
        )
        i2c_detail = (
            f"SCL≈{actual_i2c_hz / 1e3:.1f} kHz (TIMINGR=0x{timing_val:08X})"
            if version != "v1"
            else f"SCL≈{actual_i2c_hz / 1e3:.1f} kHz (target {ic.speed_hz / 1e3:.0f} kHz)"
        )
        periph_summary.append((periph.name, "I2C", i2c_detail))

    # TIM
    tims: list[dict[str, Any]] = []
    tim_has_base = False
    tim_has_pwm = False
    for inst, t in config.peripherals.tim.items():
        periph = chip.get_peripheral(inst)
        handle = f"h{periph.name.lower()}"
        ch_list: list[dict[str, Any]] = []
        ports = []
        for ch_num, pin_val in sorted(t.channels.items()):
            port, _, _, pin_macro = _split_pin(pin_val)
            af = chip.find_pin_af(periph.name, f"CH{ch_num}", pin_val)
            if port not in ports:
                ports.append(port)
            ch_list.append(
                {
                    "channel": ch_num,
                    "port": port,
                    "pin_macro": pin_macro,
                    "af_macro": f"(uint8_t){af}U" if af is not None else "0U",
                }
            )
        if ch_list:
            tim_has_pwm = True
        else:
            tim_has_base = True
        tim_bus = str(periph.rcc.get("bus_clock", "PCLK1")).upper()
        if "PCLK2" in tim_bus:
            tim_pclk, tim_apb_div = clock.pclk2_hz, clock.apb2_div
        else:
            tim_pclk, tim_apb_div = clock.pclk1_hz, clock.apb1_div
        tim_clk = tim_pclk * (1 if tim_apb_div == 1 else 2)
        if t.freq_hz is not None:
            is_32bit = ("32" in (periph.block or "")) or (periph.name in ("TIM2", "TIM5"))
            prescaler, period, tim_freq = solve_tim_freq(tim_clk, t.freq_hz, is_32bit=is_32bit)
            rel_err = abs(tim_freq - t.freq_hz) / t.freq_hz
            if rel_err > 0.01:
                err_pct = (tim_freq - t.freq_hz) / t.freq_hz * 100.0
                warnings.append(
                    f"{periph.name} solved freq_hz={tim_freq:.2f} Hz deviates from target {t.freq_hz:.2f} Hz "
                    f"({err_pct:+.2f}%, PSC={prescaler}, ARR={period})."
                )
        else:
            prescaler = t.prescaler if t.prescaler is not None else 0
            period = t.period if t.period is not None else 999
            tim_freq = tim_clk / ((prescaler + 1) * (period + 1))
        irq_raw = periph.interrupts.get("UP") or periph.interrupts.get("GLOBAL") or periph.name
        irq_name = resolve_irq_base(irq_raw, startup_irqs)
        if t.irq:
            _register_nvic_priority(irq_name, t.irq_priority, f"tim.{periph.name}")
            _add_irq(irq_name, f"HAL_TIM_IRQHandler(&{handle})")
        tims.append(
            {
                "instance": periph.name,
                "handle": handle,
                "prescaler": prescaler,
                "period": period,
                "channels": ch_list,
                "ports": ports,
                "rcc_enable": _rcc_enable_macro(periph, series),
                "irq": t.irq,
                "irq_name": irq_name,
                "irq_priority": t.irq_priority,
            }
        )
        tim_mode = "PWM" if ch_list else "Base"
        periph_summary.append(
            (
                periph.name,
                f"TIM ({tim_mode})",
                f"{tim_freq:.2f} Hz (clk={tim_clk / 1e6:.1f} MHz, PSC={prescaler}, ARR={period})",
            )
        )

    # CAN / FDCAN
    cans: list[dict[str, Any]] = []
    has_fdcan = False
    has_bxcan = False
    fdcan_offset = 0
    for inst, c in config.peripherals.can.items():
        periph = chip.get_peripheral(inst)
        is_fdcan = periph.version == "fdcan_v1" or periph.name.startswith("FDCAN")
        if is_fdcan:
            has_fdcan = True
        else:
            has_bxcan = True
        handle_type = "FDCAN_HandleTypeDef" if is_fdcan else "CAN_HandleTypeDef"
        handle = f"h{periph.name.lower()}"
        tx_port, _, _, tx_pin_macro = _split_pin(c.tx)
        rx_port, _, _, rx_pin_macro = _split_pin(c.rx)
        tx_af = chip.find_pin_af(periph.name, "TX", c.tx)
        rx_af = chip.find_pin_af(periph.name, "RX", c.rx)

        can_clk_hz, clk_source = _can_clock_hz(clock, is_fdcan, series)
        presc, seg1, seg2, sjw, actual_baud, can_warning = resolve_can_timing(
            periph.name, c, can_clk_hz, clk_source, is_fdcan
        )
        if can_warning:
            warnings.append(can_warning)
        sp_pct = (1 + seg1) / (1 + seg1 + seg2) * 100.0
        baud_err_pct = (actual_baud - c.baud) / c.baud * 100.0
        periph_summary.append(
            (
                periph.name,
                "FDCAN" if is_fdcan else "CAN",
                f"{actual_baud:.0f} bps ({baud_err_pct:+.2f}%, SP={sp_pct:.1f}%, {clk_source}={can_clk_hz / 1e6:.2f} MHz)",
            )
        )

        it0_irq = resolve_irq_base(periph.interrupts.get("IT0", f"{periph.name}_IT0"), startup_irqs)
        rx0_irq = resolve_irq_base(periph.interrupts.get("RX0", f"{periph.name}_RX0"), startup_irqs)
        if c.irq:
            if is_fdcan:
                _register_nvic_priority(it0_irq, c.irq_priority, f"can.{periph.name}")
                _add_irq(it0_irq, f"HAL_FDCAN_IRQHandler(&{handle})")
            else:
                _register_nvic_priority(rx0_irq, c.irq_priority, f"can.{periph.name}")
                _add_irq(rx0_irq, f"HAL_CAN_IRQHandler(&{handle})")

        cans.append(
            {
                "instance": periph.name,
                "handle": handle,
                "handle_type": handle_type,
                "is_fdcan": is_fdcan,
                "prescaler": presc,
                "seg1": seg1,
                "seg2": seg2,
                "sjw": sjw,
                "msg_ram_offset": fdcan_offset,
                "rcc_enable": _rcc_enable_macro(periph, series),
                "tx_port": tx_port,
                "tx_pin_macro": tx_pin_macro,
                "tx_af_macro": f"(uint8_t){tx_af}U" if tx_af is not None else "0U",
                "rx_port": rx_port,
                "rx_pin_macro": rx_pin_macro,
                "rx_af_macro": f"(uint8_t){rx_af}U" if rx_af is not None else "0U",
                "irq": c.irq,
                "it0_irq_name": it0_irq,
                "rx0_irq_name": rx0_irq,
                "irq_priority": c.irq_priority,
            }
        )
        if is_fdcan:
            fdcan_offset += 256

    # ADC
    adcs: list[dict[str, Any]] = []
    for inst, a in config.peripherals.adc.items():
        periph = chip.get_peripheral(inst)
        handle = f"h{periph.name.lower()}"
        ch_list = []
        ports = []
        for ch_num, pin_val in sorted(a.channels.items()):
            port, _, _, pin_macro = _split_pin(pin_val)
            if port not in ports:
                ports.append(port)
            ch_list.append({"channel": ch_num, "port": port, "pin_macro": pin_macro})
        if len(ch_list) > 16:
            raise ValueError(f"{periph.name} supports at most 16 regular channels (got {len(ch_list)})")
        nbr_of_conversion = max(1, len(ch_list))
        scan_enabled = len(ch_list) > 1
        dma_mode = a.dma.mode if a.dma is not None else None
        continuous = a.continuous if a.continuous is not None else (dma_mode == "circular")
        dma_continuous = dma_mode == "circular"
        eoc_selection = "ADC_EOC_SEQ_CONV" if scan_enabled else "ADC_EOC_SINGLE_CONV"
        if dma_mode == "circular":
            h7_conv_data_mgmt = "ADC_CONVERSIONDATA_DMA_CIRCULAR"
        elif dma_mode == "normal":
            h7_conv_data_mgmt = "ADC_CONVERSIONDATA_DMA_ONESHOT"
        else:
            h7_conv_data_mgmt = "ADC_CONVERSIONDATA_DR"
        adcs.append(
            {
                "instance": periph.name,
                "handle": handle,
                "resolution": a.resolution,
                "nbr_of_conversion": nbr_of_conversion,
                "scan_enabled": scan_enabled,
                "continuous": continuous,
                "dma_continuous": dma_continuous,
                "eoc_selection": eoc_selection,
                "h7_conv_data_mgmt": h7_conv_data_mgmt,
                "rcc_enable": _rcc_enable_macro(periph, series),
                "ports": ports,
                "channels": ch_list,
                "dmas": dma_by_owner.get(periph.name, []),
            }
        )
        periph_summary.append(
            (
                periph.name,
                "ADC",
                f"{len(ch_list)}ch {a.resolution}b ({'scan' if scan_enabled else 'single'}, "
                f"{'cont' if continuous else 'oneshot'}"
                f"{', DMA-' + dma_mode if dma_mode else ''})",
            )
        )

    packs_root = get_packs_cache_dir()
    include_dirs: list[str] = []
    if packs is not None:
        include_dirs = [
            _format_pack_path(packs.cmsis_core_include, packs_root),
            _format_pack_path(packs.cmsis_device_include, packs_root),
            _format_pack_path(packs.hal_driver_include, packs_root),
        ]
        legacy_inc = packs.hal_driver_include / "Legacy"
        if legacy_inc.is_dir():
            include_dirs.append(_format_pack_path(legacy_inc, packs_root))

    # Console (printf redirection)
    raw_console = config.console.target.strip()
    console_mode = "none"
    console_uart_handle = ""
    if raw_console.lower() == "none":
        console_mode = "none"
    elif raw_console.lower() == "itm":
        if chip.core_name.lower() in ("cm0", "cm0p"):
            raise ValueError(f"console.target='itm' is not supported on {chip.name} ({chip.core_name}, no SWO/ITM)")
        console_mode = "itm"
    else:
        target_inst = raw_console.upper()
        matched_uart = next((u for u in uarts if u["instance"].upper() == target_inst), None)
        if matched_uart is None:
            avail = ", ".join(u["instance"] for u in uarts) or "none"
            raise ValueError(
                f"console.target='{config.console.target}' is not configured in [peripherals.uart] "
                f"(available: {avail}; or use 'itm' / 'none')"
            )
        uart_cfg = next(cfg for k, cfg in config.peripherals.uart.items() if k.upper() == target_inst)
        if uart_cfg.mode not in ("tx_rx", "tx"):
            raise ValueError(f"console.target='{target_inst}' must enable TX (mode='tx_rx' or 'tx', got '{uart_cfg.mode}')")
        console_mode = "uart"
        console_uart_handle = matched_uart["handle"]

    if series == "h7" and config.hal.enable_dcache:
        non_cacheable_ranges = [
            (r["origin"], r["origin"] + r["size"]) for r in mpu_regions if not r["cacheable"]
        ]
        if dma_ctx_list and not non_cacheable_ranges:
            warnings.append(
                "H7 D-Cache is enabled with active DMA channels, but no non-cacheable MPU region is declared. "
                "Add cacheable = false on a DMA SRAM region in [linker.regions.*] (or declare [mpu.regions.*]) "
                "or set [hal].enable_dcache = false to prevent cache-coherency corruption."
            )
        for sec in custom_sections:
            if "dma" not in sec["name"].lower() or sec["region_kind"] != "ram":
                continue
            s_start = sec["region_origin"]
            s_end = s_start + sec["region_size"]
            in_tcm = (0x20000000 <= s_start and s_end <= 0x20020000) or (
                0x00000000 <= s_start and s_end <= 0x00010000
            )
            if in_tcm:
                continue
            covered = any(lo <= s_start and s_end <= hi for lo, hi in non_cacheable_ranges)
            if not covered:
                warnings.append(
                    f"DMA section '.{sec['name']}' in region '{sec['region']}' "
                    f"(0x{s_start:08X}..0x{s_end:08X}) is not covered by a non-cacheable MPU region while D-Cache is enabled."
                )

    nvic_summary.sort(key=lambda item: (item[0], item[1], item[2]))

    return {
        "project_name": config.project.name,
        "c_standard": config.project.c_standard,
        "cpp": config.project.cpp,
        "cxx_standard": config.project.cxx_standard,
        "console_mode": console_mode,
        "console_uart_handle": console_uart_handle,
        "console_crlf": config.console.crlf,
        "console_timeout_ms": config.console.timeout_ms,
        "chip": chip,
        "series": series,
        "clock": clock,
        "rtos": config.hal.rtos,
        "has_tim_timebase": has_tim_timebase,
        "timebase_instance": timebase_instance,
        "timebase_handle": timebase_handle,
        "timebase_irq": timebase_irq,
        "timebase_rcc_enable": timebase_rcc_enable,
        "timebase_apb": timebase_apb,
        "primary_flash": primary_flash,
        "extra_flashes": extra_flashes,
        "primary_ram": primary_ram,
        "extra_rams": extra_rams,
        "custom_sections": custom_sections,
        "mpu_regions": mpu_regions,
        "zero_init_sections": zero_init_sections,
        "zero_init_needs_h7_d2_clk": zero_init_needs_h7_d2_clk,
        "enable_icache": config.hal.enable_icache,
        "enable_dcache": config.hal.enable_dcache,
        "heap_size_hex": f"0x{effective_heap:X}",
        "stack_size_hex": f"0x{config.build.stack_size:X}",
        "gpio_ports_to_enable": sorted(gpio_ports),
        "gpios": gpios,
        "exti_irqs": exti_irqs,
        "dma_channels": dma_ctx_list,
        "dma_controllers": dma_controllers,
        "uarts": uarts,
        "spis": spis,
        "i2cs": i2cs,
        "tims": tims,
        "tim_has_base": tim_has_base,
        "tim_has_pwm": tim_has_pwm,
        "cans": cans,
        "has_fdcan": has_fdcan,
        "has_bxcan": has_bxcan,
        "adcs": adcs,
        "irq_handlers": irq_handlers,
        "target_flags": " ".join(chip.gcc_cpu_flags),
        "hal_sources": [_format_pack_path(p, packs_root) for p in (hal_sources or [])],
        "system_c_path": _format_pack_path(system_c, packs_root) if system_c is not None else "",
        "startup_asm_path": _format_pack_path(startup_asm, packs_root) if startup_asm is not None else "",
        "include_dirs": include_dirs,
        "cmsis_device_macro": cmsis_macro,
        "hse_hz": config.clock.hse_hz,
        "extra_defines": config.build.extra_defines,
        "extra_cflags": config.build.extra_cflags,
        "use_printf_float": config.build.use_printf_float,
        "warnings": warnings,
        "periph_summary": periph_summary,
        "nvic_summary": nvic_summary,
        "dma_summary": dma_summary,
    }
