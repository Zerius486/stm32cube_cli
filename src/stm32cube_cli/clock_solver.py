"""Deterministic PLL and bus clock solver for STM32 microcontrollers."""

from __future__ import annotations

from dataclasses import dataclass

from stm32cube_cli.chip_db import ChipInfo
from stm32cube_cli.config import ClockConfig


@dataclass(frozen=True)
class ClockSolution:
    series: str
    source: str  # "hse" | "hsi"
    hse_hz: int | None
    input_hz: int
    sysclk_hz: int
    hclk_hz: int
    pclk1_hz: int
    pclk2_hz: int
    pllm: int
    plln: int
    pllp: int
    pllq: int
    pllr: int
    ahb_div: int
    apb1_div: int
    apb2_div: int
    apb3_div: int
    apb4_div: int
    flash_latency: int
    vos_scale: str
    pllrge: str = ""
    pllvcosel: str = ""
    hse_prediv: int = 1
    pllmul: int = 1
    pwr_supply: str = "ldo"
    error_hz: int = 0
    is_fallback_hsi: bool = False


def _default_target_sysclk(chip: ChipInfo) -> int:
    name = chip.name.upper()
    s = chip.series
    if s == "h7":
        if any(name.startswith(p) for p in ("STM32H7A", "STM32H7B")):
            return 280_000_000
        return 480_000_000
    if s == "f4":
        if any(name.startswith(p) for p in ("STM32F42", "STM32F43")):
            return 180_000_000
        if name.startswith("STM32F401"):
            return 84_000_000
        if name.startswith("STM32F411"):
            return 100_000_000
        if name.startswith("STM32F446"):
            return 180_000_000
        return 168_000_000
    if s == "g4":
        return 170_000_000
    if s == "f1":
        return 72_000_000
    return 16_000_000


def _solve_h7(chip: ChipInfo, cfg: ClockConfig) -> ClockSolution:
    if cfg.source == "hse":
        if cfg.hse_hz is None:
            raise ValueError("clock.hse_hz is required when clock.source = 'hse'")
        input_hz = cfg.hse_hz
    else:
        input_hz = 64_000_000
    target = cfg.sysclk_hz or _default_target_sysclk(chip)
    is_h72x_73x = any(chip.name.upper().startswith(p) for p in ("STM32H72", "STM32H73"))
    max_vco = 960_000_000
    min_vco = 192_000_000
    max_hclk = 275_000_000 if is_h72x_73x else 240_000_000

    best: tuple[int, int, int, int, int, int] | None = None
    m_range = [cfg.pllm] if cfg.pllm is not None else range(1, 64)
    n_range = [cfg.plln] if cfg.plln is not None else range(4, 513)
    if cfg.pllp is not None:
        p_choices = [cfg.pllp]
    else:
        p_choices = [1, 2, 4, 6, 8] if is_h72x_73x else [2, 4, 6, 8]

    for pllm in m_range:
        vco_in = input_hz / pllm
        if not (1_000_000 <= vco_in <= 16_000_000):
            continue
        for pllp in p_choices:
            if not is_h72x_73x and (pllp < 2 or pllp % 2 != 0):
                continue
            ideal_n = round(target * pllp / vco_in)
            n_candidates = n_range if cfg.plln is not None else range(max(4, ideal_n - 2), min(512, ideal_n + 2) + 1)
            for plln in n_candidates:
                vco_out = vco_in * plln
                if not (min_vco <= vco_out <= max_vco):
                    continue
                sysclk = int(round(vco_out / pllp))
                if sysclk > (550_000_000 if is_h72x_73x else 480_000_000):
                    continue
                err = abs(sysclk - target)
                # Prefer exact match, higher VCO input (lower jitter), lower M
                score = (err, -int(vco_in), pllm, pllp)
                if best is None or score < best[:4]:
                    best = (*score, plln, sysclk)
                if err == 0 and vco_in >= 8_000_000:
                    break
            if best is not None and best[0] == 0 and -best[1] >= 8_000_000:
                break

    if best is None:
        raise ValueError(f"Could not find valid STM32H7 PLL configuration for input={input_hz} Hz, target={target} Hz")

    err, neg_vco_in, pllm, pllp, plln, sysclk = best
    vco_in = -neg_vco_in
    vco_out = int(vco_in * plln)

    if vco_in < 2_000_000:
        pllrge = "RCC_PLL1VCIRANGE_0"
    elif vco_in < 4_000_000:
        pllrge = "RCC_PLL1VCIRANGE_1"
    elif vco_in < 8_000_000:
        pllrge = "RCC_PLL1VCIRANGE_2"
    else:
        pllrge = "RCC_PLL1VCIRANGE_3"

    ahb_div = cfg.ahb_div if cfg.ahb_div is not None else (2 if sysclk > max_hclk else 1)
    hclk = sysclk // ahb_div
    apb1_div = cfg.apb1_div if cfg.apb1_div is not None else (2 if hclk > 137_500_000 else 1)
    apb2_div = cfg.apb2_div if cfg.apb2_div is not None else (2 if hclk > 137_500_000 else 1)
    apb3_div = apb1_div
    apb4_div = apb1_div

    pllq = cfg.pllq if cfg.pllq is not None else max(2, min(128, round(vco_out / 80_000_000)))
    pllr = cfg.pllr if cfg.pllr is not None else 2

    if cfg.flash_latency is not None:
        flash_latency = cfg.flash_latency
    elif hclk <= 70_000_000:
        flash_latency = 1
    elif hclk <= 140_000_000:
        flash_latency = 2
    elif hclk <= 210_000_000 or is_h72x_73x:
        flash_latency = 3
    else:
        flash_latency = 4

    vos_scale = "PWR_REGULATOR_VOLTAGE_SCALE0" if sysclk > 400_000_000 else "PWR_REGULATOR_VOLTAGE_SCALE1"

    return ClockSolution(
        series="h7",
        source=cfg.source,
        hse_hz=cfg.hse_hz,
        input_hz=input_hz,
        sysclk_hz=sysclk,
        hclk_hz=hclk,
        pclk1_hz=hclk // apb1_div,
        pclk2_hz=hclk // apb2_div,
        pllm=pllm,
        plln=plln,
        pllp=pllp,
        pllq=pllq,
        pllr=pllr,
        ahb_div=ahb_div,
        apb1_div=apb1_div,
        apb2_div=apb2_div,
        apb3_div=apb3_div,
        apb4_div=apb4_div,
        flash_latency=flash_latency,
        vos_scale=vos_scale,
        pllrge=pllrge,
        pllvcosel="RCC_PLL1VCOWIDE",
        pwr_supply=cfg.pwr_supply,
        error_hz=err,
    )


def _solve_f4(chip: ChipInfo, cfg: ClockConfig) -> ClockSolution:
    if cfg.source == "hse":
        if cfg.hse_hz is None:
            raise ValueError("clock.hse_hz is required when clock.source = 'hse'")
        input_hz = cfg.hse_hz
    else:
        input_hz = 16_000_000
    target = cfg.sysclk_hz or _default_target_sysclk(chip)
    max_sysclk = _default_target_sysclk(chip)
    max_apb1 = 45_000_000 if max_sysclk >= 180_000_000 else 42_000_000
    max_apb2 = 90_000_000 if max_sysclk >= 180_000_000 else 84_000_000

    best: tuple[int, int, int, int, int, int, int] | None = None
    m_range = [cfg.pllm] if cfg.pllm is not None else range(2, 64)
    p_choices = [cfg.pllp] if cfg.pllp is not None else [2, 4, 6, 8]
    q_choices = [cfg.pllq] if cfg.pllq is not None else list(range(2, 16))

    for pllm in m_range:
        vco_in = input_hz / pllm
        if not (1_000_000 <= vco_in <= 2_000_000):
            continue
        for pllp in p_choices:
            ideal_n = round(target * pllp / vco_in)
            n_candidates = [cfg.plln] if cfg.plln is not None else range(max(50, ideal_n - 2), min(432, ideal_n + 2) + 1)
            for plln in n_candidates:
                vco_out = vco_in * plln
                if not (100_000_000 <= vco_out <= 432_000_000):
                    continue
                sysclk = int(round(vco_out / pllp))
                if sysclk > max_sysclk:
                    continue
                err = abs(sysclk - target)
                # Choose PLLQ closest to 48 MHz (USB)
                best_q = min(q_choices, key=lambda q: abs(vco_out / q - 48_000_000))
                usb_err = int(abs(vco_out / best_q - 48_000_000))
                # Prefer 2 MHz VCO input if possible
                score = (err, usb_err, abs(int(vco_in) - 2_000_000), pllm, pllp)
                if best is None or score < best[:5]:
                    best = (*score, plln, best_q, sysclk)

    if best is None:
        raise ValueError(f"Could not find valid STM32F4 PLL configuration for input={input_hz} Hz, target={target} Hz")

    err, _, _, pllm, pllp, plln, pllq, sysclk = best
    ahb_div = cfg.ahb_div or 1
    hclk = sysclk // ahb_div

    def _pick_apb_div(limit: int, manual: int | None) -> int:
        if manual is not None:
            return manual
        for div in (1, 2, 4, 8, 16):
            if hclk // div <= limit:
                return div
        return 16

    apb1_div = _pick_apb_div(max_apb1, cfg.apb1_div)
    apb2_div = _pick_apb_div(max_apb2, cfg.apb2_div)
    flash_latency = cfg.flash_latency if cfg.flash_latency is not None else min(5, max(0, (hclk - 1) // 30_000_000))

    return ClockSolution(
        series="f4",
        source=cfg.source,
        hse_hz=cfg.hse_hz,
        input_hz=input_hz,
        sysclk_hz=sysclk,
        hclk_hz=hclk,
        pclk1_hz=hclk // apb1_div,
        pclk2_hz=hclk // apb2_div,
        pllm=pllm,
        plln=plln,
        pllp=pllp,
        pllq=pllq,
        pllr=2,
        ahb_div=ahb_div,
        apb1_div=apb1_div,
        apb2_div=apb2_div,
        apb3_div=1,
        apb4_div=1,
        flash_latency=flash_latency,
        vos_scale="PWR_REGULATOR_VOLTAGE_SCALE1",
        error_hz=err,
    )


def _solve_g4(chip: ChipInfo, cfg: ClockConfig) -> ClockSolution:
    if cfg.source == "hse":
        if cfg.hse_hz is None:
            raise ValueError("clock.hse_hz is required when clock.source = 'hse'")
        input_hz = cfg.hse_hz
    else:
        input_hz = 16_000_000
    target = cfg.sysclk_hz or _default_target_sysclk(chip)
    best: tuple[int, int, int, int, int, int] | None = None

    m_range = [cfg.pllm] if cfg.pllm is not None else range(1, 17)
    r_choices = [cfg.pllr] if cfg.pllr is not None else [2, 4, 6, 8]

    for pllm in m_range:
        vco_in = input_hz / pllm
        if not (2_660_000 <= vco_in <= 16_000_000):
            continue
        for pllr in r_choices:
            ideal_n = round(target * pllr / vco_in)
            n_candidates = [cfg.plln] if cfg.plln is not None else range(max(8, ideal_n - 2), min(127, ideal_n + 2) + 1)
            for plln in n_candidates:
                vco_out = vco_in * plln
                if not (96_000_000 <= vco_out <= 344_000_000):
                    continue
                sysclk = int(round(vco_out / pllr))
                if sysclk > 170_000_000:
                    continue
                err = abs(sysclk - target)
                score = (err, -int(vco_in), pllm, pllr)
                if best is None or score < best[:4]:
                    best = (*score, plln, sysclk)

    if best is None:
        raise ValueError(f"Could not find valid STM32G4 PLL configuration for input={input_hz} Hz, target={target} Hz")

    err, _, pllm, pllr, plln, sysclk = best
    ahb_div = cfg.ahb_div or 1
    hclk = sysclk // ahb_div
    apb1_div = cfg.apb1_div or 1
    apb2_div = cfg.apb2_div or 1

    if cfg.flash_latency is not None:
        flash_latency = cfg.flash_latency
    elif hclk <= 34_000_000:
        flash_latency = 0
    elif hclk <= 68_000_000:
        flash_latency = 1
    elif hclk <= 102_000_000:
        flash_latency = 2
    elif hclk <= 136_000_000:
        flash_latency = 3
    else:
        flash_latency = 4

    vos_scale = "PWR_REGULATOR_VOLTAGE_SCALE1_BOOST" if sysclk > 150_000_000 else "PWR_REGULATOR_VOLTAGE_SCALE1"

    return ClockSolution(
        series="g4",
        source=cfg.source,
        hse_hz=cfg.hse_hz,
        input_hz=input_hz,
        sysclk_hz=sysclk,
        hclk_hz=hclk,
        pclk1_hz=hclk // apb1_div,
        pclk2_hz=hclk // apb2_div,
        pllm=pllm,
        plln=plln,
        pllp=2,
        pllq=2,
        pllr=pllr,
        ahb_div=ahb_div,
        apb1_div=apb1_div,
        apb2_div=apb2_div,
        apb3_div=1,
        apb4_div=1,
        flash_latency=flash_latency,
        vos_scale=vos_scale,
        error_hz=err,
    )


def _solve_f1(chip: ChipInfo, cfg: ClockConfig) -> ClockSolution:
    source = cfg.source
    if source == "hsi":
        # HSI/2 = 4 MHz, max SYSCLK = 64 MHz on F1
        target = min(cfg.sysclk_hz or 64_000_000, 64_000_000)
        prediv_options = [2]
        base_hz = 8_000_000
    else:
        target = min(cfg.sysclk_hz or 72_000_000, 72_000_000)
        prediv_options = [1, 2]
        if cfg.hse_hz is None:
            raise ValueError("clock.hse_hz is required when clock.source = 'hse'")
        base_hz = cfg.hse_hz

    best: tuple[int, int, int, int] | None = None
    for prediv in prediv_options:
        pll_in = base_hz / prediv
        for mul in range(2, 17):
            sysclk = int(round(pll_in * mul))
            if sysclk > 72_000_000:
                continue
            err = abs(sysclk - target)
            score = (err, prediv, mul)
            if best is None or score < best[:3]:
                best = (*score, sysclk)

    if best is None:
        raise ValueError(f"Could not find valid STM32F1 PLL configuration for input={base_hz} Hz, target={target} Hz")

    err, prediv, pllmul, sysclk = best
    ahb_div = cfg.ahb_div or 1
    hclk = sysclk // ahb_div
    apb1_div = cfg.apb1_div if cfg.apb1_div is not None else (2 if hclk > 36_000_000 else 1)
    apb2_div = cfg.apb2_div or 1

    if cfg.flash_latency is not None:
        flash_latency = cfg.flash_latency
    elif hclk <= 24_000_000:
        flash_latency = 0
    elif hclk <= 48_000_000:
        flash_latency = 1
    else:
        flash_latency = 2

    return ClockSolution(
        series="f1",
        source=source,
        hse_hz=cfg.hse_hz,
        input_hz=base_hz,
        sysclk_hz=sysclk,
        hclk_hz=hclk,
        pclk1_hz=hclk // apb1_div,
        pclk2_hz=hclk // apb2_div,
        pllm=1,
        plln=1,
        pllp=1,
        pllq=1,
        pllr=1,
        ahb_div=ahb_div,
        apb1_div=apb1_div,
        apb2_div=apb2_div,
        apb3_div=1,
        apb4_div=1,
        flash_latency=flash_latency,
        vos_scale="",
        hse_prediv=prediv,
        pllmul=pllmul,
        error_hz=err,
    )


def solve_clock(chip: ChipInfo, cfg: ClockConfig) -> ClockSolution:
    """Solve PLL and bus clock dividers for the given chip and clock configuration."""
    s = chip.series
    if s == "h7":
        return _solve_h7(chip, cfg)
    if s == "f4":
        return _solve_f4(chip, cfg)
    if s == "g4":
        return _solve_g4(chip, cfg)
    if s == "f1":
        return _solve_f1(chip, cfg)

    # Generic HSI fallback for other STM32 families
    return ClockSolution(
        series=s,
        source="hsi",
        hse_hz=cfg.hse_hz,
        input_hz=16_000_000,
        sysclk_hz=16_000_000,
        hclk_hz=16_000_000,
        pclk1_hz=16_000_000,
        pclk2_hz=16_000_000,
        pllm=1,
        plln=1,
        pllp=1,
        pllq=1,
        pllr=1,
        ahb_div=1,
        apb1_div=1,
        apb2_div=1,
        apb3_div=1,
        apb4_div=1,
        flash_latency=0,
        vos_scale="",
        is_fallback_hsi=True,
    )
