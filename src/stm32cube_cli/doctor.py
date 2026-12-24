"""Environment diagnostic checks for stm32cube_cli."""

from __future__ import annotations

import re
import shutil
import subprocess
from dataclasses import dataclass


@dataclass(frozen=True)
class ToolCheck:
    name: str
    category: str  # "required" | "recommended" | "optional"
    found: bool
    path: str
    version: str
    hint: str
    healthy: bool = True


_TOOL_SPECS: list[tuple[str, str, list[str], str]] = [
    ("arm-none-eabi-gcc", "required", ["--version"], "Install Arm GNU Toolchain and add bin/ to PATH"),
    ("arm-none-eabi-objcopy", "required", ["--version"], "Bundled with Arm GNU Toolchain"),
    ("arm-none-eabi-size", "required", ["--version"], "Bundled with Arm GNU Toolchain"),
    ("arm-none-eabi-nm", "recommended", ["--version"], "Bundled with Arm GNU Toolchain"),
    ("arm-none-eabi-gdb", "optional", ["--version"], "Needed for `stm32 debug` (or install gdb-multiarch)"),
    ("cmake", "required", ["--version"], "Install CMake >= 3.22"),
    ("ninja", "required", ["--version"], "Install Ninja build system"),
    ("git", "recommended", ["--version"], "Used for resolving latest ST HAL/CMSIS tags"),
    ("clangd", "optional", ["--version"], "IDE LSP code intelligence"),
    ("probe-rs", "recommended", ["--version"], "Recommended SWD flasher/debugger (cargo/installer)"),
    ("openocd", "optional", ["--version"], "Alternative SWD flasher/debugger"),
    ("pyocd", "optional", ["--version"], "Alternative Python SWD flasher (`uv tool install pyocd`)"),
    ("dfu-util", "optional", ["--version"], "Needed for USB DFU flashing (`stm32 flash -b dfu`)"),
]


def _get_version_line(path: str, args: list[str]) -> tuple[bool, str]:
    try:
        proc = subprocess.run([path, *args], capture_output=True, text=True, timeout=5, check=False)
        out = (proc.stdout or proc.stderr).strip().splitlines()
        line = out[0] if out else ""
        if proc.returncode != 0:
            detail = line or f"exited with code {proc.returncode}"
            return False, f"exit {proc.returncode}: {detail}"
        return True, line
    except Exception as exc:
        return False, str(exc)


def _parse_cmake_version(line: str) -> tuple[int, int] | None:
    m = re.search(r"cmake version\s+(\d+)\.(\d+)", line, re.IGNORECASE)
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


def check_environment() -> list[ToolCheck]:
    """Probe PATH for toolchain, build, and flashing dependencies."""
    results: list[ToolCheck] = []
    for name, category, ver_args, hint in _TOOL_SPECS:
        found_path = shutil.which(name)
        if name == "arm-none-eabi-gdb":
            if found_path:
                ok, ver = _get_version_line(found_path, ver_args)
                if ok:
                    results.append(
                        ToolCheck(name=name, category=category, found=True, path=found_path, version=ver, hint=hint, healthy=True)
                    )
                    continue
                alt_path = shutil.which("gdb-multiarch")
                if alt_path:
                    alt_ok, alt_ver = _get_version_line(alt_path, ver_args)
                    if alt_ok:
                        results.append(
                            ToolCheck(
                                name=name,
                                category=category,
                                found=True,
                                path=alt_path,
                                version=f"{alt_ver} (fallback; arm-none-eabi-gdb broken)",
                                hint=hint,
                                healthy=True,
                            )
                        )
                        continue
                results.append(
                    ToolCheck(name=name, category=category, found=True, path=found_path, version=ver, hint=hint, healthy=False)
                )
                continue
            alt_path = shutil.which("gdb-multiarch")
            if alt_path:
                alt_ok, alt_ver = _get_version_line(alt_path, ver_args)
                results.append(
                    ToolCheck(
                        name=name,
                        category=category,
                        found=True,
                        path=alt_path,
                        version=f"{alt_ver} (gdb-multiarch)",
                        hint=hint,
                        healthy=alt_ok,
                    )
                )
                continue
            results.append(ToolCheck(name=name, category=category, found=False, path="-", version="-", hint=hint))
            continue

        if found_path:
            ok, ver = _get_version_line(found_path, ver_args)
            if name == "cmake" and ok:
                parsed = _parse_cmake_version(ver)
                if parsed is not None and parsed < (3, 22):
                    ok = False
                    ver = f"{ver} (requires >= 3.22)"
            results.append(
                ToolCheck(name=name, category=category, found=True, path=found_path, version=ver, hint=hint, healthy=ok)
            )
        else:
            results.append(
                ToolCheck(name=name, category=category, found=False, path="-", version="-", hint=hint)
            )
    return results
