"""CMake/Ninja build orchestration for stm32cube_cli and existing STM32 CMake projects."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from stm32cube_cli.config import load_config
from stm32cube_cli.generator import generate_project, needs_regeneration


@dataclass(frozen=True)
class BuildResult:
    project_root: Path
    preset: str
    build_dir: Path
    elf_path: Path
    bin_path: Path | None
    hex_path: Path | None
    map_path: Path | None


def _resolve_preset_binary_dir(project_root: Path, preset: str) -> Path:
    presets_file = project_root / "CMakePresets.json"
    if presets_file.is_file():
        try:
            data = json.loads(presets_file.read_text(encoding="utf-8"))
            by_name = {p["name"]: p for p in data.get("configurePresets", []) if "name" in p}
            cur = by_name.get(preset)
            while cur is not None:
                bdir = cur.get("binaryDir")
                if bdir:
                    resolved = bdir.replace("${sourceDir}", str(project_root)).replace("${presetName}", preset)
                    return Path(resolved)
                parent = cur.get("inherits")
                cur = by_name.get(parent) if isinstance(parent, str) else None
        except Exception:
            pass
    return project_root / "build" / preset


def find_elf_artifact(
    project_root: Path,
    preset: str = "Debug",
    explicit_elf: Path | None = None,
    preferred_name: str | None = None,
) -> Path:
    """Locate the built .elf artifact for a project."""
    if explicit_elf is not None:
        if not explicit_elf.is_file():
            raise FileNotFoundError(f"ELF file not found: {explicit_elf}")
        return explicit_elf

    if preferred_name is None:
        toml_path = project_root / "stm32.toml"
        if toml_path.is_file():
            try:
                preferred_name = load_config(toml_path).project.name
            except Exception:
                preferred_name = None

    bdir = _resolve_preset_binary_dir(project_root, preset)
    preset_fallback = project_root / "build" / preset
    search_dirs: list[Path] = [bdir]
    if preset_fallback != bdir:
        search_dirs.append(preset_fallback)
    # Check flat build/ only (never recurse across other presets like Debug vs Release)
    flat_build = project_root / "build"
    if flat_build not in search_dirs:
        search_dirs.append(flat_build)

    for directory in search_dirs:
        if directory.is_dir():
            # Exclude CMakeFiles compiler test artifacts
            elfs = [
                p for p in directory.glob("*.elf") if "CMakeFiles" not in p.parts
            ]
            if not elfs:
                continue
            if preferred_name:
                preferred = directory / f"{preferred_name}.elf"
                if preferred in elfs:
                    return preferred
            elfs.sort(key=lambda p: (-p.stat().st_mtime, p.name))
            return elfs[0]

    raise FileNotFoundError(
        f"No .elf artifact found for preset '{preset}' in {bdir}. Run `stm32 build --preset {preset}` first."
    )


def ensure_bin_from_elf(elf_path: Path) -> Path:
    """Ensure a .bin file exists next to elf_path using arm-none-eabi-objcopy."""
    bin_path = elf_path.with_suffix(".bin")
    if bin_path.is_file() and bin_path.stat().st_mtime >= elf_path.stat().st_mtime:
        return bin_path
    objcopy = shutil.which("arm-none-eabi-objcopy")
    if not objcopy:
        raise RuntimeError("arm-none-eabi-objcopy not found on PATH")
    subprocess.run(
        [objcopy, "-O", "binary", str(elf_path), str(bin_path)],
        check=True,
        capture_output=True,
        text=True,
    )
    return bin_path


def _sync_compile_commands(project_root: Path, build_dir: Path) -> None:
    """Mirror build_dir/compile_commands.json to project_root/compile_commands.json."""
    src = build_dir / "compile_commands.json"
    if not src.is_file():
        return
    dst = project_root / "compile_commands.json"
    try:
        if dst.is_symlink() or dst.is_file():
            dst.unlink()
        if os.name != "nt":
            rel = os.path.relpath(src, project_root)
            os.symlink(rel, dst)
        else:
            shutil.copy2(src, dst)
    except OSError:
        try:
            shutil.copy2(src, dst)
        except OSError:
            pass


def clean_project(
    project_root: Path,
    preset: str | None = None,
    include_generated: bool = False,
) -> list[Path]:
    """Remove build outputs (for a preset or entire build/), stale compile_commands.json, and optionally generated/."""
    project_root = project_root.resolve()
    removed: list[Path] = []
    if preset:
        target = _resolve_preset_binary_dir(project_root, preset)
        if target.exists():
            shutil.rmtree(target)
            removed.append(target)
    else:
        build_root = project_root / "build"
        if build_root.exists():
            shutil.rmtree(build_root)
            removed.append(build_root)

    cc_path = project_root / "compile_commands.json"
    if cc_path.is_symlink():
        if not cc_path.exists() or preset is None:
            cc_path.unlink()
            removed.append(cc_path)
    elif preset is None and cc_path.is_file():
        cc_path.unlink()
        removed.append(cc_path)

    if include_generated:
        gen_dir = project_root / "generated"
        if gen_dir.exists():
            shutil.rmtree(gen_dir)
            removed.append(gen_dir)
    return removed


def update_size_history(build_dir: Path, region_used: dict[str, int]) -> dict[str, int]:
    """Compare region usage against previous build in build_dir and persist latest snapshot."""
    hist_path = build_dir / ".stm32_last_size.json"
    prev: dict[str, int] = {}
    if hist_path.is_file():
        try:
            raw = json.loads(hist_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                prev = {str(k): int(v) for k, v in raw.items()}
        except Exception:
            prev = {}
    deltas = {name: used - prev[name] for name, used in region_used.items() if name in prev}
    try:
        hist_path.parent.mkdir(parents=True, exist_ok=True)
        hist_path.write_text(json.dumps(region_used, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass
    return deltas


def run_build(
    project_root: Path,
    preset: str | None = None,
    clean: bool = False,
    jobs: int | None = None,
    run_gen: bool = False,
    no_gen: bool = False,
    offline: bool = False,
) -> BuildResult:
    """Configure (if needed) and build an STM32 CMake project with Ninja."""
    project_root = project_root.resolve()
    toml_path = project_root / "stm32.toml"
    cfg = load_config(toml_path) if toml_path.is_file() else None
    effective_preset = preset or (cfg.build.preset if cfg else "Debug")

    if toml_path.is_file() and (run_gen or (not no_gen and needs_regeneration(project_root))):
        generate_project(project_root, offline=offline)

    has_presets = (project_root / "CMakePresets.json").is_file()
    build_dir = _resolve_preset_binary_dir(project_root, effective_preset)

    if clean and build_dir.exists():
        shutil.rmtree(build_dir)

    if not (build_dir / "build.ninja").is_file():
        if has_presets:
            cfg_cmd = ["cmake", "--preset", effective_preset]
        else:
            cfg_cmd = [
                "cmake",
                "-S",
                str(project_root),
                "-B",
                str(build_dir),
                "-G",
                "Ninja",
                f"-DCMAKE_BUILD_TYPE={effective_preset}",
                "-DCMAKE_EXPORT_COMPILE_COMMANDS=TRUE",
            ]
            tc = project_root / "cmake" / "gcc-arm-none-eabi.cmake"
            if tc.is_file():
                cfg_cmd.append(f"-DCMAKE_TOOLCHAIN_FILE={tc}")
        proc = subprocess.run(cfg_cmd, cwd=project_root, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"CMake configure failed with exit code {proc.returncode}")

    if has_presets:
        build_cmd = ["cmake", "--build", "--preset", effective_preset]
    else:
        build_cmd = ["cmake", "--build", str(build_dir)]

    if jobs is not None:
        build_cmd.extend(["-j", str(jobs)])

    proc = subprocess.run(build_cmd, cwd=project_root, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"CMake build failed with exit code {proc.returncode}")

    elf_path = find_elf_artifact(project_root, effective_preset, preferred_name=cfg.project.name if cfg else None)
    bin_candidate = elf_path.with_suffix(".bin")
    hex_candidate = elf_path.with_suffix(".hex")
    map_candidate = elf_path.with_suffix(".map")

    if not bin_candidate.is_file() and shutil.which("arm-none-eabi-objcopy"):
        bin_candidate = ensure_bin_from_elf(elf_path)

    _sync_compile_commands(project_root, build_dir)

    return BuildResult(
        project_root=project_root,
        preset=effective_preset,
        build_dir=build_dir,
        elf_path=elf_path,
        bin_path=bin_candidate if bin_candidate.is_file() else None,
        hex_path=hex_candidate if hex_candidate.is_file() else None,
        map_path=map_candidate if map_candidate.is_file() else None,
    )
