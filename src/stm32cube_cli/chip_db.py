"""STM32 chip metadata database backed by embassy-rs/stm32-data-generated."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

import httpx

from stm32cube_cli.config import DmaChannelConfig, Stm32Config
from stm32cube_cli.paths import get_chips_cache_dir, get_index_cache_dir, is_offline_mode, rewrite_github_url

STM32_DATA_CHIP_URL = "https://raw.githubusercontent.com/embassy-rs/stm32-data-generated/main/data/chips/{chip_id}.json"
STM32_DATA_CARGO_URL = "https://raw.githubusercontent.com/embassy-rs/stm32-data-generated/main/stm32-metapac/Cargo.toml"

_CHIP_CANONICAL_RE = re.compile(r"^(STM32[A-Z0-9]{4}[A-Z][0-9A-Z])")
_CARGO_FEATURE_RE = re.compile(r"^(stm32[a-z0-9]+)(?:-[a-z0-9]+)?\s*=\s*\[\]", re.MULTILINE)


@dataclass(frozen=True)
class MemoryRegion:
    name: str
    kind: str  # "flash" | "ram"
    address: int
    size: int


@dataclass(frozen=True)
class PinMuxOption:
    pin: str
    signal: str
    af: int | None = None


@dataclass(frozen=True)
class ChipDmaChannel:
    name: str
    dma: str
    channel: int
    dmamux: str | None = None


@dataclass(frozen=True)
class PeripheralDmaOption:
    signal: str
    channel: str | None = None
    dmamux: str | None = None
    request: int | None = None


@dataclass(frozen=True)
class PeripheralInfo:
    name: str
    address: int
    kind: str | None
    version: str | None
    block: str | None
    pins: list[PinMuxOption] = field(default_factory=list)
    interrupts: dict[str, str] = field(default_factory=dict)  # signal -> interrupt name
    rcc: dict[str, Any] = field(default_factory=dict)
    dma_options: list[PeripheralDmaOption] = field(default_factory=list)


@dataclass(frozen=True)
class PinAssignment:
    pin: str
    owner: str
    signal: str
    af: int | None


@dataclass(frozen=True)
class ResolvedDma:
    owner_periph: str
    signal: str
    direction: str  # "rx" | "tx" | "adc"
    link_member: str  # "hdmarx" | "hdmatx" | "DMA_Handle"
    handle_name: str
    instance_macro: str
    controller: str
    irq_upper: str
    request_int: int | None
    is_dmamux: bool
    is_f4_stream: bool
    config: DmaChannelConfig


@dataclass
class ChipInfo:
    name: str
    family: str
    line: str
    core_name: str
    memory_regions: list[MemoryRegion]
    peripherals: dict[str, PeripheralInfo]
    interrupts: dict[str, int]
    packages: list[str] = field(default_factory=list)
    dma_channels: list[ChipDmaChannel] = field(default_factory=list)

    @property
    def series(self) -> str:
        """Return lowercase series identifier such as 'h7', 'f4', 'g4', 'f1'."""
        fam = self.family.upper()
        if fam.startswith("STM32"):
            return fam[5:].lower()
        return fam.lower()

    @property
    def gcc_cpu_flags(self) -> list[str]:
        """Return target CPU/FPU flags for arm-none-eabi-gcc."""
        core = self.core_name.lower()
        if core == "cm0":
            return ["-mcpu=cortex-m0", "-mthumb"]
        if core == "cm0p":
            return ["-mcpu=cortex-m0plus", "-mthumb"]
        if core == "cm3":
            return ["-mcpu=cortex-m3", "-mthumb"]
        if core == "cm4":
            return ["-mcpu=cortex-m4", "-mthumb", "-mfpu=fpv4-sp-d16", "-mfloat-abi=hard"]
        if core == "cm7":
            # Single-precision FPU on F72x/F73x/F74x/F75x; double-precision on H7 & F76x/F77x
            if self.series == "f7" and not any(self.name.startswith(p) for p in ("STM32F76", "STM32F77")):
                return ["-mcpu=cortex-m7", "-mthumb", "-mfpu=fpv5-sp-d16", "-mfloat-abi=hard"]
            return ["-mcpu=cortex-m7", "-mthumb", "-mfpu=fpv5-d16", "-mfloat-abi=hard"]
        if core == "cm33":
            return ["-mcpu=cortex-m33", "-mthumb", "-mfpu=fpv5-sp-d16", "-mfloat-abi=hard"]
        raise ValueError(f"Unsupported Cortex-M core '{self.core_name}' for {self.name}")

    @property
    def primary_flash(self) -> MemoryRegion:
        """Return merged contiguous FLASH region starting at 0x08000000 (or first flash)."""
        flashes = sorted(
            [r for r in self.memory_regions if r.kind == "flash" and r.address >= 0x08000000 and "OTP" not in r.name.upper()],
            key=lambda r: r.address,
        )
        if not flashes:
            flashes = [r for r in self.memory_regions if r.kind == "flash"]
        if not flashes:
            raise ValueError(f"No flash memory region defined for {self.name}")

        base = flashes[0].address
        total_size = flashes[0].size
        for region in flashes[1:]:
            if region.address == base + total_size:
                total_size += region.size
            else:
                break
        return MemoryRegion(name="FLASH", kind="flash", address=base, size=total_size)

    @property
    def ram_regions(self) -> list[MemoryRegion]:
        """Return all RAM regions sorted by address."""
        return sorted([r for r in self.memory_regions if r.kind == "ram"], key=lambda r: r.address)

    @property
    def primary_ram(self) -> MemoryRegion:
        """Return primary RAM at 0x20000000 (or largest RAM region), merging contiguous SRAM banks if appropriate."""
        rams = self.ram_regions
        if not rams:
            raise ValueError(f"No RAM region defined for {self.name}")

        # Prefer RAM starting at 0x20000000 (DTCM on H7, SRAM on F1/F4/G4)
        at_2000 = [r for r in rams if r.address == 0x20000000]
        if at_2000:
            chosen = at_2000[0]
            # Merge contiguous SRAM/SRAM1/SRAM2 at 0x20000000 (e.g. F407 112K+16K, G431 16K+6K),
            # but keep DTCM on H7 separate (DTCM is 0x20000000, AXISRAM is 0x24000000 anyway).
            total = chosen.size
            for region in rams:
                if region.address == chosen.address + total and "CCM" not in region.name.upper():
                    total += region.size
            return MemoryRegion(name=chosen.name, kind="ram", address=chosen.address, size=total)

        return max(rams, key=lambda r: r.size)

    @property
    def extra_ram_regions(self) -> list[MemoryRegion]:
        """Return non-overlapping RAM regions outside primary_ram."""
        primary = self.primary_ram
        p_end = primary.address + primary.size
        extras: list[MemoryRegion] = []
        seen_names: set[str] = set()
        for region in self.ram_regions:
            r_end = region.address + region.size
            if region.address >= primary.address and r_end <= p_end:
                continue
            clean_name = re.sub(r"[^A-Za-z0-9_]", "_", region.name.upper())
            if clean_name in ("FLASH", "RAM") or clean_name in seen_names:
                continue
            seen_names.add(clean_name)
            extras.append(MemoryRegion(name=clean_name, kind="ram", address=region.address, size=region.size))
        return extras

    def get_peripheral(self, name: str) -> PeripheralInfo:
        key = name.strip().upper()
        if key not in self.peripherals:
            available = ", ".join(sorted(self.peripherals.keys()))
            raise ValueError(f"Peripheral '{name}' does not exist on {self.name}. Available: {available}")
        return self.peripherals[key]

    def find_pin_af(self, periph_name: str, signal: str, pin: str) -> int | None:
        """Validate that pin supports (periph_name, signal) and return AF integer (or None on F1)."""
        periph = self.get_peripheral(periph_name)
        pin_norm = pin.strip().upper()
        sig_norm = signal.strip().upper()

        for opt in periph.pins:
            if opt.pin.upper() == pin_norm and opt.signal.upper() == sig_norm:
                return opt.af

        candidates = sorted({opt.pin for opt in periph.pins if opt.signal.upper() == sig_norm})
        if candidates:
            raise ValueError(
                f"Pin {pin_norm} does not support {periph.name}.{sig_norm} on {self.name}. "
                f"Valid pins: {', '.join(candidates)}"
            )
        all_signals = sorted({opt.signal for opt in periph.pins})
        raise ValueError(
            f"Signal '{sig_norm}' not found on {periph.name} for {self.name}. "
            f"Available signals: {', '.join(all_signals)}"
        )

    def find_pin_functions(self, pin: str) -> list[tuple[str, str, int | None]]:
        """Return sorted (peripheral, signal, af) tuples supported by the given pin."""
        pin_norm = pin.strip().upper()
        matches: list[tuple[str, str, int | None]] = []
        for pname, periph in self.peripherals.items():
            for opt in periph.pins:
                if opt.pin.upper() == pin_norm:
                    matches.append((pname, opt.signal, opt.af))
        matches.sort(key=lambda item: (item[0], item[1]))
        return matches


def mcu_candidates(mcu: str) -> list[str]:
    """Return ordered candidate chip IDs for stm32-data-generated."""
    upper = mcu.strip().upper()
    candidates = [upper]
    match = _CHIP_CANONICAL_RE.match(upper)
    if match:
        canon = match.group(1)
        if canon not in candidates:
            candidates.append(canon)
    return candidates


def normalize_mcu_name(mcu: str) -> str:
    """Return canonical chip name (e.g. STM32H723ZGT6 -> STM32H723ZG)."""
    return mcu_candidates(mcu)[-1]


def parse_chip_json(data: dict[str, Any]) -> ChipInfo:
    """Parse raw stm32-data-generated JSON dict into ChipInfo."""
    raw_memory = data.get("memory", [])
    flat_mem: list[dict[str, Any]] = []
    if raw_memory and isinstance(raw_memory[0], list):
        for bank in raw_memory:
            if isinstance(bank, list):
                flat_mem.extend(bank)
    elif isinstance(raw_memory, list):
        flat_mem = [m for m in raw_memory if isinstance(m, dict)]

    regions = [
        MemoryRegion(
            name=str(m["name"]),
            kind=str(m["kind"]).lower(),
            address=int(m["address"]),
            size=int(m["size"]),
        )
        for m in flat_mem
    ]

    cores = data.get("cores", [])
    if not cores:
        raise ValueError(f"Chip JSON for {data.get('name')} contains no cores")
    core = cores[0]

    peripherals: dict[str, PeripheralInfo] = {}
    for p in core.get("peripherals", []):
        regs = p.get("registers") or {}
        pins = [
            PinMuxOption(
                pin=str(pin_item["pin"]).upper(),
                signal=str(pin_item["signal"]).upper(),
                af=int(pin_item["af"]) if pin_item.get("af") is not None else None,
            )
            for pin_item in p.get("pins", [])
        ]
        irqs = {
            str(item["signal"]).upper(): str(item["interrupt"])
            for item in p.get("interrupts", [])
            if "signal" in item and "interrupt" in item
        }
        dma_opts = [
            PeripheralDmaOption(
                signal=str(item["signal"]).upper(),
                channel=str(item["channel"]).upper() if item.get("channel") is not None else None,
                dmamux=str(item["dmamux"]).upper() if item.get("dmamux") is not None else None,
                request=int(item["request"]) if item.get("request") is not None else None,
            )
            for item in p.get("dma_channels", [])
            if "signal" in item
        ]
        pname = str(p["name"]).upper()
        peripherals[pname] = PeripheralInfo(
            name=pname,
            address=int(p.get("address", 0)),
            kind=regs.get("kind"),
            version=regs.get("version"),
            block=regs.get("block"),
            pins=pins,
            interrupts=irqs,
            rcc=p.get("rcc") or {},
            dma_options=dma_opts,
        )

    dma_channels = [
        ChipDmaChannel(
            name=str(ch["name"]).upper(),
            dma=str(ch["dma"]).upper(),
            channel=int(ch["channel"]),
            dmamux=str(ch["dmamux"]).upper() if ch.get("dmamux") is not None else None,
        )
        for ch in core.get("dma_channels", [])
        if "name" in ch and "dma" in ch and "channel" in ch
    ]

    interrupts = {
        str(item["name"]): int(item["number"])
        for item in core.get("interrupts", [])
        if "name" in item and "number" in item
    }

    packages = [str(pkg.get("name", "")) for pkg in data.get("packages", []) if pkg.get("name")]

    return ChipInfo(
        name=str(data["name"]),
        family=str(data["family"]),
        line=str(data.get("line", "")),
        core_name=str(core["name"]),
        memory_regions=regions,
        peripherals=peripherals,
        interrupts=interrupts,
        packages=packages,
        dma_channels=dma_channels,
    )


def get_chip_info(mcu: str, refresh: bool = False, offline: bool = False) -> ChipInfo:
    """Load ChipInfo from local cache or download from stm32-data-generated."""
    cache_dir = get_chips_cache_dir()
    cache_dir.mkdir(parents=True, exist_ok=True)
    candidates = mcu_candidates(mcu)

    if not refresh:
        for cand in candidates:
            cached = cache_dir / f"{cand}.json"
            if cached.is_file():
                return parse_chip_json(json.loads(cached.read_text(encoding="utf-8")))

    if is_offline_mode(offline):
        raise RuntimeError(
            f"Offline mode: chip metadata for '{mcu}' is not cached in {cache_dir}. "
            f"Run `stm32 chip info {mcu}` while online first."
        )

    last_error: Exception | None = None
    with httpx.Client(timeout=20.0, follow_redirects=True) as client:
        for cand in candidates:
            url = rewrite_github_url(STM32_DATA_CHIP_URL.format(chip_id=cand))
            try:
                resp = client.get(url)
                if resp.status_code == 200:
                    data = resp.json()
                    target_path = cache_dir / f"{data['name']}.json"
                    target_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
                    if cand != data["name"]:
                        (cache_dir / f"{cand}.json").write_text(json.dumps(data, indent=2), encoding="utf-8")
                    return parse_chip_json(data)
            except Exception as exc:  # pragma: no cover - network error path
                last_error = exc

    raise RuntimeError(
        f"Could not resolve chip metadata for '{mcu}' (tried {', '.join(candidates)})"
        + (f": {last_error}" if last_error else "")
    )


def search_chips(query: str, refresh: bool = False, offline: bool = False) -> list[str]:
    """Search known STM32 chip IDs from cached stm32-metapac index."""
    index_dir = get_index_cache_dir()
    index_dir.mkdir(parents=True, exist_ok=True)
    index_file = index_dir / "chips.txt"

    if refresh or not index_file.is_file():
        if is_offline_mode(offline):
            raise RuntimeError(
                f"Offline mode: chip index is not cached at {index_file}. "
                "Run `stm32 chip search \"\"` while online first."
            )
        with httpx.Client(timeout=25.0, follow_redirects=True) as client:
            resp = client.get(rewrite_github_url(STM32_DATA_CARGO_URL))
            resp.raise_for_status()
            names = sorted({m.group(1).upper() for m in _CARGO_FEATURE_RE.finditer(resp.text)})
            index_file.write_text("\n".join(names) + "\n", encoding="utf-8")

    all_names = [line.strip() for line in index_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    q = query.strip().upper()
    if not q:
        return all_names
    return [name for name in all_names if q in name]


def validate_pins(chip: ChipInfo, config: Stm32Config) -> list[PinAssignment]:
    """Validate all GPIO and peripheral pins in stm32.toml against chip metadata and detect conflicts."""
    assignments: list[PinAssignment] = []
    used_pins: dict[str, str] = {}

    def _claim(pin: str, owner: str, signal: str, af: int | None) -> None:
        pin_up = pin.strip().upper()
        if pin_up in used_pins:
            raise ValueError(
                f"Pin conflict on {pin_up}: claimed by both '{used_pins[pin_up]}' and '{owner}'"
            )
        used_pins[pin_up] = owner
        assignments.append(PinAssignment(pin=pin_up, owner=owner, signal=signal, af=af))

    for name, gpio in config.peripherals.gpio.items():
        _claim(gpio.pin, f"gpio.{name}", gpio.mode, None)

    for inst, uart in config.peripherals.uart.items():
        periph_name = inst.upper()
        chip.get_peripheral(periph_name)
        if uart.tx:
            tx_af = chip.find_pin_af(periph_name, "TX", uart.tx)
            _claim(uart.tx, f"uart.{periph_name}.TX", "TX", tx_af)
        if uart.rx:
            rx_af = chip.find_pin_af(periph_name, "RX", uart.rx)
            _claim(uart.rx, f"uart.{periph_name}.RX", "RX", rx_af)
        if uart.rs485_de:
            de_af = chip.find_pin_af(periph_name, "DE", uart.rs485_de)
            _claim(uart.rs485_de, f"uart.{periph_name}.DE", "DE", de_af)

    for inst, spi in config.peripherals.spi.items():
        periph_name = inst.upper()
        sck_af = chip.find_pin_af(periph_name, "SCK", spi.sck)
        _claim(spi.sck, f"spi.{periph_name}.SCK", "SCK", sck_af)
        if spi.miso:
            miso_af = chip.find_pin_af(periph_name, "MISO", spi.miso)
            _claim(spi.miso, f"spi.{periph_name}.MISO", "MISO", miso_af)
        if spi.mosi:
            mosi_af = chip.find_pin_af(periph_name, "MOSI", spi.mosi)
            _claim(spi.mosi, f"spi.{periph_name}.MOSI", "MOSI", mosi_af)

    for inst, i2c in config.peripherals.i2c.items():
        periph_name = inst.upper()
        scl_af = chip.find_pin_af(periph_name, "SCL", i2c.scl)
        sda_af = chip.find_pin_af(periph_name, "SDA", i2c.sda)
        _claim(i2c.scl, f"i2c.{periph_name}.SCL", "SCL", scl_af)
        _claim(i2c.sda, f"i2c.{periph_name}.SDA", "SDA", sda_af)

    for inst, tim in config.peripherals.tim.items():
        periph_name = inst.upper()
        chip.get_peripheral(periph_name)
        for ch, pin in tim.channels.items():
            sig = f"CH{ch}"
            af = chip.find_pin_af(periph_name, sig, pin)
            _claim(pin, f"tim.{periph_name}.{sig}", sig, af)

    for inst, can in config.peripherals.can.items():
        periph_name = inst.upper()
        tx_af = chip.find_pin_af(periph_name, "TX", can.tx)
        rx_af = chip.find_pin_af(periph_name, "RX", can.rx)
        _claim(can.tx, f"can.{periph_name}.TX", "TX", tx_af)
        _claim(can.rx, f"can.{periph_name}.RX", "RX", rx_af)

    for inst, adc in config.peripherals.adc.items():
        periph_name = inst.upper()
        periph = chip.get_peripheral(periph_name)
        avail_sigs = {o.signal.upper() for o in periph.pins}
        for ch, pin in adc.channels.items():
            if f"IN{ch}" in avail_sigs:
                sig = f"IN{ch}"
            elif f"INP{ch}" in avail_sigs:
                sig = f"INP{ch}"
            else:
                sig = f"IN{ch}"
            af = chip.find_pin_af(periph_name, sig, pin)
            _claim(pin, f"adc.{periph_name}.{sig}", sig, af)

    return assignments


def _hal_dma_channel_names(series: str, ch: ChipDmaChannel) -> tuple[str, str]:
    """Return (instance_macro, irq_upper) for a ChipDmaChannel."""
    m = re.search(r"(\d+)$", ch.name)
    num = int(m.group(1)) if m else ch.channel
    if series in ("h7", "f4") and ch.dma != "BDMA":
        return f"{ch.dma}_Stream{num}", f"{ch.dma}_STREAM{num}"
    return f"{ch.dma}_Channel{num}", f"{ch.dma}_CHANNEL{num}"


def _normalize_user_dma_name(series: str, raw: str) -> str:
    """Normalize user DMA stream/channel name like DMA1_Stream4 or DMA1_CH4."""
    up = raw.strip().upper()
    m = re.match(r"^(DMA\d+|BDMA)_(?:STREAM|CHANNEL|CH)(\d+)$", up)
    if not m:
        return up
    ctrl, num = m.group(1), int(m.group(2))
    if series in ("h7", "f4") and ctrl != "BDMA":
        return f"{ctrl}_Stream{num}"
    return f"{ctrl}_Channel{num}"


def resolve_dma_assignments(chip: ChipInfo, config: Stm32Config) -> list[ResolvedDma]:
    """Validate and allocate DMA streams/channels for all configured peripherals."""
    series = chip.series
    requests: list[tuple[str, str, str, str, str, DmaChannelConfig]] = []

    for inst, u in config.peripherals.uart.items():
        if u.dma:
            pname = inst.upper()
            if u.dma.rx:
                requests.append((pname, "RX", "rx", "hdmarx", f"hdma_{pname.lower()}_rx", u.dma.rx))
            if u.dma.tx:
                requests.append((pname, "TX", "tx", "hdmatx", f"hdma_{pname.lower()}_tx", u.dma.tx))

    for inst, s in config.peripherals.spi.items():
        if s.dma:
            pname = inst.upper()
            if s.dma.rx:
                requests.append((pname, "RX", "rx", "hdmarx", f"hdma_{pname.lower()}_rx", s.dma.rx))
            if s.dma.tx:
                requests.append((pname, "TX", "tx", "hdmatx", f"hdma_{pname.lower()}_tx", s.dma.tx))

    for inst, ic in config.peripherals.i2c.items():
        if ic.dma:
            pname = inst.upper()
            if ic.dma.rx:
                requests.append((pname, "RX", "rx", "hdmarx", f"hdma_{pname.lower()}_rx", ic.dma.rx))
            if ic.dma.tx:
                requests.append((pname, "TX", "tx", "hdmatx", f"hdma_{pname.lower()}_tx", ic.dma.tx))

    for inst, adc in config.peripherals.adc.items():
        if adc.dma:
            pname = inst.upper()
            requests.append((pname, pname, "adc", "DMA_Handle", f"hdma_{pname.lower()}", adc.dma))

    if not requests:
        return []

    # Build lookup maps from chip.dma_channels
    by_instance: dict[str, ChipDmaChannel] = {}
    by_raw_name: dict[str, ChipDmaChannel] = {}
    for ch in chip.dma_channels:
        inst_macro, _ = _hal_dma_channel_names(series, ch)
        by_instance[inst_macro.upper()] = ch
        by_raw_name[ch.name.upper()] = ch

    used_instances: dict[str, str] = {}
    resolved_by_index: dict[int, ResolvedDma] = {}

    def _legal_candidates(periph: PeripheralInfo, signal: str) -> list[tuple[ChipDmaChannel, PeripheralDmaOption]]:
        matching_opts = [o for o in periph.dma_options if o.signal.upper() == signal.upper()]
        if not matching_opts:
            avail = sorted({o.signal for o in periph.dma_options})
            raise ValueError(
                f"Peripheral {periph.name} has no DMA option for signal '{signal}' on {chip.name}. "
                f"Available DMA signals: {', '.join(avail) or 'none'}"
            )
        candidates: list[tuple[ChipDmaChannel, PeripheralDmaOption]] = []
        for opt in matching_opts:
            if opt.channel:
                ch = by_raw_name.get(opt.channel.upper())
                if ch is not None:
                    candidates.append((ch, opt))
            elif opt.dmamux:
                for ch in chip.dma_channels:
                    if ch.dmamux and ch.dmamux.upper() == opt.dmamux.upper():
                        candidates.append((ch, opt))
        return candidates

    def _bind(idx: int, pname: str, sig: str, direction: str, link_member: str, handle: str, dcfg: DmaChannelConfig) -> None:
        periph = chip.get_peripheral(pname)
        candidates = _legal_candidates(periph, sig)
        if not candidates:
            raise ValueError(f"No compatible DMA channels found on {chip.name} for {pname}.{sig}")

        chosen_ch: ChipDmaChannel | None = None
        chosen_opt: PeripheralDmaOption | None = None

        if dcfg.stream:
            norm = _normalize_user_dma_name(series, dcfg.stream)
            for ch, opt in candidates:
                inst_macro, _ = _hal_dma_channel_names(series, ch)
                if inst_macro.upper() == norm.upper() or ch.name.upper() == dcfg.stream.upper():
                    chosen_ch, chosen_opt = ch, opt
                    break
            if chosen_ch is None or chosen_opt is None:
                valid = sorted({_hal_dma_channel_names(series, c)[0] for c, _ in candidates})
                raise ValueError(
                    f"DMA stream/channel '{dcfg.stream}' is not valid for {pname}.{sig} on {chip.name}. "
                    f"Valid options: {', '.join(valid)}"
                )
        else:
            for ch, opt in candidates:
                inst_macro, _ = _hal_dma_channel_names(series, ch)
                if inst_macro.upper() not in used_instances:
                    chosen_ch, chosen_opt = ch, opt
                    break
            if chosen_ch is None or chosen_opt is None:
                raise ValueError(f"No free DMA streams/channels left for {pname}.{sig} on {chip.name}")

        inst_macro, irq_upper = _hal_dma_channel_names(series, chosen_ch)
        owner = f"{pname}.{sig}"
        if inst_macro.upper() in used_instances:
            raise ValueError(
                f"DMA conflict on {inst_macro}: claimed by both '{used_instances[inst_macro.upper()]}' and '{owner}'"
            )
        used_instances[inst_macro.upper()] = owner

        resolved_by_index[idx] = ResolvedDma(
            owner_periph=pname,
            signal=sig,
            direction=direction,
            link_member=link_member,
            handle_name=handle,
            instance_macro=inst_macro,
            controller=chosen_ch.dma,
            irq_upper=irq_upper,
            request_int=chosen_opt.request,
            is_dmamux=chosen_opt.dmamux is not None,
            is_f4_stream=(series == "f4" and chosen_opt.dmamux is None and chosen_opt.request is not None),
            config=dcfg,
        )

    # Pass 1: explicit streams first
    for idx, item in enumerate(requests):
        if item[5].stream is not None:
            _bind(idx, *item)

    # Pass 2: auto-allocated streams
    for idx, item in enumerate(requests):
        if item[5].stream is None:
            _bind(idx, *item)

    return [resolved_by_index[i] for i in range(len(requests))]
