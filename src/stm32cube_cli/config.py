"""Pydantic v2 configuration schema and loader for stm32.toml."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_PIN_RE = re.compile(r"^P([A-K])([0-9]|1[0-5])$")


def normalize_pin_name(pin: str) -> str:
    """Validate and normalize a GPIO pin name like 'pa5' -> 'PA5'."""
    normalized = pin.strip().upper()
    if not _PIN_RE.match(normalized):
        raise ValueError(f"Invalid pin name '{pin}'; expected format P[A-K][0-15] (e.g. PA5, PC13)")
    return normalized


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProjectConfig(_StrictModel):
    """Top-level project metadata."""

    name: str = Field(min_length=1)
    mcu: str = Field(min_length=5)
    c_standard: str = "11"
    cpp: bool = False
    cxx_standard: str = "17"
    hal_version: str | None = None
    cmsis_version: str | None = None
    cmsis_device_version: str | None = None
    extra_hal_modules: list[str] = Field(default_factory=list)


class ClockConfig(_StrictModel):
    """System clock configuration and optional manual PLL/divider overrides."""

    source: Literal["hse", "hsi"]
    hse_hz: int | None = Field(default=None, gt=0)
    sysclk_hz: int | None = Field(default=None, gt=0)
    pwr_supply: Literal["ldo", "smps"] = "ldo"
    pllm: int | None = Field(default=None, ge=1)
    plln: int | None = Field(default=None, ge=1)
    pllp: int | None = Field(default=None, ge=1)
    pllq: int | None = Field(default=None, ge=1)
    pllr: int | None = Field(default=None, ge=1)
    ahb_div: int | None = Field(default=None, ge=1)
    apb1_div: int | None = Field(default=None, ge=1)
    apb2_div: int | None = Field(default=None, ge=1)
    flash_latency: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _check_clock_source_freq(self) -> "ClockConfig":
        if self.source == "hse" and self.hse_hz is None:
            raise ValueError(
                "clock.hse_hz is required when clock.source = 'hse' "
                "(specify external crystal frequency in Hz, e.g. hse_hz = 25000000)"
            )
        return self


class GpioPinConfig(_StrictModel):
    """Configuration for a standalone GPIO or EXTI pin."""

    pin: str
    mode: Literal["output_pp", "output_od", "input", "exti_rising", "exti_falling", "exti_both"] = "output_pp"
    pull: Literal["none", "up", "down"] = "none"
    speed: Literal["low", "medium", "high", "very_high"] = "low"
    initial: Literal["low", "high"] = "low"
    label: str | None = None
    irq_priority: int = Field(default=5, ge=0, le=15)

    @field_validator("pin")
    @classmethod
    def _validate_pin(cls, value: str) -> str:
        return normalize_pin_name(value)


class DmaChannelConfig(_StrictModel):
    """Configuration for a single DMA stream/channel binding."""

    stream: str | None = None
    mode: Literal["normal", "circular"] = "normal"
    priority: Literal["low", "medium", "high", "very_high"] = "low"
    data_width: Literal["byte", "halfword", "word"] = "byte"
    fifo: bool = False
    fifo_threshold: Literal["1quarter", "half", "3quarters", "full"] = "full"
    irq: bool = True
    irq_priority: int = Field(default=5, ge=0, le=15)

    @field_validator("stream")
    @classmethod
    def _normalize_stream(cls, value: str | None) -> str | None:
        return value.strip().upper() if value is not None else None


class PeripheralDmaConfig(_StrictModel):
    """RX/TX DMA bindings for a peripheral."""

    rx: DmaChannelConfig | None = None
    tx: DmaChannelConfig | None = None


class UartConfig(_StrictModel):
    """UART/USART peripheral configuration."""

    baud: int = Field(default=115200, gt=0)
    mode: Literal["tx_rx", "rx", "tx"] = "tx_rx"
    tx: str | None = None
    rx: str | None = None
    word_length: Literal[8, 9] = 8
    stop_bits: Literal[1, 2] = 1
    parity: Literal["none", "even", "odd"] = "none"
    irq: bool = False
    irq_priority: int = Field(default=5, ge=0, le=15)
    rs485_de: str | None = None
    rs485_polarity: Literal["high", "low"] = "high"
    dma: PeripheralDmaConfig | None = None

    @field_validator("tx", "rx", "rs485_de")
    @classmethod
    def _validate_pins(cls, value: str | None) -> str | None:
        return normalize_pin_name(value) if value is not None else None

    @model_validator(mode="after")
    def _check_mode_pins(self) -> "UartConfig":
        if self.mode in ("tx_rx", "tx") and not self.tx:
            raise ValueError(f"UART mode '{self.mode}' requires 'tx' pin")
        if self.mode in ("tx_rx", "rx") and not self.rx:
            raise ValueError(f"UART mode '{self.mode}' requires 'rx' pin")
        return self


class ConsoleConfig(_StrictModel):
    """Standard output (printf) redirection configuration."""

    target: str = "none"  # "none" | "itm" | UART instance name (e.g. "USART1")
    crlf: bool = True
    timeout_ms: int = Field(default=100, gt=0)


class SpiConfig(_StrictModel):
    """SPI peripheral configuration."""

    mode: Literal["master", "slave"] = "master"
    sck: str
    miso: str | None = None
    mosi: str | None = None
    prescaler: int | None = None
    max_freq_hz: int | None = Field(default=None, gt=0)
    cpol: Literal["low", "high"] = "low"
    cpha: Literal["1edge", "2edge"] = "1edge"
    data_size: Literal[8, 16] = 8
    irq: bool = False
    irq_priority: int = Field(default=5, ge=0, le=15)
    dma: PeripheralDmaConfig | None = None

    @field_validator("sck")
    @classmethod
    def _validate_sck(cls, value: str) -> str:
        return normalize_pin_name(value)

    @field_validator("miso", "mosi")
    @classmethod
    def _validate_optional_pins(cls, value: str | None) -> str | None:
        return normalize_pin_name(value) if value is not None else None

    @field_validator("prescaler")
    @classmethod
    def _validate_prescaler(cls, value: int | None) -> int | None:
        if value is not None and value not in (2, 4, 8, 16, 32, 64, 128, 256):
            raise ValueError("SPI prescaler must be a power of 2 between 2 and 256")
        return value

    @model_validator(mode="after")
    def _check_prescaler_or_freq(self) -> "SpiConfig":
        if self.prescaler is not None and self.max_freq_hz is not None:
            raise ValueError("Specify either SPI 'prescaler' or 'max_freq_hz', not both")
        return self


class I2cConfig(_StrictModel):
    """I2C peripheral configuration."""

    scl: str
    sda: str
    speed_hz: int = Field(default=100_000, gt=0)
    timing: int | None = Field(default=None, ge=0)
    irq: bool = False
    irq_priority: int = Field(default=5, ge=0, le=15)
    dma: PeripheralDmaConfig | None = None

    @field_validator("scl", "sda")
    @classmethod
    def _validate_pins(cls, value: str) -> str:
        return normalize_pin_name(value)


class TimConfig(_StrictModel):
    """Timer / PWM peripheral configuration."""

    prescaler: int | None = Field(default=None, ge=0, le=65535)
    period: int | None = Field(default=None, ge=1)
    freq_hz: float | None = Field(default=None, gt=0)
    channels: dict[int, str] = Field(default_factory=dict)
    irq: bool = False
    irq_priority: int = Field(default=5, ge=0, le=15)

    @field_validator("channels", mode="before")
    @classmethod
    def _coerce_channel_keys(cls, value: Any) -> dict[int, str]:
        if not isinstance(value, dict):
            raise ValueError("TIM channels must be a mapping of channel number to pin")
        result: dict[int, str] = {}
        for key, pin in value.items():
            ch = int(key)
            if ch not in (1, 2, 3, 4):
                raise ValueError(f"Unsupported timer channel {ch}; expected 1..4")
            result[ch] = normalize_pin_name(str(pin))
        return result

    @model_validator(mode="after")
    def _check_freq_or_manual(self) -> "TimConfig":
        if self.freq_hz is not None and (self.prescaler is not None or self.period is not None):
            raise ValueError("Specify either TIM 'freq_hz' or manual 'prescaler'/'period', not both")
        return self


class CanConfig(_StrictModel):
    """CAN / FDCAN peripheral configuration."""

    tx: str
    rx: str
    baud: int = Field(default=1_000_000, gt=0)
    prescaler: int | None = Field(default=None, ge=1)
    seg1: int | None = Field(default=None, ge=1)
    seg2: int | None = Field(default=None, ge=1)
    sjw: int = Field(default=1, ge=1)
    irq: bool = False
    irq_priority: int = Field(default=5, ge=0, le=15)

    @field_validator("tx", "rx")
    @classmethod
    def _validate_pins(cls, value: str) -> str:
        return normalize_pin_name(value)


class AdcConfig(_StrictModel):
    """ADC peripheral configuration."""

    channels: dict[int, str] = Field(default_factory=dict)
    resolution: Literal[12, 10, 8, 6] = 12
    continuous: bool | None = None
    dma: DmaChannelConfig | None = None

    @field_validator("channels", mode="before")
    @classmethod
    def _coerce_channel_keys(cls, value: Any) -> dict[int, str]:
        if not isinstance(value, dict):
            raise ValueError("ADC channels must be a mapping of channel number to pin")
        result: dict[int, str] = {}
        for key, pin in value.items():
            ch = int(key)
            if ch < 0 or ch > 20:
                raise ValueError(f"Unsupported ADC channel {ch}; expected 0..20")
            result[ch] = normalize_pin_name(str(pin))
        return result


class PeripheralsConfig(_StrictModel):
    """All configured peripherals."""

    gpio: dict[str, GpioPinConfig] = Field(default_factory=dict)
    uart: dict[str, UartConfig] = Field(default_factory=dict)
    spi: dict[str, SpiConfig] = Field(default_factory=dict)
    i2c: dict[str, I2cConfig] = Field(default_factory=dict)
    tim: dict[str, TimConfig] = Field(default_factory=dict)
    can: dict[str, CanConfig] = Field(default_factory=dict)
    adc: dict[str, AdcConfig] = Field(default_factory=dict)


class BuildConfig(_StrictModel):
    """CMake/GCC build options."""

    preset: str = "Debug"
    extra_cflags: list[str] = Field(default_factory=list)
    extra_defines: list[str] = Field(default_factory=list)
    use_printf_float: bool = False
    heap_size: int | None = Field(default=None, ge=0)
    stack_size: int = Field(default=0x1000, ge=256)


class FlashConfig(_StrictModel):
    """Flashing backend and probe defaults."""

    backend: Literal["auto", "probe-rs", "openocd", "pyocd", "dfu", "uart"] = "auto"
    probe: Literal["auto", "cmsis-dap", "stlink", "jlink"] = "auto"
    probe_id: str | None = None
    speed_khz: int = Field(default=4000, gt=0)
    address: int = Field(default=0x08000000, ge=0)
    port: str | None = None
    baud: int = Field(default=115200, gt=0)


class HalConfig(_StrictModel):
    """HAL timebase, cache, and RTOS integration settings."""

    timebase: str = "SysTick"
    timebase_irq_priority: int = Field(default=15, ge=0, le=15)
    rtos: Literal["none", "freertos"] = "none"
    enable_icache: bool = True
    enable_dcache: bool = True


class LinkerRegionConfig(_StrictModel):
    """Custom or overridden linker MEMORY region."""

    origin: int = Field(ge=0)
    size: int = Field(gt=0)
    kind: Literal["ram", "flash"] = "ram"
    cacheable: bool | None = None


class LinkerSectionConfig(_StrictModel):
    """Custom linker output section mapping."""

    region: str = Field(min_length=1)
    align: int = Field(default=4, ge=1)
    noload: bool = True
    zero_init: bool = False


class MpuRegionConfig(_StrictModel):
    """Declarative ARM Cortex-M MPU region configuration."""

    origin: int = Field(ge=0)
    size: int = Field(gt=0)
    cacheable: bool = False
    bufferable: bool = False
    shareable: bool = False
    exec: bool = False
    access: Literal["full", "ro", "none"] = "full"


class MpuConfig(_StrictModel):
    """MPU region declarations."""

    regions: dict[str, MpuRegionConfig] = Field(default_factory=dict)


class LinkerConfig(_StrictModel):
    """Linker script memory and section overrides."""

    primary_ram: str | None = None
    regions: dict[str, LinkerRegionConfig] = Field(default_factory=dict)
    sections: dict[str, LinkerSectionConfig] = Field(default_factory=dict)


class MonitorConfig(_StrictModel):
    """Serial monitor defaults."""

    port: str = "auto"
    baud: int = Field(default=115200, gt=0)
    timestamp: bool = False


class Stm32Config(_StrictModel):
    """Root configuration model for stm32.toml."""

    project: ProjectConfig
    clock: ClockConfig
    console: ConsoleConfig = Field(default_factory=ConsoleConfig)
    hal: HalConfig = Field(default_factory=HalConfig)
    linker: LinkerConfig = Field(default_factory=LinkerConfig)
    mpu: MpuConfig = Field(default_factory=MpuConfig)
    peripherals: PeripheralsConfig = Field(default_factory=PeripheralsConfig)
    build: BuildConfig = Field(default_factory=BuildConfig)
    flash: FlashConfig = Field(default_factory=FlashConfig)
    monitor: MonitorConfig = Field(default_factory=MonitorConfig)


def export_json_schema() -> dict[str, Any]:
    """Export JSON Schema (draft 2020-12) for editor validation/completion of stm32.toml."""
    schema = Stm32Config.model_json_schema()
    schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    schema["title"] = "stm32.toml Configuration Schema"
    return schema


def load_config(path: Path) -> Stm32Config:
    """Load and validate an stm32.toml file."""
    with path.open("rb") as handle:
        raw = tomllib.load(handle)
    return Stm32Config.model_validate(raw)
