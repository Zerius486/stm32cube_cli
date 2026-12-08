"""Environment diagnostic checks for stm32cube_cli."""

from __future__ import annotations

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


_TOOL_SPECS: list[tuple[str, str, list[str], str]] = [
    ("arm-none-eabi-gcc", "required", ["--version"], "Install Arm GNU Toolchain and add bin/ to PATH"),
    ("arm-none-eabi-objcopy", "required", ["--version"], "Bundled with Arm GNU Toolchain"),
    ("arm-none-eabi-size", "required", ["--version"], "Bundled with Arm GNU Toolchain"),
    ("arm-none-eabi-nm", "recommended", ["--version"], "Bundled with Arm GNU Toolchain"),
    ("arm-none-eabi-gdb", "optional", ["--version"], "Needed for `stm32 debug`"),
    ("cmake", "required", ["--version"], "Install CMake >= 3.22"),
    ("ninja", "required", ["--version"], "Install Ninja build system"),
    ("git", "recommended", ["--version"], "Used for resolving latest ST HAL/CMSIS tags"),
    ("clangd", "optional", ["--version"], "IDE LSP code intelligence"),
    ("probe-rs", "recommended", ["--version"], "Recommended SWD flasher/debugger (cargo/installer)"),
    ("openocd", "optional", ["--version"], "Alternative SWD flasher/debugger"),
    ("pyocd", "optional", ["--version"], "Alternative Python SWD flasher (`uv tool install pyocd`)"),
    ("dfu-util", "optional", ["--version"], "Needed for USB DFU flashing (`stm32 flash -b dfu`)"),
]


def _get_version_line(path: str, args: list[str]) -> str:
    try:
        proc = subprocess.run([path, *args], capture_output=True, text=True, timeout=5, check=False)
        out = (proc.stdout or proc.stderr).strip().splitlines()
        return out[0] if out else ""
    except Exception:
        return ""


def check_environment() -> list[ToolCheck]:
    """Probe PATH for toolchain, build, and flashing dependencies."""
    results: list[ToolCheck] = []
    for name, category, ver_args, hint in _TOOL_SPECS:
        found_path = shutil.which(name)
        if found_path:
            ver = _get_version_line(found_path, ver_args)
            results.append(
                ToolCheck(name=name, category=category, found=True, path=found_path, version=ver, hint=hint)
            )
        else:
            results.append(
                ToolCheck(name=name, category=category, found=False, path="-", version="-", hint=hint)
            )
    return results
