"""Typer CLI entrypoint for stm32cube_cli (`stm32` / `stm32cube`)."""

from __future__ import annotations

import difflib
import json
import os
import sys
import tomllib
from pathlib import Path
from typing import Optional

import typer
from pydantic import BaseModel, ValidationError
from rich.console import Console
from rich.markup import escape as rich_escape
from rich.progress import BarColumn, DownloadColumn, Progress, TextColumn, TransferSpeedColumn
from rich.table import Table

from stm32cube_cli import __version__
from stm32cube_cli.boards import get_board_preset, list_board_presets
from stm32cube_cli.builder import BuildResult, clean_project, find_elf_artifact, run_build, update_size_history
from stm32cube_cli.chip_db import get_chip_info, search_chips
from stm32cube_cli.config import (
    AdcConfig,
    BuildConfig,
    CanConfig,
    ClockConfig,
    ConsoleConfig,
    DmaChannelConfig,
    FlashConfig,
    GpioPinConfig,
    HalConfig,
    I2cConfig,
    LinkerConfig,
    LinkerRegionConfig,
    LinkerSectionConfig,
    MonitorConfig,
    MpuConfig,
    MpuRegionConfig,
    PeripheralDmaConfig,
    PeripheralsConfig,
    ProjectConfig,
    SpiConfig,
    Stm32Config,
    TimConfig,
    UartConfig,
    export_json_schema,
    load_config,
)
from stm32cube_cli.doctor import check_environment
from stm32cube_cli.flasher import (
    build_rtt_attach_argv,
    build_rtt_run_argv,
    list_probes,
    run_debug_session,
    run_erase,
    run_flash,
    run_reset,
    run_rtt_session,
)
from stm32cube_cli.generator import check_project, generate_project, init_project
from stm32cube_cli.ioc_importer import import_ioc_to_dir
from stm32cube_cli.monitor import run_monitor
from stm32cube_cli.packs import clean_cached_packs, ensure_series_packs, list_cached_packs, load_pack_lock, write_pack_lock
from stm32cube_cli.paths import find_project_root, find_stm32_toml, get_cache_dir
from stm32cube_cli.size_analyzer import analyze_elf_size

console = Console()
err_console = Console(stderr=True)

app = typer.Typer(
    name="stm32",
    help="Zero-Cube full-workflow STM32 CLI (codegen, CMake/Ninja build, size, flash, monitor).",
    no_args_is_help=True,
    rich_markup_mode="rich",
)

chip_app = typer.Typer(help="Query STM32 chip metadata, memory map, and pin alternate functions.")
board_app = typer.Typer(help="List built-in STM32 development board presets.")
pack_app = typer.Typer(help="Manage cached ST HAL and CMSIS packs.")
probe_app = typer.Typer(help="List connected SWD probes, DFU devices, and serial ports.")

app.add_typer(chip_app, name="chip")
app.add_typer(board_app, name="board")
app.add_typer(pack_app, name="pack")
app.add_typer(probe_app, name="probe")


_CONFIG_MODELS_BY_LOC: dict[str, type[BaseModel]] = {
    "": Stm32Config,
    "project": ProjectConfig,
    "clock": ClockConfig,
    "console": ConsoleConfig,
    "hal": HalConfig,
    "linker": LinkerConfig,
    "linker.regions.*": LinkerRegionConfig,
    "linker.sections.*": LinkerSectionConfig,
    "mpu": MpuConfig,
    "mpu.regions.*": MpuRegionConfig,
    "peripherals": PeripheralsConfig,
    "peripherals.gpio.*": GpioPinConfig,
    "peripherals.uart.*": UartConfig,
    "peripherals.uart.*.dma": PeripheralDmaConfig,
    "peripherals.uart.*.dma.*": DmaChannelConfig,
    "peripherals.spi.*": SpiConfig,
    "peripherals.spi.*.dma": PeripheralDmaConfig,
    "peripherals.spi.*.dma.*": DmaChannelConfig,
    "peripherals.i2c.*": I2cConfig,
    "peripherals.i2c.*.dma": PeripheralDmaConfig,
    "peripherals.i2c.*.dma.*": DmaChannelConfig,
    "peripherals.tim.*": TimConfig,
    "peripherals.can.*": CanConfig,
    "peripherals.adc.*": AdcConfig,
    "peripherals.adc.*.dma": DmaChannelConfig,
    "build": BuildConfig,
    "flash": FlashConfig,
    "monitor": MonitorConfig,
}


def _known_fields_for_loc(parent_loc: tuple[object, ...]) -> list[str]:
    parts = [str(p) for p in parent_loc]
    exact = ".".join(parts)
    if exact in _CONFIG_MODELS_BY_LOC:
        return list(_CONFIG_MODELS_BY_LOC[exact].model_fields.keys())
    if len(parts) >= 2 and parts[0] == "peripherals":
        if len(parts) == 3:
            pat = f"peripherals.{parts[1]}.*"
        elif len(parts) == 4 and parts[3] == "dma":
            pat = f"peripherals.{parts[1]}.*.dma"
        elif len(parts) == 5 and parts[3] == "dma":
            pat = f"peripherals.{parts[1]}.*.dma.*"
        else:
            return []
        model = _CONFIG_MODELS_BY_LOC.get(pat)
        return list(model.model_fields.keys()) if model else []
    if len(parts) == 3 and parts[0] == "linker":
        pat = f"linker.{parts[1]}.*"
        model = _CONFIG_MODELS_BY_LOC.get(pat)
        return list(model.model_fields.keys()) if model else []
    if len(parts) == 3 and parts[0] == "mpu":
        pat = f"mpu.{parts[1]}.*"
        model = _CONFIG_MODELS_BY_LOC.get(pat)
        return list(model.model_fields.keys()) if model else []
    return []


def _format_config_error(exc: Exception) -> str:
    if isinstance(exc, tomllib.TOMLDecodeError):
        return f"Invalid stm32.toml syntax: {exc}"
    if isinstance(exc, ValidationError):
        lines = ["Invalid stm32.toml configuration:"]
        for err in exc.errors():
            loc = tuple(err.get("loc", ()))
            loc_str = ".".join(str(p) for p in loc) or "<root>"
            msg = err.get("msg", "validation error")
            extra_hint = ""
            if err.get("type") == "extra_forbidden" and loc:
                bad_key = str(loc[-1])
                candidates = _known_fields_for_loc(loc[:-1])
                matches = difflib.get_close_matches(bad_key, candidates, n=2, cutoff=0.6)
                if matches:
                    extra_hint = f" (did you mean: {', '.join(matches)}?)"
            lines.append(f"  - {loc_str}: {msg}{extra_hint}")
        return "\n".join(lines)
    return str(exc)


def _fail(msg: str, code: int = 1) -> None:
    err_console.print(f"[bold red]Error:[/bold red] {rich_escape(msg)}")
    raise typer.Exit(code=code)


def _usage_bar(percent: float, width: int = 18) -> str:
    clamped = max(0.0, min(100.0, percent))
    filled = round(clamped / 100.0 * width)
    color = "green" if clamped < 70 else ("yellow" if clamped < 90 else "red")
    bar = "█" * filled + "░" * (width - filled)
    return f"[{color}]{bar}[/{color}] {percent:5.1f}%"


def _project_context(project_dir: Optional[Path]) -> tuple[Path, Stm32Config | None]:
    if project_dir is not None:
        root = project_dir.resolve()
        toml = root / "stm32.toml"
    else:
        root = find_project_root()
        toml = find_stm32_toml(root)
    if toml and toml.is_file():
        try:
            cfg = load_config(toml)
        except Exception as exc:
            _fail(_format_config_error(exc))
            raise AssertionError("unreachable")
        return root, cfg
    return root, None


@app.callback(invoke_without_command=True)
def main_callback(
    version: bool = typer.Option(False, "--version", "-V", help="Show stm32cube_cli version and exit."),
) -> None:
    if version:
        console.print(f"stm32cube_cli {__version__}")
        raise typer.Exit()


def _resolve_mcu_arg(mcu: Optional[str], project_dir: Optional[Path]) -> str:
    if mcu:
        return mcu
    _, cfg = _project_context(project_dir)
    if cfg is not None:
        return cfg.project.mcu
    _fail("MCU not specified and no stm32.toml found in current/parent directories.")
    raise AssertionError("unreachable")


@app.command()
def doctor(
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Check toolchain, build tools, and flasher backends on PATH."""
    checks = check_environment()
    missing_required = any((not c.found or not c.healthy) and c.category == "required" for c in checks)
    if json_output:
        payload = {
            "cache_dir": str(get_cache_dir()),
            "ok": not missing_required,
            "tools": [
                {
                    "name": c.name,
                    "category": c.category,
                    "found": c.found,
                    "healthy": c.healthy,
                    "path": c.path,
                    "version": c.version,
                    "hint": c.hint,
                }
                for c in checks
            ],
        }
        print(json.dumps(payload, indent=2))
        if missing_required:
            raise typer.Exit(code=1)
        return

    table = Table(title="stm32cube_cli Environment Check")
    table.add_column("Tool", style="bold")
    table.add_column("Level")
    table.add_column("Status")
    table.add_column("Version / Path")

    for c in checks:
        if c.found and not c.healthy:
            status = "[red]BROKEN[/red]"
        elif c.found:
            status = "[green]OK[/green]"
        else:
            status = "[red]MISSING[/red]" if c.category == "required" else "[dim]not found[/dim]"
        info = (
            f"{rich_escape(c.version)}\n[dim]{rich_escape(str(c.path))}[/dim]"
            if c.found
            else f"[dim]{rich_escape(c.hint)}[/dim]"
        )
        table.add_row(c.name, c.category, status, info)

    console.print(table)
    console.print(f"[dim]Cache directory: {get_cache_dir()}[/dim]")
    if sys.platform.startswith("linux") and hasattr(os, "geteuid") and os.geteuid() != 0:
        import grp

        user_gids = {os.getgid(), *os.getgroups()}
        serial_groups = []
        for gname in ("dialout", "uucp"):
            try:
                serial_groups.append(grp.getgrnam(gname))
            except KeyError:
                pass
        if serial_groups and not any(g.gr_gid in user_gids for g in serial_groups):
            gnames = "/".join(g.gr_name for g in serial_groups)
            console.print(
                f"[yellow]Tip:[/yellow] Current user is not in '{gnames}' group; "
                f"add with `sudo usermod -aG {serial_groups[0].gr_name} $USER` for serial/UART access."
            )
    if missing_required:
        raise typer.Exit(code=1)


@app.command()
def init(
    directory: Path = typer.Argument(Path("."), help="Target project directory."),
    board: Optional[str] = typer.Option(None, "--board", "-b", help="Board preset ID (see `stm32 board list`)."),
    mcu: Optional[str] = typer.Option(None, "--mcu", "-m", help="Target STM32 MCU (required unless --board is set)."),
    name: Optional[str] = typer.Option(None, "--name", "-n", help="Project name (defaults to directory name)."),
    clock_source: Optional[str] = typer.Option(None, "--clock", help="Clock source: hse or hsi (required unless --board is set)."),
    hse_hz: Optional[int] = typer.Option(None, "--hse", help="External crystal frequency in Hz (required when --clock hse)."),
    sysclk_hz: Optional[int] = typer.Option(None, "--sysclk", help="Target SYSCLK frequency in Hz."),
    cpp: bool = typer.Option(False, "--cpp", help="Enable C++ support (src/main.cpp)."),
    offline: bool = typer.Option(False, "--offline", help="Use cached chip metadata only (no network)."),
    force: bool = typer.Option(False, "--force", "-f", help="Overwrite existing scaffold files."),
) -> None:
    """Initialize a new zero-Cube STM32 project with stm32.toml and CMake."""
    target = directory.resolve()
    proj_name = name or target.name
    preset = None
    if board:
        try:
            preset = get_board_preset(board)
        except Exception as exc:
            _fail(str(exc))
    eff_mcu = mcu or (preset.mcu if preset else None)
    eff_clock = clock_source or (preset.clock_source if preset else None)
    eff_hse = hse_hz if hse_hz is not None else (preset.hse_hz if preset and eff_clock == "hse" else None)
    eff_sysclk = sysclk_hz if sysclk_hz is not None else (preset.sysclk_hz if preset else None)
    if not eff_mcu:
        _fail("Missing required option `--mcu` (or pass `--board <PRESET>`).")
        raise AssertionError("unreachable")
    if not eff_clock:
        _fail("Missing required option `--clock` (hse or hsi; or pass `--board <PRESET>`).")
        raise AssertionError("unreachable")
    try:
        written = init_project(
            target_dir=target,
            name=proj_name,
            mcu=eff_mcu,
            clock_source=eff_clock,
            hse_hz=eff_hse,
            sysclk_hz=eff_sysclk,
            cpp=cpp,
            force=force,
            offline=offline,
            board=preset,
        )
    except Exception as exc:
        _fail(str(exc))

    label = f"{eff_mcu.upper()} / {preset.id}" if preset else eff_mcu.upper()
    console.print(f"[green]Initialized STM32 project[/green] [bold]{proj_name}[/bold] ({label}) in {target}")
    for path in written:
        console.print(f"  + {path.relative_to(target)}")
    console.print("\nNext steps:\n  1. Edit `stm32.toml` to configure clocks/peripherals\n  2. Run `stm32 build`")


def _run_gen(project_dir: Optional[Path], refresh_packs: bool, offline: bool = False) -> None:
    root = (project_dir or find_project_root()).resolve()
    try:
        with console.status("Generating BSP and resolving packs..."):
            res = generate_project(root, refresh_packs=refresh_packs, offline=offline)
    except Exception as exc:
        _fail(_format_config_error(exc))

    clk = res.clock
    console.print(
        f"[green]Generated BSP[/green] for [bold]{res.chip.name}[/bold] ({res.cmsis_device_macro}) -> {res.output_dir}"
    )
    console.print(
        f"  Clock: SYSCLK={clk.sysclk_hz/1e6:.2f} MHz | HCLK={clk.hclk_hz/1e6:.2f} MHz | "
        f"PCLK1={clk.pclk1_hz/1e6:.2f} MHz | PCLK2={clk.pclk2_hz/1e6:.2f} MHz"
    )
    if clk.is_fallback_hsi:
        console.print("  [yellow]Note:[/yellow] Using generic HSI fallback clock for this series.")
    for warn in res.warnings:
        console.print(f"  [yellow]Warning:[/yellow] {rich_escape(warn)}")
    console.print(
        f"  Packs: cmsis-core={res.packs.cmsis_core_version}, "
        f"device={res.packs.cmsis_device_version}, hal={res.packs.hal_driver_version}"
    )
    if res.files_unchanged or res.files_removed:
        summary = f"  Files: {len(res.files_written)} updated, {len(res.files_unchanged)} unchanged"
        if res.files_removed:
            summary += f", {len(res.files_removed)} removed"
        console.print(summary)


@app.command()
def check(
    project_dir: Optional[Path] = typer.Option(None, "--dir", "-C", help="Project directory."),
    offline: bool = typer.Option(False, "--offline", help="Use cached chip metadata only."),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Validate stm32.toml and print peripheral timing, NVIC priority, and DMA summaries without writing files."""
    root = (project_dir or find_project_root()).resolve()
    try:
        res = check_project(root, offline=offline)
    except Exception as exc:
        _fail(_format_config_error(exc))

    clk = res.clock
    if json_output:
        payload = {
            "mcu": res.chip.name,
            "series": res.chip.series,
            "clock": {
                "source": clk.source,
                "hse_hz": clk.hse_hz,
                "sysclk_hz": clk.sysclk_hz,
                "hclk_hz": clk.hclk_hz,
                "pclk1_hz": clk.pclk1_hz,
                "pclk2_hz": clk.pclk2_hz,
                "error_hz": clk.error_hz,
                "is_fallback_hsi": clk.is_fallback_hsi,
            },
            "peripherals": [
                {"instance": inst, "type": kind, "detail": detail}
                for inst, kind, detail in res.periph_summary
            ],
            "nvic": [
                {"priority": prio, "irqn": irqn, "owner": owner}
                for prio, irqn, owner in res.nvic_summary
            ],
            "dma": [
                {"stream": stream, "owner": owner, "mode": mode, "width": width, "irq_priority": prio}
                for stream, owner, mode, width, prio in res.dma_summary
            ],
            "warnings": res.warnings,
        }
        print(json.dumps(payload, indent=2))
        return
    console.print(f"[green]Check passed[/green] for [bold]{res.chip.name}[/bold]")
    console.print(
        f"  Clock: SYSCLK={clk.sysclk_hz/1e6:.2f} MHz | HCLK={clk.hclk_hz/1e6:.2f} MHz | "
        f"PCLK1={clk.pclk1_hz/1e6:.2f} MHz | PCLK2={clk.pclk2_hz/1e6:.2f} MHz"
    )
    if clk.is_fallback_hsi:
        console.print("  [yellow]Note:[/yellow] Using generic HSI fallback clock for this series.")

    if res.periph_summary:
        p_table = Table(title="Peripheral Clocks & Timing")
        p_table.add_column("Instance", style="bold")
        p_table.add_column("Type")
        p_table.add_column("Effective Timing / Mode")
        for inst, kind, detail in res.periph_summary:
            p_table.add_row(inst, kind, rich_escape(detail))
        console.print(p_table)

    if res.nvic_summary:
        n_table = Table(title="NVIC Priority Map")
        n_table.add_column("Prio", justify="right", style="cyan")
        n_table.add_column("IRQn", style="bold")
        n_table.add_column("Owner")
        for prio, irqn, owner in res.nvic_summary:
            n_table.add_row(str(prio), irqn, rich_escape(owner))
        console.print(n_table)

    if res.dma_summary:
        d_table = Table(title="DMA Assignments")
        d_table.add_column("Stream / Channel", style="bold")
        d_table.add_column("Owner")
        d_table.add_column("Mode")
        d_table.add_column("Width")
        d_table.add_column("IRQ Prio", justify="right")
        for stream, owner, mode, width, prio in res.dma_summary:
            d_table.add_row(stream, rich_escape(owner), mode, width, str(prio))
        console.print(d_table)

    for warn in res.warnings:
        console.print(f"  [yellow]Warning:[/yellow] {rich_escape(warn)}")


@app.command()
def gen(
    project_dir: Optional[Path] = typer.Option(None, "--dir", "-C", help="Project directory."),
    refresh_packs: bool = typer.Option(False, "--refresh-packs", help="Re-download HAL/CMSIS packs."),
    offline: bool = typer.Option(False, "--offline", help="Use cached metadata and packs only."),
) -> None:
    """Generate HAL config, linker script, peripheral init C code, and CMake rules into generated/."""
    _run_gen(project_dir, refresh_packs, offline=offline)


@app.command(name="generate", hidden=True)
def generate_alias(
    project_dir: Optional[Path] = typer.Option(None, "--dir", "-C", help="Project directory."),
    refresh_packs: bool = typer.Option(False, "--refresh-packs", help="Re-download HAL/CMSIS packs."),
    offline: bool = typer.Option(False, "--offline", help="Use cached metadata and packs only."),
) -> None:
    """Alias for `gen`."""
    _run_gen(project_dir, refresh_packs, offline=offline)


@app.command(name="schema")
def schema_cmd(
    output: Optional[Path] = typer.Option(None, "--output", "-o", help="Write JSON Schema to file instead of stdout."),
) -> None:
    """Export JSON Schema for stm32.toml editor completion and validation."""
    text = json.dumps(export_json_schema(), indent=2) + "\n"
    if output is not None:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(text, encoding="utf-8")
        console.print(f"[green]Wrote schema[/green] -> {output}")
    else:
        print(text, end="")


@app.command(name="import-ioc")
def import_ioc_cmd(
    ioc_file: Path = typer.Argument(..., help="Path to CubeMX .ioc file."),
    output: Optional[Path] = typer.Option(None, "--output", "-o", help="Output stm32.toml path (default: ./stm32.toml)."),
    init_dir: Optional[Path] = typer.Option(None, "--init-dir", "-d", help="Scaffold a full project in DIR with the imported stm32.toml."),
    force: bool = typer.Option(False, "--force", "-f", help="Overwrite existing files."),
) -> None:
    """One-shot migration: convert a CubeMX .ioc file to stm32.toml (and optional project scaffold)."""
    if not ioc_file.is_file():
        _fail(f".ioc file not found: {ioc_file}")
    try:
        res = import_ioc_to_dir(ioc_file, output_toml=output, init_dir=init_dir, force=force)
    except Exception as exc:
        _fail(str(exc))

    s = res.summary
    dest_label = str(init_dir.resolve()) if init_dir else str((output or Path("stm32.toml")).resolve())
    console.print(f"[green]Imported[/green] {ioc_file.name} -> [bold]{dest_label}[/bold]")
    console.print(
        f"  MCU: {s['mcu']} | Timebase: {s['timebase']} | RTOS: {s['rtos']}\n"
        f"  GPIO: {s['gpio']} | UART: {s['uart']} | SPI: {s['spi']} | I2C: {s['i2c']} | "
        f"TIM: {s['tim']} | CAN: {s['can']} | ADC: {s['adc']} | DMA: {s['dma']}"
    )
    if res.warnings:
        warn_table = Table(title="Manual Review Items (Not Auto-Generated)")
        warn_table.add_column("#", justify="right", style="yellow")
        warn_table.add_column("Note", style="yellow")
        for idx, msg in enumerate(res.warnings, 1):
            warn_table.add_row(str(idx), rich_escape(msg))
        console.print(warn_table)


def _print_compact_size(root: Path, build_res: BuildResult) -> None:
    try:
        report = analyze_elf_size(root, build_res.elf_path, top_n=0)
    except Exception:
        return
    if not report.regions:
        return
    used_map = {r.name: r.used_bytes for r in report.regions}
    deltas = update_size_history(build_res.build_dir, used_map)
    for r in report.regions:
        if r.used_bytes == 0 and r.name not in ("FLASH", "RAM"):
            continue
        delta_s = ""
        if r.name in deltas:
            d = deltas[r.name]
            sign = "+" if d >= 0 else ""
            delta_s = f" ({sign}{d:,} B)"
        bar = _usage_bar(r.percent, width=14) if r.total_bytes > 0 else "[dim]N/A[/dim]"
        console.print(f"  {r.name:<8} {bar}  {r.used_bytes:,} / {r.total_bytes:,} B{delta_s}")


@app.command()
def build(
    preset: Optional[str] = typer.Option(None, "--preset", "-p", help="CMake preset (e.g. Debug, Release)."),
    release: bool = typer.Option(False, "--release", "-r", help="Shorthand for `--preset Release`."),
    clean: bool = typer.Option(False, "--clean", "-c", help="Remove build preset directory before configuring."),
    gen_first: bool = typer.Option(False, "--gen", "-g", help="Force running `stm32 gen` before building."),
    no_gen: bool = typer.Option(False, "--no-gen", help="Skip automatic regeneration check before building."),
    jobs: Optional[int] = typer.Option(None, "--jobs", "-j", help="Parallel build jobs."),
    offline: bool = typer.Option(False, "--offline", help="Use cached metadata and packs only."),
    project_dir: Optional[Path] = typer.Option(None, "--dir", "-C", help="Project directory."),
) -> None:
    """Configure and build firmware with CMake + Ninja."""
    root = (project_dir or find_project_root()).resolve()
    chosen_preset = "Release" if release else preset
    try:
        res = run_build(root, preset=chosen_preset, clean=clean, jobs=jobs, run_gen=gen_first, no_gen=no_gen, offline=offline)
    except Exception as exc:
        _fail(_format_config_error(exc))

    console.print(f"[green]Build succeeded[/green] ({res.preset}): {res.elf_path}")
    if res.bin_path:
        console.print(f"  BIN: {res.bin_path}")
    if res.hex_path:
        console.print(f"  HEX: {res.hex_path}")
    _print_compact_size(root, res)


@app.command()
def clean(
    preset: Optional[str] = typer.Option(None, "--preset", "-p", help="Only clean a specific build preset."),
    generated: bool = typer.Option(False, "--generated", help="Also remove generated/ directory."),
    project_dir: Optional[Path] = typer.Option(None, "--dir", "-C", help="Project directory."),
) -> None:
    """Remove build artifacts (and optionally generated/ files)."""
    root = (project_dir or find_project_root()).resolve()
    removed = clean_project(root, preset=preset, include_generated=generated)
    if not removed:
        console.print("Nothing to clean.")
        return
    for p in removed:
        console.print(f"  - {p}")


@app.command()
def run(
    preset: Optional[str] = typer.Option(None, "--preset", "-p", help="CMake preset (e.g. Debug, Release)."),
    release: bool = typer.Option(False, "--release", "-r", help="Shorthand for `--preset Release`."),
    clean_first: bool = typer.Option(False, "--clean", "-c", help="Clean build preset before compiling."),
    no_gen: bool = typer.Option(False, "--no-gen", help="Skip automatic regeneration check before building."),
    jobs: Optional[int] = typer.Option(None, "--jobs", "-j", help="Parallel build jobs."),
    backend: Optional[str] = typer.Option(None, "--backend", "-b", help="auto, probe-rs, openocd, pyocd, dfu, uart."),
    probe: Optional[str] = typer.Option(None, "--probe", help="auto, cmsis-dap, stlink, jlink."),
    probe_id: Optional[str] = typer.Option(None, "--probe-id", help="Probe serial number / selector."),
    chip: Optional[str] = typer.Option(None, "--chip", help="Target MCU (overrides stm32.toml)."),
    speed_khz: Optional[int] = typer.Option(None, "--speed", help="SWD clock in kHz."),
    verify: bool = typer.Option(False, "--verify", "-v", help="Verify flash after writing."),
    connect_under_reset: bool = typer.Option(False, "--connect-under-reset", help="Assert reset while attaching SWD probe."),
    rtt: bool = typer.Option(False, "--rtt", help="Use `probe-rs run` for flash + RTT log streaming."),
    no_monitor: bool = typer.Option(False, "--no-monitor", help="Skip opening serial monitor after flashing."),
    port: Optional[str] = typer.Option(None, "--port", help="Serial port for monitor or UART ISP."),
    baud: Optional[int] = typer.Option(None, "--baud", help="Serial baud rate."),
    timestamp: bool = typer.Option(False, "--timestamp", "-t", help="Prefix monitor lines with timestamps."),
    log_file: Optional[Path] = typer.Option(None, "--log", help="Append monitor output to a log file."),
    decode: bool = typer.Option(False, "--decode", help="Annotate 0x08xxxxxx Flash addresses via addr2line."),
    offline: bool = typer.Option(False, "--offline", help="Use cached metadata and packs only."),
    project_dir: Optional[Path] = typer.Option(None, "--dir", "-C", help="Project directory."),
) -> None:
    """Build, flash, and monitor firmware in one command (use --rtt for probe-rs RTT)."""
    root, cfg = _project_context(project_dir)
    chosen_preset = "Release" if release else preset
    effective_preset = chosen_preset or (cfg.build.preset if cfg else "Debug")
    try:
        build_res = run_build(root, preset=effective_preset, clean=clean_first, jobs=jobs, no_gen=no_gen, offline=offline)
    except Exception as exc:
        _fail(_format_config_error(exc))
    console.print(f"[green]Build succeeded[/green] ({build_res.preset}): {build_res.elf_path}")
    _print_compact_size(root, build_res)

    eff_chip = chip or (cfg.project.mcu if cfg else None)
    eff_speed = speed_khz or (cfg.flash.speed_khz if cfg else 4000)
    eff_probe_id = probe_id or (cfg.flash.probe_id if cfg else None)

    if rtt:
        if not eff_chip:
            _fail("`--chip <MCU>` (or stm32.toml) is required for `stm32 run --rtt`.")
            raise AssertionError("unreachable")
        try:
            argv = build_rtt_run_argv(
                build_res.elf_path,
                mcu=eff_chip,
                speed_khz=eff_speed,
                connect_under_reset=connect_under_reset,
                probe_id=eff_probe_id,
            )
            run_rtt_session(argv)
        except Exception as exc:
            _fail(str(exc))
        return

    eff_backend = backend or (cfg.flash.backend if cfg else "auto")
    eff_probe = probe or (cfg.flash.probe if cfg else "auto")
    eff_addr = cfg.flash.address if cfg else 0x08000000
    eff_flash_port = port or (cfg.flash.port if cfg else None)
    eff_flash_baud = baud or (cfg.flash.baud if cfg else 115200)
    try:
        used_backend, _ = run_flash(
            artifact=build_res.elf_path,
            backend=eff_backend,
            probe=eff_probe,
            mcu=eff_chip,
            speed_khz=eff_speed,
            address=eff_addr,
            verify=verify,
            connect_under_reset=connect_under_reset,
            probe_id=eff_probe_id,
            port=eff_flash_port,
            baud=eff_flash_baud,
        )
        console.print(f"[green]Flashed[/green] {build_res.elf_path.name} via [bold]{used_backend}[/bold]")
    except Exception as exc:
        _fail(str(exc))

    if not no_monitor:
        mon_port = port or (cfg.monitor.port if cfg else "auto")
        mon_baud = baud or (cfg.monitor.baud if cfg else 115200)
        mon_ts = timestamp or (cfg.monitor.timestamp if cfg else False)
        try:
            run_monitor(
                port=mon_port,
                baud=mon_baud,
                timestamp=mon_ts,
                log_file=log_file,
                decode_elf=build_res.elf_path if decode else None,
                on_status=console.print,
            )
        except Exception as exc:
            _fail(str(exc))


@app.command()
def size(
    preset: Optional[str] = typer.Option(None, "--preset", "-p", help="CMake preset (Debug/Release)."),
    release: bool = typer.Option(False, "--release", "-r", help="Shorthand for `--preset Release`."),
    elf: Optional[Path] = typer.Option(None, "--elf", help="Explicit path to .elf file."),
    top: int = typer.Option(10, "--top", "-t", help="Show top N largest symbols (0 to hide)."),
    by_file: bool = typer.Option(False, "--by-file", help="Aggregate sizes by object file from .map."),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
    project_dir: Optional[Path] = typer.Option(None, "--dir", "-C", help="Project directory."),
) -> None:
    """Show Flash/RAM memory usage bars and top symbol sizes."""
    root, cfg = _project_context(project_dir)
    effective_preset = "Release" if release else (preset or (cfg.build.preset if cfg else "Debug"))
    try:
        elf_path = find_elf_artifact(root, effective_preset, explicit_elf=elf)
        report = analyze_elf_size(root, elf_path, top_n=top, by_file=by_file)
    except Exception as exc:
        _fail(str(exc))

    if json_output:
        payload = {
            "elf_path": str(report.elf_path),
            "regions": [
                {
                    "name": r.name,
                    "kind": r.kind,
                    "origin": r.origin,
                    "used_bytes": r.used_bytes,
                    "total_bytes": r.total_bytes,
                    "free_bytes": r.free_bytes,
                    "percent": round(r.percent, 2),
                }
                for r in report.regions
            ],
            "top_symbols": [
                {"name": sym.name, "size": sym.size, "type": sym.sym_type}
                for sym in report.top_symbols
            ],
            "object_totals": [{"object": obj, "size": sz} for obj, sz in report.object_totals],
        }
        print(json.dumps(payload, indent=2))
        return

    mem_table = Table(title=f"Memory Usage: {report.elf_path.name}")
    mem_table.add_column("Region", style="bold")
    mem_table.add_column("Kind")
    mem_table.add_column("Origin")
    mem_table.add_column("Used", justify="right")
    mem_table.add_column("Total", justify="right")
    mem_table.add_column("Free", justify="right")
    mem_table.add_column("Usage")

    for r in report.regions:
        mem_table.add_row(
            r.name,
            r.kind.upper(),
            f"0x{r.origin:08X}",
            f"{r.used_bytes:,} B",
            f"{r.total_bytes:,} B" if r.total_bytes > 0 else "N/A",
            f"{r.free_bytes:,} B" if r.total_bytes > 0 else "N/A",
            _usage_bar(r.percent) if r.total_bytes > 0 else "[dim]N/A[/dim]",
        )
    if report.regions:
        console.print(mem_table)
    else:
        console.print("[yellow]Warning:[/yellow] No linker script or stm32.toml found; skipping memory region table.")

    if report.top_symbols:
        sym_table = Table(title=f"Top {len(report.top_symbols)} Symbols")
        sym_table.add_column("Size", justify="right", style="cyan")
        sym_table.add_column("Type")
        sym_table.add_column("Symbol")
        for sym in report.top_symbols:
            sym_table.add_row(f"{sym.size:,} B", sym.sym_type, sym.name)
        console.print(sym_table)

    if report.object_totals:
        obj_table = Table(title="Largest Object Contributions (.map)")
        obj_table.add_column("Size", justify="right", style="cyan")
        obj_table.add_column("Object")
        for obj, sz in report.object_totals:
            obj_table.add_row(f"{sz:,} B", obj)
        console.print(obj_table)


@app.command()
def flash(
    file: Optional[Path] = typer.Option(None, "--file", help="Explicit .elf or .bin firmware path."),
    preset: Optional[str] = typer.Option(None, "--preset", "-p", help="CMake preset (Debug/Release)."),
    release: bool = typer.Option(False, "--release", "-r", help="Shorthand for `--preset Release`."),
    build_first: bool = typer.Option(False, "--build", "-B", help="Build before flashing."),
    backend: Optional[str] = typer.Option(None, "--backend", "-b", help="auto, probe-rs, openocd, pyocd, dfu, uart."),
    probe: Optional[str] = typer.Option(None, "--probe", help="auto, cmsis-dap, stlink, jlink."),
    probe_id: Optional[str] = typer.Option(None, "--probe-id", help="Probe serial number / selector."),
    chip: Optional[str] = typer.Option(None, "--chip", help="Target MCU (overrides stm32.toml)."),
    speed_khz: Optional[int] = typer.Option(None, "--speed", help="SWD clock in kHz."),
    address: Optional[str] = typer.Option(None, "--address", help="Flash start address (hex or int)."),
    verify: bool = typer.Option(False, "--verify", "-v", help="Verify flash after writing."),
    connect_under_reset: bool = typer.Option(
        False, "--connect-under-reset", help="Assert reset while attaching SWD probe (probe-rs/pyocd/openocd)."
    ),
    port: Optional[str] = typer.Option(None, "--port", help="Serial port for UART ISP (`-b uart`)."),
    baud: Optional[int] = typer.Option(None, "--baud", help="UART ISP baud rate."),
    dtr_rts_reset: bool = typer.Option(False, "--dtr-rts", help="Toggle DTR/RTS to enter UART bootloader."),
    monitor_after: bool = typer.Option(False, "--monitor", "-m", help="Open serial monitor after flashing."),
    project_dir: Optional[Path] = typer.Option(None, "--dir", "-C", help="Project directory."),
) -> None:
    """Flash firmware to STM32 via SWD (probe-rs/openocd/pyocd), USB DFU, or UART ISP."""
    root, cfg = _project_context(project_dir)
    effective_preset = "Release" if release else (preset or (cfg.build.preset if cfg else "Debug"))

    if build_first:
        try:
            res = run_build(root, preset=effective_preset)
            artifact = res.elf_path
        except Exception as exc:
            _fail(str(exc))
    else:
        try:
            artifact = find_elf_artifact(root, effective_preset, explicit_elf=file)
        except Exception as exc:
            _fail(str(exc))

    eff_backend = backend or (cfg.flash.backend if cfg else "auto")
    eff_probe = probe or (cfg.flash.probe if cfg else "auto")
    eff_probe_id = probe_id or (cfg.flash.probe_id if cfg else None)
    eff_chip = chip or (cfg.project.mcu if cfg else None)
    eff_speed = speed_khz or (cfg.flash.speed_khz if cfg else 4000)
    eff_addr = int(address, 0) if address else (cfg.flash.address if cfg else 0x08000000)
    eff_port = port or (cfg.flash.port if cfg else None)
    eff_baud = baud or (cfg.flash.baud if cfg else 115200)

    try:
        if eff_backend == "uart":
            with Progress(
                TextColumn("[progress.description]{task.description}"),
                BarColumn(),
                DownloadColumn(),
                TransferSpeedColumn(),
                console=console,
            ) as progress:
                task_id = progress.add_task("UART ISP Flashing", total=None)

                def _cb(done: int, total: int) -> None:
                    progress.update(task_id, total=total, completed=done)

                used_backend, bl_info = run_flash(
                    artifact=artifact,
                    backend=eff_backend,
                    probe=eff_probe,
                    mcu=eff_chip,
                    speed_khz=eff_speed,
                    address=eff_addr,
                    verify=verify,
                    port=eff_port,
                    baud=eff_baud,
                    dtr_rts_reset=dtr_rts_reset,
                    progress_cb=_cb,
                )
            if bl_info:
                console.print(
                    f"[green]UART ISP complete[/green] (chip ID 0x{bl_info.chip_id:04X}, "
                    f"bootloader v{bl_info.version >> 4}.{bl_info.version & 0xF})"
                )
        else:
            used_backend, _ = run_flash(
                artifact=artifact,
                backend=eff_backend,
                probe=eff_probe,
                mcu=eff_chip,
                speed_khz=eff_speed,
                address=eff_addr,
                verify=verify,
                connect_under_reset=connect_under_reset,
                probe_id=eff_probe_id,
                port=eff_port,
                baud=eff_baud,
            )
            console.print(f"[green]Flashed[/green] {artifact.name} via [bold]{used_backend}[/bold]")
    except Exception as exc:
        _fail(str(exc))

    if monitor_after:
        mon_port = port or (cfg.monitor.port if cfg else "auto")
        mon_baud = cfg.monitor.baud if cfg else 115200
        mon_ts = cfg.monitor.timestamp if cfg else False
        try:
            run_monitor(port=mon_port, baud=mon_baud, timestamp=mon_ts, on_status=console.print)
        except Exception as exc:
            _fail(str(exc))


@app.command()
def reset(
    backend: Optional[str] = typer.Option(None, "--backend", "-b"),
    probe: Optional[str] = typer.Option(None, "--probe"),
    probe_id: Optional[str] = typer.Option(None, "--probe-id", help="Probe serial number / selector."),
    chip: Optional[str] = typer.Option(None, "--chip"),
    project_dir: Optional[Path] = typer.Option(None, "--dir", "-C"),
) -> None:
    """Reset the connected STM32 MCU."""
    _, cfg = _project_context(project_dir)
    try:
        used = run_reset(
            backend=backend or (cfg.flash.backend if cfg else "auto"),
            probe=probe or (cfg.flash.probe if cfg else "auto"),
            probe_id=probe_id or (cfg.flash.probe_id if cfg else None),
            mcu=chip or (cfg.project.mcu if cfg else None),
        )
        console.print(f"[green]Reset target[/green] via {used}")
    except Exception as exc:
        _fail(str(exc))


@app.command()
def erase(
    backend: Optional[str] = typer.Option(None, "--backend", "-b"),
    probe: Optional[str] = typer.Option(None, "--probe"),
    probe_id: Optional[str] = typer.Option(None, "--probe-id", help="Probe serial number / selector."),
    chip: Optional[str] = typer.Option(None, "--chip"),
    project_dir: Optional[Path] = typer.Option(None, "--dir", "-C"),
) -> None:
    """Mass-erase flash on the connected STM32 MCU."""
    _, cfg = _project_context(project_dir)
    try:
        used = run_erase(
            backend=backend or (cfg.flash.backend if cfg else "auto"),
            probe=probe or (cfg.flash.probe if cfg else "auto"),
            probe_id=probe_id or (cfg.flash.probe_id if cfg else None),
            mcu=chip or (cfg.project.mcu if cfg else None),
        )
        console.print(f"[green]Erased flash[/green] via {used}")
    except Exception as exc:
        _fail(str(exc))


@app.command()
def monitor(
    port: Optional[str] = typer.Option(None, "--port", help="Serial device (e.g. /dev/ttyACM0, COM3, auto)."),
    baud: Optional[int] = typer.Option(None, "--baud", "-b", help="Baud rate."),
    timestamp: bool = typer.Option(False, "--timestamp", "-t", help="Prefix lines with timestamps."),
    hex_mode: bool = typer.Option(False, "--hex", help="Print raw bytes as hex."),
    no_reconnect: bool = typer.Option(False, "--no-reconnect", help="Exit on disconnect instead of reconnecting."),
    log_file: Optional[Path] = typer.Option(None, "--log", help="Append monitor output to a log file."),
    decode: bool = typer.Option(False, "--decode", help="Annotate 0x08xxxxxx Flash addresses via addr2line."),
    rtt: bool = typer.Option(False, "--rtt", help="Attach via `probe-rs attach` for SWD RTT logs."),
    preset: Optional[str] = typer.Option(None, "--preset", "-p", help="CMake preset for RTT/decode ELF lookup."),
    release: bool = typer.Option(False, "--release", "-r", help="Shorthand for `--preset Release`."),
    elf: Optional[Path] = typer.Option(None, "--elf", help="Explicit path to .elf for --rtt or decoding."),
    probe_id: Optional[str] = typer.Option(None, "--probe-id", help="Probe serial number / selector (for --rtt)."),
    chip: Optional[str] = typer.Option(None, "--chip", help="Target MCU (for --rtt)."),
    speed_khz: Optional[int] = typer.Option(None, "--speed", help="SWD clock in kHz (for --rtt)."),
    project_dir: Optional[Path] = typer.Option(None, "--dir", "-C"),
) -> None:
    """Open interactive serial monitor (or probe-rs RTT with --rtt)."""
    root, cfg = _project_context(project_dir)
    if rtt:
        effective_preset = "Release" if release else (preset or (cfg.build.preset if cfg else "Debug"))
        eff_chip = chip or (cfg.project.mcu if cfg else None)
        if not eff_chip:
            _fail("`--chip <MCU>` (or stm32.toml) is required for `stm32 monitor --rtt`.")
            raise AssertionError("unreachable")
        try:
            elf_path = find_elf_artifact(root, effective_preset, explicit_elf=elf)
            argv = build_rtt_attach_argv(
                elf_path=elf_path,
                mcu=eff_chip,
                speed_khz=speed_khz or (cfg.flash.speed_khz if cfg else 4000),
                probe_id=probe_id or (cfg.flash.probe_id if cfg else None),
            )
            run_rtt_session(argv)
        except Exception as exc:
            _fail(str(exc))
        return
    eff_port = port or (cfg.monitor.port if cfg else "auto")
    eff_baud = baud or (cfg.monitor.baud if cfg else 115200)
    eff_ts = timestamp or (cfg.monitor.timestamp if cfg else False)
    decode_elf: Path | None = None
    if decode:
        effective_preset = "Release" if release else (preset or (cfg.build.preset if cfg else "Debug"))
        try:
            decode_elf = find_elf_artifact(root, effective_preset, explicit_elf=elf)
        except Exception as exc:
            _fail(str(exc))
    try:
        run_monitor(
            port=eff_port,
            baud=eff_baud,
            timestamp=eff_ts,
            hex_mode=hex_mode,
            reconnect=not no_reconnect,
            log_file=log_file,
            decode_elf=decode_elf,
            on_status=console.print,
        )
    except Exception as exc:
        _fail(str(exc))


@app.command()
def debug(
    preset: Optional[str] = typer.Option(None, "--preset", "-p"),
    release: bool = typer.Option(False, "--release", "-r", help="Shorthand for `--preset Release`."),
    elf: Optional[Path] = typer.Option(None, "--elf"),
    backend: Optional[str] = typer.Option(None, "--backend", "-b"),
    probe: Optional[str] = typer.Option(None, "--probe"),
    probe_id: Optional[str] = typer.Option(None, "--probe-id", help="Probe serial number / selector."),
    chip: Optional[str] = typer.Option(None, "--chip"),
    port: int = typer.Option(3333, "--port", help="GDB server TCP port."),
    no_gdb: bool = typer.Option(False, "--no-gdb", help="Only launch GDB server without attaching arm-none-eabi-gdb."),
    project_dir: Optional[Path] = typer.Option(None, "--dir", "-C"),
) -> None:
    """Launch a GDB server and attach arm-none-eabi-gdb."""
    root, cfg = _project_context(project_dir)
    effective_preset = "Release" if release else (preset or (cfg.build.preset if cfg else "Debug"))
    try:
        elf_path = find_elf_artifact(root, effective_preset, explicit_elf=elf)
        run_debug_session(
            elf_path=elf_path,
            backend=backend or (cfg.flash.backend if cfg else "auto"),
            probe=probe or (cfg.flash.probe if cfg else "auto"),
            probe_id=probe_id or (cfg.flash.probe_id if cfg else None),
            mcu=chip or (cfg.project.mcu if cfg else None),
            port=port,
            no_gdb=no_gdb,
        )
    except Exception as exc:
        _fail(str(exc))


@chip_app.command("info")
def chip_info(
    mcu: Optional[str] = typer.Argument(None, help="MCU name (defaults to stm32.toml project.mcu)."),
    refresh: bool = typer.Option(False, "--refresh", help="Refresh cached metadata."),
    offline: bool = typer.Option(False, "--offline", help="Use cached metadata only."),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
    project_dir: Optional[Path] = typer.Option(None, "--dir", "-C", help="Project directory."),
) -> None:
    """Display chip core, memory regions, and peripheral summary."""
    target_mcu = _resolve_mcu_arg(mcu, project_dir)
    try:
        if json_output:
            info = get_chip_info(target_mcu, refresh=refresh, offline=offline)
        else:
            with console.status(f"Fetching chip metadata for {target_mcu}..."):
                info = get_chip_info(target_mcu, refresh=refresh, offline=offline)
    except Exception as exc:
        _fail(str(exc))

    if json_output:
        payload = {
            "name": info.name,
            "family": info.family,
            "series": info.series,
            "line": info.line,
            "core": info.core_name,
            "gcc_cpu_flags": info.gcc_cpu_flags,
            "packages": info.packages,
            "memory_regions": [
                {"name": m.name, "kind": m.kind, "origin": m.address, "size": m.size}
                for m in info.memory_regions
            ],
            "peripherals": sorted(info.peripherals.keys()),
        }
        print(json.dumps(payload, indent=2))
        return

    console.print(f"[bold]{info.name}[/bold] | Family: {info.family} | Line: {info.line} | Core: {info.core_name}")
    console.print(f"GCC flags: [cyan]{' '.join(info.gcc_cpu_flags)}[/cyan]")
    if info.packages:
        console.print(f"Packages: {', '.join(info.packages)}")

    mem_table = Table(title="Memory Regions")
    mem_table.add_column("Name", style="bold")
    mem_table.add_column("Kind")
    mem_table.add_column("Origin")
    mem_table.add_column("Size", justify="right")
    for m in info.memory_regions:
        mem_table.add_row(m.name, m.kind.upper(), f"0x{m.address:08X}", f"{m.size // 1024} KB ({m.size:,} B)")
    console.print(mem_table)
    console.print(f"Peripherals ({len(info.peripherals)}): {', '.join(sorted(info.peripherals.keys()))}")


@chip_app.command("pins")
def chip_pins(
    arg1: str = typer.Argument(..., help="<PERIPH> (inside project) or <MCU>."),
    arg2: Optional[str] = typer.Argument(None, help="<PERIPH> when <MCU> is passed explicitly."),
    offline: bool = typer.Option(False, "--offline", help="Use cached metadata only."),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
    project_dir: Optional[Path] = typer.Option(None, "--dir", "-C", help="Project directory."),
) -> None:
    """List pin mux & alternate-function options for a peripheral."""
    if arg2 is None:
        mcu = _resolve_mcu_arg(None, project_dir)
        periph = arg1
    else:
        mcu, periph = arg1, arg2
    try:
        info = get_chip_info(mcu, offline=offline)
        p = info.get_peripheral(periph)
    except Exception as exc:
        _fail(str(exc))

    rows = sorted(p.pins, key=lambda o: (o.signal, o.pin))
    if json_output:
        print(
            json.dumps(
                {
                    "mcu": info.name,
                    "peripheral": p.name,
                    "pins": [{"signal": o.signal, "pin": o.pin, "af": o.af} for o in rows],
                },
                indent=2,
            )
        )
        return

    table = Table(title=f"{info.name} — {p.name} Pin Mux")
    table.add_column("Signal", style="bold")
    table.add_column("Pin", style="cyan")
    table.add_column("AF")
    for opt in rows:
        table.add_row(opt.signal, opt.pin, f"AF{opt.af}" if opt.af is not None else "-")
    console.print(table)


@chip_app.command("pin")
def chip_pin(
    arg1: str = typer.Argument(..., help="<PIN> (inside project) or <MCU>."),
    arg2: Optional[str] = typer.Argument(None, help="<PIN> when <MCU> is passed explicitly."),
    offline: bool = typer.Option(False, "--offline", help="Use cached metadata only."),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
    project_dir: Optional[Path] = typer.Option(None, "--dir", "-C", help="Project directory."),
) -> None:
    """Reverse-lookup peripherals and AF numbers supported by a pin."""
    if arg2 is None:
        mcu = _resolve_mcu_arg(None, project_dir)
        pin = arg1
    else:
        mcu, pin = arg1, arg2
    try:
        info = get_chip_info(mcu, offline=offline)
        matches = info.find_pin_functions(pin)
    except Exception as exc:
        _fail(str(exc))

    pin_up = pin.strip().upper()
    if json_output:
        print(
            json.dumps(
                {
                    "mcu": info.name,
                    "pin": pin_up,
                    "functions": [{"peripheral": pname, "signal": sig, "af": af} for pname, sig, af in matches],
                },
                indent=2,
            )
        )
        return

    if not matches:
        console.print(f"No alternate functions found for {pin_up} on {info.name}.")
        return
    table = Table(title=f"{info.name} — {pin_up} Alternate Functions")
    table.add_column("Peripheral", style="bold")
    table.add_column("Signal")
    table.add_column("AF", style="cyan")
    for pname, sig, af in matches:
        table.add_row(pname, sig, f"AF{af}" if af is not None else "-")
    console.print(table)


@chip_app.command("search")
def chip_search(
    query: str = typer.Argument(..., help="Substring to match (e.g. H723, F407, G431)."),
    refresh: bool = typer.Option(False, "--refresh", help="Refresh chip index."),
    offline: bool = typer.Option(False, "--offline", help="Use cached index only."),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Search supported STM32 chip IDs."""
    try:
        if json_output:
            matches = search_chips(query, refresh=refresh, offline=offline)
        else:
            with console.status(f"Searching chips for '{query}'..."):
                matches = search_chips(query, refresh=refresh, offline=offline)
    except Exception as exc:
        _fail(str(exc))

    if json_output:
        print(json.dumps({"query": query, "matches": matches}, indent=2))
        return

    if not matches:
        console.print(f"No chips matching '{query}'.")
        return
    for item in matches[:80]:
        console.print(item)
    if len(matches) > 80:
        console.print(f"[dim]... and {len(matches) - 80} more[/dim]")


@board_app.command("list")
def board_list(
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """List built-in STM32 development board presets."""
    presets = list_board_presets()
    if json_output:
        print(
            json.dumps(
                [
                    {
                        "id": b.id,
                        "mcu": b.mcu,
                        "clock_source": b.clock_source,
                        "hse_hz": b.hse_hz,
                        "sysclk_hz": b.sysclk_hz,
                        "led_pin": b.led_pin,
                        "console_uart": b.console_uart,
                        "console_tx": b.console_tx,
                        "console_rx": b.console_rx,
                        "description": b.description,
                    }
                    for b in presets
                ],
                indent=2,
            )
        )
        return

    table = Table(title="Built-in Board Presets")
    table.add_column("ID", style="bold cyan")
    table.add_column("MCU")
    table.add_column("Clock")
    table.add_column("LED / Console")
    for b in presets:
        clk_s = f"HSE {b.hse_hz // 1_000_000} MHz" if b.clock_source == "hse" and b.hse_hz else b.clock_source.upper()
        table.add_row(b.id, b.mcu, clk_s, f"{b.led_pin} / {b.console_uart} ({b.console_tx},{b.console_rx})")
    console.print(table)


@pack_app.command("list")
def pack_list() -> None:
    """List locally cached HAL/CMSIS packs."""
    packs = list_cached_packs()
    if not packs:
        console.print("No packs cached yet. Run `stm32 pack fetch <series>` or `stm32 gen`.")
        return
    table = Table(title="Cached ST Packs")
    table.add_column("Repo", style="bold")
    table.add_column("Version", style="cyan")
    table.add_column("Path")
    for repo, ver, path in packs:
        table.add_row(repo, ver, str(path))
    console.print(table)


@pack_app.command("fetch")
def pack_fetch(
    series: str = typer.Argument(..., help="STM32 series (e.g. h7, f4, g4, f1)."),
    hal_version: Optional[str] = typer.Option(None, "--hal-version", help="Specific stm32<series>xx-hal-driver tag."),
    cmsis_device_version: Optional[str] = typer.Option(
        None, "--cmsis-device-version", help="Specific cmsis-device-<series> tag."
    ),
    cmsis_version: Optional[str] = typer.Option(None, "--cmsis-version", help="Specific cmsis-core tag."),
    refresh: bool = typer.Option(False, "--refresh", help="Force re-download."),
) -> None:
    """Download and cache modular CMSIS + HAL packs for a series."""
    try:
        with console.status(f"Fetching ST packs for STM32{series.upper()}..."):
            packs = ensure_series_packs(
                series.lower(),
                hal_version=hal_version,
                cmsis_version=cmsis_version,
                cmsis_device_version=cmsis_device_version,
                refresh=refresh,
            )
    except Exception as exc:
        _fail(str(exc))
    console.print(f"[green]Cached packs for STM32{packs.series.upper()}[/green]:")
    console.print(f"  cmsis-core: {packs.cmsis_core_version}")
    console.print(f"  cmsis-device-{packs.series}: {packs.cmsis_device_version}")
    console.print(f"  stm32{packs.series}xx-hal-driver: {packs.hal_driver_version}")


@pack_app.command("lock")
def pack_lock(
    project_dir: Optional[Path] = typer.Option(None, "--dir", "-C", help="Project directory."),
    refresh: bool = typer.Option(False, "--refresh", help="Re-resolve and update stm32.lock."),
    offline: bool = typer.Option(False, "--offline", help="Use cached metadata and packs only."),
) -> None:
    """Resolve and write stm32.lock for reproducible HAL/CMSIS pack versions."""
    root = (project_dir or find_project_root()).resolve()
    toml_path = root / "stm32.toml"
    if not toml_path.is_file():
        _fail(f"Missing stm32.toml in {root}")
    try:
        cfg = load_config(toml_path)
        info = get_chip_info(cfg.project.mcu, offline=offline)
        lock = None if refresh else load_pack_lock(root)
        if lock is not None and lock.series != info.series:
            lock = None
        with console.status(f"Resolving pack lock for STM32{info.series.upper()}..."):
            packs = ensure_series_packs(
                info.series,
                hal_version=cfg.project.hal_version or (lock.hal_driver if lock else None),
                cmsis_version=cfg.project.cmsis_version or (lock.cmsis_core if lock else None),
                cmsis_device_version=cfg.project.cmsis_device_version or (lock.cmsis_device if lock else None),
                refresh=refresh,
                offline=offline,
            )
        lock_path, updated = write_pack_lock(root, packs)
    except Exception as exc:
        _fail(_format_config_error(exc))
    verb = "Updated" if updated else "Already up to date"
    console.print(f"[green]{verb}[/green] {lock_path.name} (STM32{packs.series.upper()}):")
    console.print(f"  cmsis-core: {packs.cmsis_core_version}")
    console.print(f"  cmsis-device-{packs.series}: {packs.cmsis_device_version}")
    console.print(f"  stm32{packs.series}xx-hal-driver: {packs.hal_driver_version}")


@pack_app.command("clean")
def pack_clean(
    repo: Optional[str] = typer.Option(None, "--repo", help="Only remove a specific repo directory."),
) -> None:
    """Remove cached HAL/CMSIS packs."""
    count = clean_cached_packs(repo=repo)
    console.print(f"Removed {count} cached pack repo(s).")


@probe_app.command("list")
def probe_list(
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """List connected SWD probes, DFU devices, and serial ports."""
    summary = list_probes()
    if json_output:
        print(
            json.dumps(
                {
                    "swd_probes": summary.swd_probes,
                    "dfu_devices": summary.dfu_devices,
                    "serial_ports": [{"device": d, "description": desc} for d, desc in summary.serial_ports],
                },
                indent=2,
            )
        )
        return
    console.print("[bold]SWD Probes:[/bold]")
    if summary.swd_probes:
        for line in summary.swd_probes:
            console.print(f"  {line}", markup=False)
    else:
        console.print("  [dim]None detected (or probe-rs/pyocd not installed)[/dim]")

    console.print("[bold]DFU Devices:[/bold]")
    if summary.dfu_devices:
        for line in summary.dfu_devices:
            console.print(f"  {line}", markup=False)
    else:
        console.print("  [dim]None detected[/dim]")

    console.print("[bold]Serial Ports:[/bold]")
    if summary.serial_ports:
        for dev, desc in summary.serial_ports:
            console.print(f"  {dev} — {desc}", markup=False)
    else:
        console.print("  [dim]None detected[/dim]")
