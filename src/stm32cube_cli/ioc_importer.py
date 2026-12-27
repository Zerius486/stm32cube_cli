"""STM32CubeMX (.ioc) parser and one-shot importer to stm32.toml."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from stm32cube_cli.chip_db import ChipInfo, get_chip_info
from stm32cube_cli.clock_solver import solve_clock
from stm32cube_cli.config import (
    AdcConfig,
    BuildConfig,
    CanConfig,
    ClockConfig,
    DmaChannelConfig,
    GpioPinConfig,
    HalConfig,
    I2cConfig,
    PeripheralDmaConfig,
    PeripheralsConfig,
    ProjectConfig,
    SpiConfig,
    Stm32Config,
    TimConfig,
    UartConfig,
)
from stm32cube_cli.generator import (
    CAN_BAUD_TOLERANCE,
    _can_clock_hz,
    _find_exti_irq,
    init_project,
)

_PIN_PREFIX_RE = re.compile(r"^(P[A-K](?:1[0-5]|[0-9]))(?:$|[-_(])")
_ARITH_RE = re.compile(r"^\s*(0x[0-9a-fA-F]+|\d+)\s*([+-])\s*(0x[0-9a-fA-F]+|\d+)\s*$")


@dataclass(frozen=True)
class IocImportResult:
    config: Stm32Config
    toml_text: str
    warnings: list[str] = field(default_factory=list)
    summary: dict[str, Any] = field(default_factory=dict)


def _unescape_prop(text: str) -> str:
    """Unescape Java .properties backslash sequences."""
    out: list[str] = []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and i + 1 < len(text):
            nxt = text[i + 1]
            if nxt in (":", "=", " ", "\\", "#"):
                out.append(nxt)
                i += 2
                continue
            if nxt == "n":
                out.append("\n")
                i += 2
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def parse_ioc_file(path: Path) -> dict[str, str]:
    """Parse a CubeMX .ioc file into unescaped key-value pairs."""
    props: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith("!"):
            continue
        # Split on first unescaped '='
        idx = -1
        for i, ch in enumerate(line):
            if ch == "=" and (i == 0 or line[i - 1] != "\\"):
                idx = i
                break
        if idx < 0:
            continue
        key = _unescape_prop(line[:idx].strip())
        val = _unescape_prop(line[idx + 1 :].strip())
        props[key] = val
    return props


def _eval_int(raw: str | None, default: int) -> int:
    if raw is None or not raw.strip():
        return default
    s = raw.strip()
    m = _ARITH_RE.match(s)
    if m:
        lhs = int(m.group(1), 0)
        rhs = int(m.group(3), 0)
        return lhs + rhs if m.group(2) == "+" else lhs - rhs
    try:
        return int(float(s)) if "." in s and not s.startswith("0x") else int(s, 0)
    except ValueError:
        return default


def _parse_nvic_entry(val: str | None) -> tuple[bool, int]:
    """Parse CubeMX NVIC.<IRQ>=enabled:prio:subprio:... -> (enabled, priority)."""
    if not val:
        return False, 5
    parts = val.split(":")
    enabled = parts[0].strip().lower() == "true"
    prio = _eval_int(parts[1], 5) if len(parts) > 1 else 5
    prio = max(0, min(15, prio))
    return enabled, prio


def _extract_pin_signals(props: dict[str, str]) -> dict[str, dict[str, str]]:
    """Collect per-pin attributes keyed by normalized pin (e.g. 'PA15')."""
    # Resolve shared signals SH.<alias>.0 -> real signal
    shared: dict[str, str] = {}
    for k, v in props.items():
        if k.startswith("SH.") and k.endswith(".0"):
            alias = k[3:-2]
            shared[alias] = v

    pins: dict[str, dict[str, str]] = {}
    for k, v in props.items():
        if "." not in k:
            continue
        pin_raw, attr = k.split(".", 1)
        m = _PIN_PREFIX_RE.match(pin_raw)
        if not m:
            continue
        pin_name = m.group(1)
        entry = pins.setdefault(pin_name, {})
        if attr == "Signal" and v in shared:
            entry[attr] = shared[v]
        else:
            entry[attr] = v
    return pins


def _toml_str(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def render_stm32_toml(cfg: Stm32Config) -> str:
    """Serialize Stm32Config into clean, human-readable TOML."""
    lines: list[str] = []

    lines.append("[project]")
    lines.append(f"name = {_toml_str(cfg.project.name)}")
    lines.append(f"mcu = {_toml_str(cfg.project.mcu)}")
    lines.append(f"c_standard = {_toml_str(cfg.project.c_standard)}")
    lines.append(f"cpp = {'true' if cfg.project.cpp else 'false'}")
    if cfg.project.cpp and cfg.project.cxx_standard != "17":
        lines.append(f"cxx_standard = {_toml_str(cfg.project.cxx_standard)}")
    lines.append("")

    lines.append("[clock]")
    lines.append(f"source = {_toml_str(cfg.clock.source)}")
    if cfg.clock.hse_hz is not None:
        lines.append(f"hse_hz = {cfg.clock.hse_hz}")
    if cfg.clock.sysclk_hz is not None:
        lines.append(f"sysclk_hz = {cfg.clock.sysclk_hz}")
    lines.append(f"pwr_supply = {_toml_str(cfg.clock.pwr_supply)}")
    lines.append("")

    if cfg.console.target.lower() != "none":
        lines.append("[console]")
        lines.append(f"target = {_toml_str(cfg.console.target)}")
        if not cfg.console.crlf:
            lines.append("crlf = false")
        if cfg.console.timeout_ms != 100:
            lines.append(f"timeout_ms = {cfg.console.timeout_ms}")
        lines.append("")

    if cfg.hal.timebase != "SysTick" or cfg.hal.rtos != "none" or cfg.hal.timebase_irq_priority != 15:
        lines.append("[hal]")
        lines.append(f"timebase = {_toml_str(cfg.hal.timebase)}")
        lines.append(f"timebase_irq_priority = {cfg.hal.timebase_irq_priority}")
        lines.append(f"rtos = {_toml_str(cfg.hal.rtos)}")
        lines.append("")

    if cfg.linker.primary_ram or cfg.linker.regions or cfg.linker.sections:
        lines.append("[linker]")
        if cfg.linker.primary_ram:
            lines.append(f"primary_ram = {_toml_str(cfg.linker.primary_ram)}")
        for rname, rcfg in cfg.linker.regions.items():
            lines.append("")
            lines.append(f"[linker.regions.{rname}]")
            lines.append(f"origin = 0x{rcfg.origin:08X}")
            lines.append(f"size = {rcfg.size}")
            lines.append(f"kind = {_toml_str(rcfg.kind)}")
            if rcfg.cacheable is not None:
                lines.append(f"cacheable = {'true' if rcfg.cacheable else 'false'}")
        for sname, scfg in cfg.linker.sections.items():
            lines.append("")
            lines.append(f"[linker.sections.{sname}]")
            lines.append(f"region = {_toml_str(scfg.region)}")
            lines.append(f"align = {scfg.align}")
            lines.append(f"noload = {'true' if scfg.noload else 'false'}")
            if scfg.zero_init:
                lines.append("zero_init = true")
        lines.append("")

    def _emit_dma_block(prefix: str, d: DmaChannelConfig) -> None:
        lines.append(f"[{prefix}]")
        if d.stream:
            lines.append(f"stream = {_toml_str(d.stream)}")
        lines.append(f"mode = {_toml_str(d.mode)}")
        lines.append(f"priority = {_toml_str(d.priority)}")
        if d.data_width != "byte":
            lines.append(f"data_width = {_toml_str(d.data_width)}")
        if d.fifo:
            lines.append("fifo = true")
            lines.append(f"fifo_threshold = {_toml_str(d.fifo_threshold)}")
        lines.append(f"irq = {'true' if d.irq else 'false'}")
        if d.irq_priority != 5:
            lines.append(f"irq_priority = {d.irq_priority}")

    for name, g in cfg.peripherals.gpio.items():
        lines.append(f"[peripherals.gpio.{name}]")
        lines.append(f"pin = {_toml_str(g.pin)}")
        lines.append(f"mode = {_toml_str(g.mode)}")
        if g.pull != "none":
            lines.append(f"pull = {_toml_str(g.pull)}")
        if g.speed != "low":
            lines.append(f"speed = {_toml_str(g.speed)}")
        if g.initial != "low":
            lines.append(f"initial = {_toml_str(g.initial)}")
        if g.label:
            lines.append(f"label = {_toml_str(g.label)}")
        if g.irq_priority != 5:
            lines.append(f"irq_priority = {g.irq_priority}")
        lines.append("")

    for inst, u in cfg.peripherals.uart.items():
        lines.append(f"[peripherals.uart.{inst}]")
        lines.append(f"baud = {u.baud}")
        if u.mode != "tx_rx":
            lines.append(f"mode = {_toml_str(u.mode)}")
        if u.tx:
            lines.append(f"tx = {_toml_str(u.tx)}")
        if u.rx:
            lines.append(f"rx = {_toml_str(u.rx)}")
        if u.rs485_de:
            lines.append(f"rs485_de = {_toml_str(u.rs485_de)}")
            if u.rs485_polarity != "high":
                lines.append(f"rs485_polarity = {_toml_str(u.rs485_polarity)}")
        if u.word_length != 8:
            lines.append(f"word_length = {u.word_length}")
        if u.stop_bits != 1:
            lines.append(f"stop_bits = {u.stop_bits}")
        if u.parity != "none":
            lines.append(f"parity = {_toml_str(u.parity)}")
        lines.append(f"irq = {'true' if u.irq else 'false'}")
        if u.irq_priority != 5:
            lines.append(f"irq_priority = {u.irq_priority}")
        if u.dma and u.dma.rx:
            _emit_dma_block(f"peripherals.uart.{inst}.dma.rx", u.dma.rx)
        if u.dma and u.dma.tx:
            _emit_dma_block(f"peripherals.uart.{inst}.dma.tx", u.dma.tx)
        lines.append("")

    for inst, s in cfg.peripherals.spi.items():
        lines.append(f"[peripherals.spi.{inst}]")
        lines.append(f"mode = {_toml_str(s.mode)}")
        lines.append(f"sck = {_toml_str(s.sck)}")
        if s.miso:
            lines.append(f"miso = {_toml_str(s.miso)}")
        if s.mosi:
            lines.append(f"mosi = {_toml_str(s.mosi)}")
        if s.max_freq_hz is not None:
            lines.append(f"max_freq_hz = {s.max_freq_hz}")
        elif s.prescaler is not None:
            lines.append(f"prescaler = {s.prescaler}")
        lines.append(f"cpol = {_toml_str(s.cpol)}")
        lines.append(f"cpha = {_toml_str(s.cpha)}")
        lines.append(f"data_size = {s.data_size}")
        lines.append(f"irq = {'true' if s.irq else 'false'}")
        if s.irq_priority != 5:
            lines.append(f"irq_priority = {s.irq_priority}")
        if s.dma and s.dma.rx:
            _emit_dma_block(f"peripherals.spi.{inst}.dma.rx", s.dma.rx)
        if s.dma and s.dma.tx:
            _emit_dma_block(f"peripherals.spi.{inst}.dma.tx", s.dma.tx)
        lines.append("")

    for inst, ic in cfg.peripherals.i2c.items():
        lines.append(f"[peripherals.i2c.{inst}]")
        lines.append(f"scl = {_toml_str(ic.scl)}")
        lines.append(f"sda = {_toml_str(ic.sda)}")
        lines.append(f"speed_hz = {ic.speed_hz}")
        if ic.timing is not None:
            lines.append(f"timing = 0x{ic.timing:08X}")
        lines.append(f"irq = {'true' if ic.irq else 'false'}")
        if ic.irq_priority != 5:
            lines.append(f"irq_priority = {ic.irq_priority}")
        if ic.dma and ic.dma.rx:
            _emit_dma_block(f"peripherals.i2c.{inst}.dma.rx", ic.dma.rx)
        if ic.dma and ic.dma.tx:
            _emit_dma_block(f"peripherals.i2c.{inst}.dma.tx", ic.dma.tx)
        lines.append("")

    for inst, t in cfg.peripherals.tim.items():
        lines.append(f"[peripherals.tim.{inst}]")
        if t.freq_hz is not None:
            lines.append(f"freq_hz = {t.freq_hz}")
        else:
            if t.prescaler is not None:
                lines.append(f"prescaler = {t.prescaler}")
            if t.period is not None:
                lines.append(f"period = {t.period}")
        if t.channels:
            ch_str = ", ".join(f'{ch} = {_toml_str(pin)}' for ch, pin in sorted(t.channels.items()))
            lines.append(f"channels = {{ {ch_str} }}")
        lines.append(f"irq = {'true' if t.irq else 'false'}")
        if t.irq_priority != 5:
            lines.append(f"irq_priority = {t.irq_priority}")
        lines.append("")

    for inst, c in cfg.peripherals.can.items():
        lines.append(f"[peripherals.can.{inst}]")
        lines.append(f"tx = {_toml_str(c.tx)}")
        lines.append(f"rx = {_toml_str(c.rx)}")
        lines.append(f"baud = {c.baud}")
        if c.prescaler is not None:
            lines.append(f"prescaler = {c.prescaler}")
        if c.seg1 is not None:
            lines.append(f"seg1 = {c.seg1}")
        if c.seg2 is not None:
            lines.append(f"seg2 = {c.seg2}")
        lines.append(f"sjw = {c.sjw}")
        lines.append(f"irq = {'true' if c.irq else 'false'}")
        if c.irq_priority != 5:
            lines.append(f"irq_priority = {c.irq_priority}")
        lines.append("")

    for inst, a in cfg.peripherals.adc.items():
        lines.append(f"[peripherals.adc.{inst}]")
        lines.append(f"resolution = {a.resolution}")
        if a.continuous is not None:
            lines.append(f"continuous = {'true' if a.continuous else 'false'}")
        if a.channels:
            ch_str = ", ".join(f'{ch} = {_toml_str(pin)}' for ch, pin in sorted(a.channels.items()))
            lines.append(f"channels = {{ {ch_str} }}")
        if a.dma:
            _emit_dma_block(f"peripherals.adc.{inst}.dma", a.dma)
        lines.append("")

    lines.append("[build]")
    lines.append(f"preset = {_toml_str(cfg.build.preset)}")
    lines.append(f"use_printf_float = {'true' if cfg.build.use_printf_float else 'false'}")
    if cfg.build.heap_size is not None:
        lines.append(f"heap_size = 0x{cfg.build.heap_size:X}")
    lines.append(f"stack_size = 0x{cfg.build.stack_size:X}")
    lines.append("")

    lines.append("[flash]")
    lines.append(f"backend = {_toml_str(cfg.flash.backend)}")
    lines.append(f"probe = {_toml_str(cfg.flash.probe)}")
    lines.append(f"speed_khz = {cfg.flash.speed_khz}")
    lines.append("")

    lines.append("[monitor]")
    lines.append(f"port = {_toml_str(cfg.monitor.port)}")
    lines.append(f"baud = {cfg.monitor.baud}")

    return "\n".join(lines).rstrip() + "\n"


def _parse_dma_requests(props: dict[str, str], chip: ChipInfo) -> dict[tuple[str, str], DmaChannelConfig]:
    """Parse Dma.Request* entries into {(PERIPH, SIGNAL): DmaChannelConfig}."""
    count = _eval_int(props.get("Dma.RequestsNb"), 0)
    result: dict[tuple[str, str], DmaChannelConfig] = {}
    prio_map = {
        "DMA_PRIORITY_LOW": "low",
        "DMA_PRIORITY_MEDIUM": "medium",
        "DMA_PRIORITY_HIGH": "high",
        "DMA_PRIORITY_VERY_HIGH": "very_high",
    }
    width_map = {
        "DMA_PDATAALIGN_BYTE": "byte",
        "DMA_PDATAALIGN_HALFWORD": "halfword",
        "DMA_PDATAALIGN_WORD": "word",
    }
    thresh_map = {
        "DMA_FIFO_THRESHOLD_1QUARTERFULL": "1quarter",
        "DMA_FIFO_THRESHOLD_HALFFULL": "half",
        "DMA_FIFO_THRESHOLD_3QUARTERSFULL": "3quarters",
        "DMA_FIFO_THRESHOLD_FULL": "full",
    }

    for i in range(count):
        req_name = props.get(f"Dma.Request{i}", "").strip()
        if not req_name:
            continue
        prefix = f"Dma.{req_name}.{i}."
        stream = props.get(prefix + "Instance")
        mode = "circular" if props.get(prefix + "Mode") == "DMA_CIRCULAR" else "normal"
        priority = prio_map.get(props.get(prefix + "Priority", ""), "low")
        width = width_map.get(props.get(prefix + "PeriphDataAlignment", ""), "byte")
        fifo = props.get(prefix + "FIFOMode") == "DMA_FIFOMODE_ENABLE"
        fifo_thresh = thresh_map.get(props.get(prefix + "FIFOThreshold", ""), "full")

        irq_enabled = True
        irq_prio = 5
        if stream:
            nvic_key = f"NVIC.{stream}_IRQn"
            if nvic_key in props:
                irq_enabled, irq_prio = _parse_nvic_entry(props[nvic_key])

        dcfg = DmaChannelConfig(
            stream=stream,
            mode=mode,  # type: ignore[arg-type]
            priority=priority,  # type: ignore[arg-type]
            data_width=width,  # type: ignore[arg-type]
            fifo=fifo,
            fifo_threshold=fifo_thresh,  # type: ignore[arg-type]
            irq=irq_enabled,
            irq_priority=irq_prio,
        )

        # Parse request name like USART1_RX, SPI2_TX, ADC1
        if "_" in req_name:
            owner, sig = req_name.rsplit("_", 1)
            result[(owner.upper(), sig.upper())] = dcfg
        else:
            result[(req_name.upper(), req_name.upper())] = dcfg

    return result


def import_ioc(ioc_path: Path, chip_override: ChipInfo | None = None) -> IocImportResult:
    """Convert a CubeMX .ioc file into a validated Stm32Config + TOML text + warnings."""
    props = parse_ioc_file(ioc_path)
    warnings: list[str] = []

    raw_mcu = props.get("Mcu.Name") or props.get("Mcu.UserName") or props.get("ProjectManager.DeviceId")
    if not raw_mcu:
        raise ValueError(f"Could not determine MCU from {ioc_path} (missing Mcu.Name / DeviceId)")

    chip = chip_override or get_chip_info(raw_mcu)
    proj_name = (props.get("ProjectManager.ProjectName") or ioc_path.stem).strip()

    # Enabled IPs
    ip_nb = _eval_int(props.get("Mcu.IPNb"), 0)
    enabled_ips = {props[f"Mcu.IP{i}"].strip().upper() for i in range(ip_nb) if f"Mcu.IP{i}" in props}

    # Clock
    pll_src = props.get("RCC.PLLSourceVirtual", "")
    clock_source = "hsi" if "HSI" in pll_src.upper() else "hse"
    if clock_source == "hsi":
        hse_hz: int | None = None
    else:
        raw_hse = props.get("RCC.HSE_VALUE")
        if raw_hse is None or not raw_hse.strip():
            hse_hz = 25_000_000
            warnings.append(
                "RCC.HSE_VALUE missing in .ioc; defaulted hse_hz = 25000000 Hz — verify against your hardware schematic."
            )
        else:
            hse_hz = _eval_int(raw_hse, 25_000_000)
    sysclk_hz = _eval_int(props.get("RCC.SYSCLKFreq_VALUE") or props.get("RCC.CpuClockFreq_Value"), 0) or None
    clock_cfg = ClockConfig(source=clock_source, hse_hz=hse_hz, sysclk_hz=sysclk_hz)

    # HAL / RTOS
    timebase = props.get("NVIC.TimeBaseIP", "SysTick").strip() or "SysTick"
    tb_irq_key = f"NVIC.{props.get('NVIC.TimeBase', '')}"
    _, tb_prio = _parse_nvic_entry(props.get(tb_irq_key))
    if timebase == "SysTick":
        tb_prio = 15
    has_freertos = "FREERTOS" in enabled_ips or any(k.startswith("FREERTOS.") for k in props)
    rtos = "freertos" if has_freertos else "none"
    hal_cfg = HalConfig(timebase=timebase, timebase_irq_priority=tb_prio, rtos=rtos)

    if has_freertos:
        warnings.append("FreeRTOS detected in .ioc: link FreeRTOS sources in CMakeLists.txt (stm32cube_cli generates hal_timebase_tim.c and yields SysTick/PendSV/SVC).")

    heap_size = _eval_int(props.get("ProjectManager.HeapSize"), 0x400)
    stack_size = _eval_int(props.get("ProjectManager.StackSize"), 0x1000)
    build_cfg = BuildConfig(heap_size=heap_size, stack_size=stack_size)

    pins = _extract_pin_signals(props)
    dma_map = _parse_dma_requests(props, chip)

    # Collect signals by peripheral instance from pins
    periph_pins: dict[str, dict[str, str]] = {}
    gpios: dict[str, GpioPinConfig] = {}
    used_gpio_names: set[str] = set()
    unmigrated_pin_ips: set[str] = set()

    for pin_name, attrs in sorted(pins.items()):
        sig = attrs.get("Signal", "")
        if not sig:
            continue
        label = attrs.get("GPIO_Label")

        if sig in ("GPIO_Output", "GPIO_Input") or sig.startswith("GPIO_EXTI"):
            base_name = re.sub(r"[^a-zA-Z0-9_]", "_", (label or pin_name).lower()).strip("_") or pin_name.lower()
            if base_name[0].isdigit():
                base_name = f"pin_{base_name}"
            name = base_name
            suffix = 2
            while name in used_gpio_names:
                name = f"{base_name}_{suffix}"
                suffix += 1
            used_gpio_names.add(name)

            if sig == "GPIO_Output":
                mode = "output_od" if "OD" in attrs.get("GPIO_ModeDefaultOutputPP", "") else "output_pp"
            elif sig == "GPIO_Input":
                mode = "input"
            else:
                exti_mode = attrs.get("GPIO_ModeDefaultEXTI", "")
                if "RISING_FALLING" in exti_mode:
                    mode = "exti_both"
                elif "FALLING" in exti_mode:
                    mode = "exti_falling"
                else:
                    mode = "exti_rising"

            pupd_raw = attrs.get("GPIO_PuPd", "")
            pull = "up" if "PULLUP" in pupd_raw else ("down" if "PULLDOWN" in pupd_raw else "none")
            speed_raw = attrs.get("GPIO_Speed", "")
            if "VERY_HIGH" in speed_raw:
                speed = "very_high"
            elif "HIGH" in speed_raw:
                speed = "high"
            elif "MEDIUM" in speed_raw:
                speed = "medium"
            else:
                speed = "low"
            initial = "high" if attrs.get("PinState") == "GPIO_PIN_SET" else "low"

            exti_prio = 5
            if mode.startswith("exti_"):
                exti_irq = _find_exti_irq(chip, int(pin_name[2:]))
                if exti_irq and f"NVIC.{exti_irq}" in props:
                    _, exti_prio = _parse_nvic_entry(props[f"NVIC.{exti_irq}"])

            gpios[name] = GpioPinConfig(
                pin=pin_name,
                mode=mode,  # type: ignore[arg-type]
                pull=pull,  # type: ignore[arg-type]
                speed=speed,  # type: ignore[arg-type]
                initial=initial,  # type: ignore[arg-type]
                label=label,
                irq_priority=exti_prio,
            )
            continue

        # Peripheral signal mapping e.g. USART1_TX, UART5_RX, SPI2_SCK, FDCAN1_RX, S_TIM3_CH4, ADC1_IN0
        clean_sig = sig.removeprefix("S_")
        if "_" in clean_sig:
            inst, p_sig = clean_sig.split("_", 1)
            inst_up = inst.upper()
            if inst_up in enabled_ips or not enabled_ips:
                periph_pins.setdefault(inst_up, {})[p_sig.upper()] = pin_name
            elif inst_up.startswith(("OCTOSPI", "QUADSPI", "SDMMC", "FMC", "ETH", "USB")):
                unmigrated_pin_ips.add(inst_up)

    # UARTs
    uarts: dict[str, UartConfig] = {}
    for inst in sorted(k for k in enabled_ips if re.match(r"^U(S)?ART\d+$", k)):
        p_map = periph_pins.get(inst, {})
        tx_pin = p_map.get("TX")
        rx_pin = p_map.get("RX")
        if not tx_pin and not rx_pin:
            continue
        if tx_pin and rx_pin:
            umode = "tx_rx"
        elif rx_pin:
            umode = "rx"
        else:
            umode = "tx"

        baud = _eval_int(props.get(f"{inst}.BaudRate"), 115200)
        wl = 9 if "9B" in props.get(f"{inst}.WordLength", "") else 8
        sb = 2 if "2" in props.get(f"{inst}.StopBits", "") else 1
        par_raw = props.get(f"{inst}.Parity", "")
        parity = "even" if "EVEN" in par_raw else ("odd" if "ODD" in par_raw else "none")
        irq_en, irq_prio = _parse_nvic_entry(props.get(f"NVIC.{inst}_IRQn"))
        dma_rx = dma_map.get((inst, "RX"))
        dma_tx = dma_map.get((inst, "TX"))
        dma_cfg = PeripheralDmaConfig(rx=dma_rx, tx=dma_tx) if (dma_rx or dma_tx) else None

        uarts[inst] = UartConfig(
            baud=baud,
            mode=umode,  # type: ignore[arg-type]
            tx=tx_pin,
            rx=rx_pin,
            word_length=wl,  # type: ignore[arg-type]
            stop_bits=sb,  # type: ignore[arg-type]
            parity=parity,  # type: ignore[arg-type]
            irq=irq_en,
            irq_priority=irq_prio,
            rs485_de=p_map.get("DE"),
            dma=dma_cfg,
        )

    # SPIs
    spis: dict[str, SpiConfig] = {}
    for inst in sorted(k for k in enabled_ips if re.match(r"^SPI\d+$", k)):
        p_map = periph_pins.get(inst, {})
        sck = p_map.get("SCK")
        if not sck:
            continue
        presc = _eval_int(props.get(f"{inst}.BaudRatePrescaler", "").split("_")[-1], 16)
        if presc not in (2, 4, 8, 16, 32, 64, 128, 256):
            presc = 16
        cpol = "high" if "HIGH" in props.get(f"{inst}.CLKPolarity", "") else "low"
        cpha = "2edge" if "2EDGE" in props.get(f"{inst}.CLKPhase", "") else "1edge"
        dsize = 16 if "16BIT" in props.get(f"{inst}.DataSize", "") else 8
        smode = "slave" if "SLAVE" in props.get(f"{inst}.Mode", "") else "master"
        irq_en, irq_prio = _parse_nvic_entry(props.get(f"NVIC.{inst}_IRQn"))
        dma_rx = dma_map.get((inst, "RX"))
        dma_tx = dma_map.get((inst, "TX"))
        dma_cfg = PeripheralDmaConfig(rx=dma_rx, tx=dma_tx) if (dma_rx or dma_tx) else None

        spis[inst] = SpiConfig(
            mode=smode,  # type: ignore[arg-type]
            sck=sck,
            miso=p_map.get("MISO"),
            mosi=p_map.get("MOSI"),
            prescaler=presc,
            cpol=cpol,  # type: ignore[arg-type]
            cpha=cpha,  # type: ignore[arg-type]
            data_size=dsize,  # type: ignore[arg-type]
            irq=irq_en,
            irq_priority=irq_prio,
            dma=dma_cfg,
        )

    # I2Cs
    i2cs: dict[str, I2cConfig] = {}
    for inst in sorted(k for k in enabled_ips if re.match(r"^I2C\d+$", k)):
        p_map = periph_pins.get(inst, {})
        scl = p_map.get("SCL")
        sda = p_map.get("SDA")
        if not scl or not sda:
            continue
        speed_hz = _eval_int(props.get(f"{inst}.ClockSpeed"), 100_000)
        timing_raw = props.get(f"{inst}.Timing")
        timing = _eval_int(timing_raw, 0) if timing_raw else None
        irq_ev, ev_prio = _parse_nvic_entry(props.get(f"NVIC.{inst}_EV_IRQn"))
        irq_er, er_prio = _parse_nvic_entry(props.get(f"NVIC.{inst}_ER_IRQn"))
        if irq_ev and irq_er:
            irq_prio = min(ev_prio, er_prio)
        elif irq_ev:
            irq_prio = ev_prio
        elif irq_er:
            irq_prio = er_prio
        else:
            irq_prio = 5
        dma_rx = dma_map.get((inst, "RX"))
        dma_tx = dma_map.get((inst, "TX"))
        dma_cfg = PeripheralDmaConfig(rx=dma_rx, tx=dma_tx) if (dma_rx or dma_tx) else None

        i2cs[inst] = I2cConfig(
            scl=scl,
            sda=sda,
            speed_hz=speed_hz,
            timing=timing,
            irq=irq_ev or irq_er,
            irq_priority=irq_prio,
            dma=dma_cfg,
        )

    # TIMs (excluding HAL timebase)
    tims: dict[str, TimConfig] = {}
    for inst in sorted(k for k in enabled_ips if re.match(r"^TIM\d+$", k)):
        if inst == timebase.upper():
            continue
        p_map = periph_pins.get(inst, {})
        channels: dict[int, str] = {}
        for ch in (1, 2, 3, 4):
            if f"CH{ch}" in p_map:
                channels[ch] = p_map[f"CH{ch}"]
        prescaler = _eval_int(props.get(f"{inst}.Prescaler"), 0)
        period = max(1, _eval_int(props.get(f"{inst}.Period"), 999))
        pinfo = chip.peripherals.get(inst)
        irq_base = (pinfo.interrupts.get("UP") or pinfo.interrupts.get("GLOBAL") or inst) if pinfo else inst
        irq_en, irq_prio = _parse_nvic_entry(props.get(f"NVIC.{irq_base}_IRQn"))
        tims[inst] = TimConfig(
            prescaler=prescaler,
            period=period,
            channels=channels,
            irq=irq_en,
            irq_priority=irq_prio,
        )

    # CAN / FDCAN
    cans: dict[str, CanConfig] = {}
    for inst in sorted(k for k in enabled_ips if re.match(r"^(?:FD)?CAN\d*$", k)):
        p_map = periph_pins.get(inst, {})
        tx_pin = p_map.get("TX")
        rx_pin = p_map.get("RX")
        if not tx_pin or not rx_pin:
            continue
        is_fdcan = inst.startswith("FDCAN")
        baud = _eval_int(props.get(f"{inst}.CalculateBaudRateNominal"), 1_000_000)
        presc = _eval_int(props.get(f"{inst}.NominalPrescaler"), 0) or None if is_fdcan else None
        seg1 = _eval_int(props.get(f"{inst}.NominalTimeSeg1"), 0) or None if is_fdcan else None
        seg2 = _eval_int(props.get(f"{inst}.NominalTimeSeg2"), 0) or None if is_fdcan else None
        sjw = _eval_int(props.get(f"{inst}.NominalSyncJumpWidth"), 1) if is_fdcan else 1
        irq_key = f"NVIC.{inst}_IT0_IRQn" if is_fdcan else f"NVIC.{inst}_RX0_IRQn"
        irq_en, irq_prio = _parse_nvic_entry(props.get(irq_key))
        cans[inst] = CanConfig(
            tx=tx_pin,
            rx=rx_pin,
            baud=baud,
            prescaler=presc,
            seg1=seg1,
            seg2=seg2,
            sjw=sjw,
            irq=irq_en,
            irq_priority=irq_prio,
        )

    # Warn if imported manual CAN timing deviates from solved default clock
    try:
        solved_clk = solve_clock(chip, clock_cfg)
    except ValueError:
        solved_clk = None
    if solved_clk is not None:
        for inst, c in cans.items():
            if c.prescaler is not None and c.seg1 is not None and c.seg2 is not None:
                is_fdcan = inst.startswith("FDCAN")
                can_clk_hz, clk_src = _can_clock_hz(solved_clk, is_fdcan, chip.series)
                actual_baud = can_clk_hz / (c.prescaler * (1 + c.seg1 + c.seg2))
                rel_err = abs(actual_baud - c.baud) / c.baud
                if rel_err > CAN_BAUD_TOLERANCE:
                    err_pct = (actual_baud - c.baud) / c.baud * 100.0
                    warnings.append(
                        f"{inst} manual timing (prescaler={c.prescaler}, seg1={c.seg1}, seg2={c.seg2}) "
                        f"produces {actual_baud:.2f} bps on {clk_src}={can_clk_hz / 1e6:.3f} MHz "
                        f"({err_pct:+.2f}% vs baud={c.baud}); remove manual timing or set [clock].pllq."
                    )

    # ADCs
    adcs: dict[str, AdcConfig] = {}
    for inst in sorted(k for k in enabled_ips if re.match(r"^ADC\d+$", k)):
        p_map = periph_pins.get(inst, {})
        channels: dict[int, str] = {}
        for sig_name, pin in p_map.items():
            m = re.match(r"^INP?(\d+)$", sig_name)
            if m:
                channels[int(m.group(1))] = pin
        if not channels:
            continue
        adcs[inst] = AdcConfig(channels=channels, dma=dma_map.get((inst, inst)))

    # Additional warnings for unmigrated IPs / features
    ignored_sys = {
        "RCC",
        "SYS",
        "NVIC",
        "DMA",
        "MEMORYMAP",
        "DEBUG",
        "FREERTOS",
    }
    handled = set(uarts) | set(spis) | set(i2cs) | set(tims) | set(cans) | set(adcs) | {timebase.upper()}
    for ip in sorted(enabled_ips):
        if ip in ignored_sys or ip in handled:
            continue
        if ip.startswith("CORTEX_"):
            warnings.append(f"{ip} MPU/Cache settings in .ioc are not auto-generated; call MPU_Config() in user startup if needed.")
        else:
            warnings.append(f"Peripheral '{ip}' from .ioc is not supported by stm32cube_cli generator yet.")

    if unmigrated_pin_ips:
        warnings.append(f"Pin-mapped inactive peripheral(s) skipped: {', '.join(sorted(unmigrated_pin_ips))}")

    if any(k.startswith("RCC.DIVM2") or k.startswith("RCC.DIVM3") for k in props):
        warnings.append("Custom PLL2/PLL3 peripheral clock settings detected in .ioc; verify peripheral kernel clocks if customized.")

    cfg = Stm32Config(
        project=ProjectConfig(name=proj_name, mcu=chip.name),
        clock=clock_cfg,
        hal=hal_cfg,
        peripherals=PeripheralsConfig(
            gpio=gpios,
            uart=uarts,
            spi=spis,
            i2c=i2cs,
            tim=tims,
            can=cans,
            adc=adcs,
        ),
        build=build_cfg,
    )

    toml_text = render_stm32_toml(cfg)
    summary = {
        "mcu": chip.name,
        "gpio": len(gpios),
        "uart": len(uarts),
        "spi": len(spis),
        "i2c": len(i2cs),
        "tim": len(tims),
        "can": len(cans),
        "adc": len(adcs),
        "dma": len(dma_map),
        "timebase": timebase,
        "rtos": rtos,
    }
    return IocImportResult(config=cfg, toml_text=toml_text, warnings=warnings, summary=summary)


def import_ioc_to_dir(
    ioc_path: Path,
    output_toml: Path | None = None,
    init_dir: Path | None = None,
    force: bool = False,
) -> IocImportResult:
    """Import an .ioc file to stm32.toml or scaffold a complete buildable project in init_dir."""
    res = import_ioc(ioc_path)

    if init_dir is not None:
        target = init_dir.resolve()
        init_project(
            target_dir=target,
            name=res.config.project.name,
            mcu=res.config.project.mcu,
            clock_source=res.config.clock.source,
            hse_hz=res.config.clock.hse_hz,
            sysclk_hz=res.config.clock.sysclk_hz,
            force=force,
        )
        (target / "stm32.toml").write_text(res.toml_text, encoding="utf-8")
        return res

    dest = (output_toml or Path("stm32.toml")).resolve()
    if dest.exists() and not force:
        raise FileExistsError(f"Output file already exists: {dest} (use --force to overwrite)")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(res.toml_text, encoding="utf-8")
    return res
