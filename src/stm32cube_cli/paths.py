"""Path resolution and global cache helpers for stm32cube_cli."""

from __future__ import annotations

import os
from pathlib import Path
from platformdirs import user_cache_dir

CACHE_ENV_VAR = "STM32CUBE_CLI_CACHE_DIR"
OFFLINE_ENV_VAR = "STM32CUBE_CLI_OFFLINE"
MIRROR_ENV_VAR = "STM32CUBE_CLI_GITHUB_MIRROR"
PROJECT_CONFIG_FILE = "stm32.toml"


def is_offline_mode(offline: bool = False) -> bool:
    """Return True if offline mode is requested via flag or STM32CUBE_CLI_OFFLINE."""
    if offline:
        return True
    val = os.environ.get(OFFLINE_ENV_VAR, "").strip().lower()
    return val in ("1", "true", "yes", "on")


def rewrite_github_url(url: str) -> str:
    """Rewrite GitHub / raw.githubusercontent.com URLs using STM32CUBE_CLI_GITHUB_MIRROR if configured."""
    mirror = os.environ.get(MIRROR_ENV_VAR, "").strip()
    if not mirror:
        return url
    if not (url.startswith("https://github.com/") or url.startswith("https://raw.githubusercontent.com/")):
        return url
    if "{url}" in mirror:
        return mirror.format(url=url)
    return f"{mirror.rstrip('/')}/{url}"


def get_cache_dir() -> Path:
    """Return the global cache directory, honoring STM32CUBE_CLI_CACHE_DIR."""
    override = os.environ.get(CACHE_ENV_VAR)
    if override:
        return Path(override).expanduser().resolve()
    return Path(user_cache_dir("stm32cube_cli")).resolve()


def get_chips_cache_dir() -> Path:
    """Return the directory where downloaded chip metadata JSON files are stored."""
    return get_cache_dir() / "chips"


def get_packs_cache_dir() -> Path:
    """Return the directory where downloaded HAL and CMSIS packs are stored."""
    return get_cache_dir() / "packs"


def get_index_cache_dir() -> Path:
    """Return the directory where chip index data is cached."""
    return get_cache_dir() / "index"


def find_project_root(start: Path | None = None) -> Path:
    """Search upward for stm32.toml, falling back to CMakePresets.json or CMakeLists.txt."""
    current = (start or Path.cwd()).resolve()
    if current.is_file():
        current = current.parent

    candidates = [current, *current.parents]
    for marker in (PROJECT_CONFIG_FILE, "CMakePresets.json", "CMakeLists.txt"):
        for directory in candidates:
            if (directory / marker).is_file():
                return directory
    return current


def find_stm32_toml(start: Path | None = None) -> Path | None:
    """Return the path to stm32.toml if present in or above start."""
    current = (start or Path.cwd()).resolve()
    if current.is_file():
        current = current.parent
    for directory in (current, *current.parents):
        candidate = directory / PROJECT_CONFIG_FILE
        if candidate.is_file():
            return candidate
    return None
