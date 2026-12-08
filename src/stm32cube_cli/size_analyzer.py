"""ELF, linker script, symbol, and .map firmware size analyzer."""

from __future__ import annotations

import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from stm32cube_cli.chip_db import MemoryRegion, get_chip_info
from stm32cube_cli.config import load_config

_SIZE_LINE_RE = re.compile(r"^(\S+)\s+(\d+)\s+(\d+)$")
_NM_LINE_RE = re.compile(r"^[0-9a-fA-F]+\s+(\d+)\s+([a-zA-Z])\s+(.+)$")
_LD_MEM_LINE_RE = re.compile(
    r"^\s*([A-Za-z0-9_]+)\s*\(([^)]*)\)\s*:\s*ORIGIN\s*=\s*(0x[0-9a-fA-F]+|\d+)\s*,\s*LENGTH\s*=\s*([0-9]+|0x[0-9a-fA-F]+)([KkMm])?"
)

_DEBUG_SECTIONS = {
    ".comment",
    ".ARM.attributes",
    ".debug_info",
    ".debug_abbrev",
    ".debug_line",
    ".debug_frame",
    ".debug_str",
    ".debug_loc",
    ".debug_ranges",
    ".debug_aranges",
    ".debug_line_str",
    ".debug_loclists",
    ".debug_rnglists",
}


@dataclass(frozen=True)
class ElfSection:
    name: str
    size: int
    addr: int


@dataclass(frozen=True)
class RegionUsage:
    name: str
    kind: str
    origin: int
    total_bytes: int
    used_bytes: int
    sections: list[str] = field(default_factory=list)

    @property
    def free_bytes(self) -> int:
        return max(0, self.total_bytes - self.used_bytes)

    @property
    def percent(self) -> float:
        return (self.used_bytes / self.total_bytes * 100.0) if self.total_bytes > 0 else 0.0


@dataclass(frozen=True)
class SymbolSize:
    name: str
    size: int
    sym_type: str


@dataclass(frozen=True)
class SizeReport:
    elf_path: Path
    sections: list[ElfSection]
    regions: list[RegionUsage]
    top_symbols: list[SymbolSize]
    object_totals: list[tuple[str, int]]


def parse_size_a_output(output: str) -> list[ElfSection]:
    """Parse `arm-none-eabi-size -A` stdout into ElfSection objects."""
    sections: list[ElfSection] = []
    for raw_line in output.splitlines():
        line = raw_line.strip()
        m = _SIZE_LINE_RE.match(line)
        if not m:
            continue
        name, size_s, addr_s = m.group(1), m.group(2), m.group(3)
        if name.lower() in ("section", "total"):
            continue
        sections.append(ElfSection(name=name, size=int(size_s), addr=int(addr_s)))
    return sections


def parse_nm_output(output: str, limit: int = 15) -> list[SymbolSize]:
    """Parse `arm-none-eabi-nm --size-sort --radix=d -S` output (largest first)."""
    items: list[SymbolSize] = []
    for raw_line in output.splitlines():
        m = _NM_LINE_RE.match(raw_line.strip())
        if not m:
            continue
        size = int(m.group(1))
        sym_type = m.group(2)
        name = m.group(3).split("\t")[0].strip()
        if size > 0:
            items.append(SymbolSize(name=name, size=size, sym_type=sym_type))
    items.sort(key=lambda s: s.size, reverse=True)
    return items[:limit]


def parse_ld_memory_regions(ld_path: Path) -> list[MemoryRegion]:
    """Parse MEMORY { ... } regions from a GNU ld script (supports existing CubeMX projects)."""
    text = ld_path.read_text(encoding="utf-8", errors="ignore")
    regions: list[MemoryRegion] = []
    in_mem = False
    for raw in text.splitlines():
        line = raw.split("/*")[0].strip()
        if not in_mem:
            if line.startswith("MEMORY"):
                in_mem = True
            continue
        if "}" in line:
            break
        m = _LD_MEM_LINE_RE.match(line)
        if not m:
            continue
        name, attrs, origin_s, len_s, unit = m.groups()
        origin = int(origin_s, 0)
        length = int(len_s, 0)
        if unit and unit.upper() == "K":
            length *= 1024
        elif unit and unit.upper() == "M":
            length *= 1024 * 1024
        kind = "flash" if ("rx" in attrs.lower() and "w" not in attrs.lower()) or "FLASH" in name.upper() else "ram"
        regions.append(MemoryRegion(name=name, kind=kind, address=origin, size=length))
    return regions


def _resolve_memory_regions(project_root: Path) -> list[MemoryRegion]:
    toml_path = project_root / "stm32.toml"
    generated_ld = project_root / "generated" / "linker.ld"
    if toml_path.is_file():
        try:
            cfg = load_config(toml_path)
            if (cfg.linker.primary_ram or cfg.linker.regions) and generated_ld.is_file():
                regs = parse_ld_memory_regions(generated_ld)
                if regs:
                    return regs
            chip = get_chip_info(cfg.project.mcu)
            return [chip.primary_flash, chip.primary_ram, *chip.extra_ram_regions]
        except Exception:
            pass

    for candidate in [generated_ld, *sorted(project_root.glob("*.ld"))]:
        if candidate.is_file():
            regs = parse_ld_memory_regions(candidate)
            if regs:
                return regs

    return [
        MemoryRegion(name="FLASH", kind="flash", address=0x08000000, size=1024 * 1024),
        MemoryRegion(name="RAM", kind="ram", address=0x20000000, size=512 * 1024),
    ]


def analyze_elf_size(
    project_root: Path,
    elf_path: Path,
    top_n: int = 10,
    by_file: bool = False,
) -> SizeReport:
    """Analyze ELF section memory placement, largest symbols, and optional .map object totals."""
    size_bin = shutil.which("arm-none-eabi-size")
    if not size_bin:
        raise RuntimeError("arm-none-eabi-size not found on PATH")

    proc = subprocess.run([size_bin, "-A", str(elf_path)], capture_output=True, text=True, check=True)
    sections = parse_size_a_output(proc.stdout)
    regions = _resolve_memory_regions(project_root)

    usage_map: dict[str, int] = {r.name: 0 for r in regions}
    region_secs: dict[str, list[str]] = {r.name: [] for r in regions}

    for sec in sections:
        if sec.size == 0 or sec.addr == 0 or sec.name in _DEBUG_SECTIONS or sec.name.startswith(".debug_"):
            continue
        for reg in regions:
            if reg.address <= sec.addr < reg.address + reg.size:
                usage_map[reg.name] += sec.size
                region_secs[reg.name].append(sec.name)
                break
        else:
            # `.data` VMA is in RAM, LMA is in FLASH — note: if FLASH didn't count .data LMA, add it to FLASH
            pass

    # `.data` occupies RAM at runtime AND Flash in load image
    flash_reg = next((r for r in regions if r.kind == "flash"), None)
    data_sec = next((s for s in sections if s.name == ".data"), None)
    if flash_reg and data_sec and ".data" not in region_secs[flash_reg.name]:
        usage_map[flash_reg.name] += data_sec.size
        region_secs[flash_reg.name].append(".data(LMA)")

    region_usages = [
        RegionUsage(
            name=r.name,
            kind=r.kind,
            origin=r.address,
            total_bytes=r.size,
            used_bytes=usage_map[r.name],
            sections=region_secs[r.name],
        )
        for r in regions
        if usage_map[r.name] > 0 or r.name in ("FLASH", "RAM", "DTCM", "SRAM", "SRAM1", "AXISRAM")
    ]

    top_symbols: list[SymbolSize] = []
    nm_bin = shutil.which("arm-none-eabi-nm")
    if top_n > 0 and nm_bin:
        nm_proc = subprocess.run(
            [nm_bin, "--size-sort", "--radix=d", "-S", str(elf_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if nm_proc.returncode == 0:
            top_symbols = parse_nm_output(nm_proc.stdout, limit=top_n)

    object_totals: list[tuple[str, int]] = []
    if by_file:
        map_path = elf_path.with_suffix(".map")
        if map_path.is_file():
            object_totals = _parse_map_object_totals(map_path, limit=top_n or 15)

    return SizeReport(
        elf_path=elf_path,
        sections=sections,
        regions=region_usages,
        top_symbols=top_symbols,
        object_totals=object_totals,
    )


def _parse_map_object_totals(map_path: Path, limit: int = 15) -> list[tuple[str, int]]:
    """Aggregate section contribution by object/archive file from GNU ld .map."""
    totals: dict[str, int] = {}
    obj_re = re.compile(r"^\s*\.(?:text|rodata|data|bss)\S*\s+0x[0-9a-fA-F]+\s+(0x[0-9a-fA-F]+)\s+(\S+)")
    for line in map_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        m = obj_re.match(line)
        if not m:
            continue
        size = int(m.group(1), 16)
        obj = Path(m.group(2)).name
        totals[obj] = totals.get(obj, 0) + size
    return sorted(totals.items(), key=lambda kv: kv[1], reverse=True)[:limit]
