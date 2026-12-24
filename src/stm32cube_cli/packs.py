"""Modular STMicroelectronics HAL and CMSIS pack downloader and resolver."""

from __future__ import annotations

import re
import shutil
import subprocess
import tarfile
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path

import httpx

from stm32cube_cli.paths import get_packs_cache_dir, is_offline_mode, rewrite_github_url

ST_GITHUB_BASE = "https://github.com/STMicroelectronics"

DEFAULT_TAGS: dict[str, str] = {
    "cmsis-core": "v5.9.0_20250520",
    "cmsis-device-h7": "v1.9.0",
    "stm32h7xx-hal-driver": "v1.9.0",
    "cmsis-device-f4": "v2.6.9",
    "stm32f4xx-hal-driver": "v1.8.6",
    "cmsis-device-g4": "v1.2.6",
    "stm32g4xx-hal-driver": "v1.2.7",
    "cmsis-device-f1": "v4.3.5",
    "stm32f1xx-hal-driver": "v1.1.9",
}

_DENSITY_EQUIV = {
    "4": "6",
    "6": "6",
    "8": "B",
    "B": "B",
    "C": "E",
    "D": "E",
    "E": "E",
    "F": "G",
    "G": "G",
    "H": "H",
    "I": "I",
    "Z": "Z",
}

_DEFINED_MACRO_RE = re.compile(r"#\s*(?:el)?if\s+defined\((STM32[A-Za-z0-9_]+)\)")
_STARTUP_IRQ_RE = re.compile(r"\b([A-Za-z0-9_]+)_IRQHandler\b")


@dataclass(frozen=True)
class SeriesPacks:
    series: str
    cmsis_core_dir: Path
    cmsis_core_include: Path
    cmsis_device_dir: Path
    cmsis_device_include: Path
    hal_driver_dir: Path
    hal_driver_include: Path
    hal_driver_src: Path
    cmsis_core_version: str
    cmsis_device_version: str
    hal_driver_version: str


def _parse_semver_key(tag: str) -> tuple[int, ...]:
    nums = [int(part) for part in re.findall(r"\d+", tag)]
    return tuple(nums) if nums else (0,)


def resolve_latest_tag(repo: str) -> str:
    """Resolve the latest semver tag via git ls-remote, falling back to pinned defaults."""
    url = rewrite_github_url(f"{ST_GITHUB_BASE}/{repo}.git")
    try:
        proc = subprocess.run(
            ["git", "ls-remote", "--tags", "--refs", url],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            tags: list[str] = []
            for line in proc.stdout.splitlines():
                parts = line.strip().split()
                if len(parts) == 2 and parts[1].startswith("refs/tags/"):
                    tag = parts[1].removeprefix("refs/tags/")
                    tags.append(tag)
            if tags:
                tags.sort(key=_parse_semver_key)
                return tags[-1]
    except Exception:
        pass

    if repo in DEFAULT_TAGS:
        return DEFAULT_TAGS[repo]
    return "master"


def _safe_extract_tar_gz(archive_path: Path, dest_dir: Path) -> None:
    """Safely extract a GitHub archive tarball stripping the top-level directory."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive_path, "r:gz") as tf:
        members = tf.getmembers()
        for member in members:
            parts = Path(member.name).parts
            if len(parts) <= 1:
                continue
            rel = Path(*parts[1:])
            if rel.is_absolute() or ".." in rel.parts:
                raise ValueError(f"Unsafe tar entry path: {member.name}")
            target = (dest_dir / rel).resolve()
            if not str(target).startswith(str(dest_dir.resolve())):
                raise ValueError(f"Tar path escapes destination: {member.name}")
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                src = tf.extractfile(member)
                if src is not None:
                    with src, target.open("wb") as out:
                        shutil.copyfileobj(src, out)


def _find_cached_latest_tag(repo: str) -> tuple[str, Path] | None:
    """Return the highest semver non-empty cached version directory for repo, if any."""
    repo_root = get_packs_cache_dir() / repo
    if not repo_root.is_dir():
        return None
    candidates = [d for d in repo_root.iterdir() if d.is_dir() and any(d.iterdir())]
    if not candidates:
        return None
    candidates.sort(key=lambda d: _parse_semver_key(d.name))
    best = candidates[-1]
    return best.name, best


def _download_repo(
    repo: str,
    version: str | None = None,
    refresh: bool = False,
    offline: bool = False,
) -> tuple[str, Path]:
    """Download and cache a modular ST GitHub repository."""
    if version is None and not refresh:
        cached = _find_cached_latest_tag(repo)
        if cached is not None:
            return cached

    if version is None and is_offline_mode(offline):
        raise RuntimeError(
            f"Offline mode: pack '{repo}' is not cached in {get_packs_cache_dir()}. "
            "Fetch it while online via `stm32 pack fetch <series>` first."
        )

    tag = version or resolve_latest_tag(repo)
    packs_root = get_packs_cache_dir()
    target_dir = packs_root / repo / tag

    if not refresh and target_dir.is_dir() and any(target_dir.iterdir()):
        return tag, target_dir

    if is_offline_mode(offline):
        raise RuntimeError(
            f"Offline mode: pack '{repo}' ({tag}) is not cached in {packs_root}. "
            "Fetch it while online via `stm32 pack fetch <series>` first."
        )

    if target_dir.exists():
        shutil.rmtree(target_dir)

    archive_url = rewrite_github_url(
        f"{ST_GITHUB_BASE}/{repo}/archive/refs/heads/{tag}.tar.gz"
        if tag in ("master", "main")
        else f"{ST_GITHUB_BASE}/{repo}/archive/refs/tags/{tag}.tar.gz"
    )

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        tar_path = tmp_path / f"{repo}-{tag}.tar.gz"
        staged_dir = tmp_path / "extracted"
        downloaded = False
        try:
            with httpx.Client(timeout=60.0, follow_redirects=True) as client:
                with client.stream("GET", archive_url) as resp:
                    if resp.status_code == 200:
                        with tar_path.open("wb") as f:
                            for chunk in resp.iter_bytes():
                                f.write(chunk)
                        _safe_extract_tar_gz(tar_path, staged_dir)
                        downloaded = True
        except Exception:
            downloaded = False

        if not downloaded:
            # Fallback to shallow git clone
            repo_url = rewrite_github_url(f"{ST_GITHUB_BASE}/{repo}.git")
            cmd = ["git", "clone", "--depth", "1", "--branch", tag, repo_url, str(staged_dir)]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120, check=False)
            if proc.returncode != 0:
                raise RuntimeError(f"Failed to download {repo} ({tag}): {proc.stderr.strip()}")
            git_dir = staged_dir / ".git"
            if git_dir.exists():
                shutil.rmtree(git_dir)

        target_dir.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(staged_dir), str(target_dir))

    return tag, target_dir


def find_cmsis_core_include(cmsis_core_dir: Path) -> Path:
    """Locate the directory containing core_cm*.h inside cmsis-core."""
    for candidate in (cmsis_core_dir / "Include", cmsis_core_dir / "Core" / "Include"):
        if candidate.is_dir() and any(candidate.glob("core_cm*.h")):
            return candidate
    raise FileNotFoundError(f"Could not find core_cm*.h inside {cmsis_core_dir}")


PACK_LOCK_FILENAME = "stm32.lock"


@dataclass(frozen=True)
class PackLock:
    series: str
    cmsis_core: str
    cmsis_device: str
    hal_driver: str
    version: int = 1


def load_pack_lock(project_root: Path) -> PackLock | None:
    """Load stm32.lock from project_root if present and valid."""
    lock_path = project_root / PACK_LOCK_FILENAME
    if not lock_path.is_file():
        return None
    with lock_path.open("rb") as handle:
        raw = tomllib.load(handle)
    series = str(raw.get("series", "")).strip().lower()
    packs = raw.get("packs") or {}
    cmsis_core = packs.get("cmsis_core")
    cmsis_device = packs.get("cmsis_device")
    hal_driver = packs.get("hal_driver")
    if not (series and cmsis_core and cmsis_device and hal_driver):
        return None
    return PackLock(
        series=series,
        cmsis_core=str(cmsis_core),
        cmsis_device=str(cmsis_device),
        hal_driver=str(hal_driver),
        version=int(raw.get("version", 1)),
    )


def write_pack_lock(project_root: Path, packs: SeriesPacks) -> tuple[Path, bool]:
    """Write stm32.lock incrementally. Returns (lock_path, updated)."""
    lock_path = project_root / PACK_LOCK_FILENAME
    content = (
        "# Generated by stm32cube_cli. Commit this file for reproducible builds.\n"
        "version = 1\n"
        f'series = "{packs.series}"\n'
        "\n"
        "[packs]\n"
        f'cmsis_core = "{packs.cmsis_core_version}"\n'
        f'cmsis_device = "{packs.cmsis_device_version}"\n'
        f'hal_driver = "{packs.hal_driver_version}"\n'
    )
    if lock_path.is_file() and lock_path.read_text(encoding="utf-8") == content:
        return lock_path, False
    lock_path.write_text(content, encoding="utf-8")
    return lock_path, True


def ensure_series_packs(
    series: str,
    hal_version: str | None = None,
    cmsis_version: str | None = None,
    cmsis_device_version: str | None = None,
    refresh: bool = False,
    offline: bool = False,
) -> SeriesPacks:
    """Ensure cmsis-core, cmsis-device-<series>, and stm32<series>xx-hal-driver are cached."""
    s = series.lower()
    core_repo = "cmsis-core"
    dev_repo = f"cmsis-device-{s}"
    hal_repo = f"stm32{s}xx-hal-driver"

    core_ver, core_dir = _download_repo(
        core_repo, cmsis_version or DEFAULT_TAGS["cmsis-core"], refresh=refresh, offline=offline
    )
    dev_ver, dev_dir = _download_repo(dev_repo, cmsis_device_version, refresh=refresh, offline=offline)
    hal_ver, hal_dir = _download_repo(hal_repo, hal_version, refresh=refresh, offline=offline)

    core_inc = find_cmsis_core_include(core_dir)
    dev_inc = dev_dir / "Include"
    hal_inc = hal_dir / "Inc"
    hal_src = hal_dir / "Src"

    if not dev_inc.is_dir():
        raise FileNotFoundError(f"Missing Include directory in {dev_dir}")
    if not hal_inc.is_dir() or not hal_src.is_dir():
        raise FileNotFoundError(f"Missing Inc/Src directories in {hal_dir}")

    return SeriesPacks(
        series=s,
        cmsis_core_dir=core_dir,
        cmsis_core_include=core_inc,
        cmsis_device_dir=dev_dir,
        cmsis_device_include=dev_inc,
        hal_driver_dir=hal_dir,
        hal_driver_include=hal_inc,
        hal_driver_src=hal_src,
        cmsis_core_version=core_ver,
        cmsis_device_version=dev_ver,
        hal_driver_version=hal_ver,
    )


def parse_device_macros(header_path: Path) -> list[str]:
    """Extract all STM32 device macros from Include/stm32<series>xx.h."""
    text = header_path.read_text(encoding="utf-8", errors="ignore")
    macros: list[str] = []
    seen: set[str] = set()
    for match in _DEFINED_MACRO_RE.finditer(text):
        macro = match.group(1)
        if macro not in seen:
            seen.add(macro)
            macros.append(macro)
    return macros


def match_device_macro(mcu_name: str, macros: list[str]) -> str:
    """Match an MCU name (e.g. STM32H723ZG, STM32F103C8) to its CMSIS device macro."""
    up = mcu_name.strip().upper()
    # e.g. STM32H723ZG -> prefix STM32H723, pin_count Z, flash_code G
    prefix = up[:9]
    flash_code = up[10:11] if len(up) >= 11 else ""
    pin_code = up[9:10] if len(up) >= 10 else ""
    density = _DENSITY_EQUIV.get(flash_code, flash_code)

    candidates = [
        f"{prefix}xx",
        f"{prefix}x{density}",
        f"{prefix}{pin_code}{density}",
        f"{prefix}{pin_code}x",
        f"{prefix[:8]}xx",
    ]

    macro_map = {m.upper(): m for m in macros}
    for cand in candidates:
        if cand.upper() in macro_map:
            return macro_map[cand.upper()]

    # Partial prefix match fallback (handles suffixes like STM32H723xx / STM32H730xxQ)
    for macro in macros:
        if macro.upper().startswith(prefix):
            return macro

    for macro in macros:
        if macro.upper().startswith(prefix[:8]):
            return macro

    raise ValueError(f"Unable to match CMSIS device macro for '{mcu_name}' among {len(macros)} candidates")


def resolve_device_files(packs: SeriesPacks, mcu_name: str) -> tuple[str, Path, Path]:
    """Return (cmsis_device_macro, startup_asm_path, system_c_path) for mcu_name."""
    series = packs.series
    family_header = packs.cmsis_device_include / f"stm32{series}xx.h"
    if not family_header.is_file():
        raise FileNotFoundError(f"Family header not found: {family_header}")

    macros = parse_device_macros(family_header)
    macro = match_device_macro(mcu_name, macros)

    gcc_dir = packs.cmsis_device_dir / "Source" / "Templates" / "gcc"
    startup = gcc_dir / f"startup_{macro.lower()}.s"
    if not startup.is_file():
        # Case-insensitive or prefix search inside gcc/
        matches = [p for p in gcc_dir.glob("startup_*.s") if p.stem.lower() == f"startup_{macro.lower()}"]
        if not matches:
            prefix = f"startup_{mcu_name[:9].lower()}"
            matches = sorted(gcc_dir.glob(f"{prefix}*.s"))
        if not matches:
            raise FileNotFoundError(f"Startup assembly file not found for macro {macro} in {gcc_dir}")
        startup = matches[0]

    system_c = packs.cmsis_device_dir / "Source" / "Templates" / f"system_stm32{series}xx.c"
    if not system_c.is_file():
        raise FileNotFoundError(f"System source file not found: {system_c}")

    return macro, startup, system_c


def parse_startup_irq_handlers(startup_asm: Path) -> dict[str, str]:
    """Return {UPPER_BASE: ExactCaseBase} from *_IRQHandler symbols in startup_*.s."""
    text = startup_asm.read_text(encoding="utf-8", errors="ignore")
    mapping: dict[str, str] = {}
    for match in _STARTUP_IRQ_RE.finditer(text):
        base = match.group(1)
        mapping.setdefault(base.upper(), base)
    return mapping


def resolve_irq_base(irq_upper: str, startup_irqs: dict[str, str]) -> str:
    """Resolve an uppercase IRQ name (without _IRQHandler) to exact CMSIS casing."""
    clean = irq_upper.strip().upper().removesuffix("_IRQN").removesuffix("_IRQHANDLER")
    if clean in startup_irqs:
        return startup_irqs[clean]
    # Handle F1 combined DMA2_Channel4_5 style vectors if needed
    for key, val in startup_irqs.items():
        if key.startswith(clean + "_"):
            return val
    return irq_upper


def list_cached_packs() -> list[tuple[str, str, Path]]:
    """Return list of (repo, version, path) currently cached locally."""
    root = get_packs_cache_dir()
    if not root.is_dir():
        return []
    entries: list[tuple[str, str, Path]] = []
    for repo_dir in sorted(root.iterdir()):
        if not repo_dir.is_dir():
            continue
        for ver_dir in sorted(repo_dir.iterdir()):
            if ver_dir.is_dir():
                entries.append((repo_dir.name, ver_dir.name, ver_dir))
    return entries


def clean_cached_packs(repo: str | None = None) -> int:
    """Remove cached packs (all or matching repo). Returns count of directories deleted."""
    root = get_packs_cache_dir()
    if not root.is_dir():
        return 0
    removed = 0
    for repo_dir in list(root.iterdir()):
        if repo and repo_dir.name != repo:
            continue
        if repo_dir.is_dir():
            shutil.rmtree(repo_dir)
            removed += 1
    return removed
