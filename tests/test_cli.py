"""Tests for CLI output formatting, Rich markup escaping, and check command."""

from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from stm32cube_cli import cli as cli_mod
from stm32cube_cli.config import ClockConfig, ProjectConfig, Stm32Config
from stm32cube_cli.clock_solver import solve_clock
from stm32cube_cli.chip_db import ChipInfo, MemoryRegion
from stm32cube_cli.flasher import ProbeSummary
from stm32cube_cli.generator import CheckResult
from stm32cube_cli.ioc_importer import IocImportResult

runner = CliRunner()


def test_gen_error_escapes_rich_markup(tmp_path: Path, monkeypatch) -> None:
    def _boom(root: Path, refresh_packs: bool = False, offline: bool = False):
        raise ValueError("FDCAN1 timing mismatch; fix by adjusting [clock] / pllq values")

    monkeypatch.setattr(cli_mod, "generate_project", _boom)
    result = runner.invoke(cli_mod.app, ["gen", "--dir", str(tmp_path)])
    assert result.exit_code == 1
    assert "[clock]" in result.output


def test_import_ioc_warnings_escape_rich_markup(tmp_path: Path, monkeypatch) -> None:
    ioc_file = tmp_path / "board.ioc"
    ioc_file.write_text("Mcu.Name=STM32H723VG\n", encoding="utf-8")

    fake_res = IocImportResult(
        config=Stm32Config(
            project=ProjectConfig(name="demo", mcu="STM32H723VG"),
            clock=ClockConfig(source="hse", hse_hz=25_000_000),
        ),
        toml_text="",
        warnings=["FDCAN1 mismatch; remove manual timing or set [clock].pllq."],
        summary={
            "mcu": "STM32H723VG",
            "timebase": "SysTick",
            "rtos": "none",
            "gpio": 0,
            "uart": 0,
            "spi": 0,
            "i2c": 0,
            "tim": 0,
            "can": 1,
            "adc": 0,
            "dma": 0,
        },
    )
    monkeypatch.setattr(cli_mod, "import_ioc_to_dir", lambda *a, **kw: fake_res)
    result = runner.invoke(cli_mod.app, ["import-ioc", str(ioc_file), "-o", str(tmp_path / "stm32.toml")])
    assert result.exit_code == 0
    assert "[clock].pllq" in result.output


def test_probe_list_preserves_brackets(monkeypatch) -> None:
    fake_summary = ProbeSummary(
        swd_probes=["[0]: CMSIS-DAP [0483:374e]"],
        dfu_devices=["Found DFU: [0483:df11] ver=2200"],
        serial_ports=[("/dev/ttyACM0", "STMicroelectronics [STLink]")],
    )
    monkeypatch.setattr(cli_mod, "list_probes", lambda: fake_summary)
    result = runner.invoke(cli_mod.app, ["probe", "list"])
    assert result.exit_code == 0
    assert "[0483:374e]" in result.output
    assert "[0483:df11]" in result.output
    assert "[STLink]" in result.output


def test_check_command_renders_summary_tables(tmp_path: Path, monkeypatch) -> None:
    chip = ChipInfo(
        name="STM32H723VG",
        family="STM32H7",
        line="STM32H723/733",
        core_name="cm7",
        memory_regions=[
            MemoryRegion("FLASH", "flash", 0x08000000, 1048576),
            MemoryRegion("DTCM", "ram", 0x20000000, 131072),
        ],
        peripherals={},
        interrupts={},
    )
    fake_res = CheckResult(
        chip=chip,
        clock=solve_clock(chip, ClockConfig(source="hse", hse_hz=25_000_000)),
        periph_summary=[("FDCAN1", "FDCAN", "1000000 bps (+0.00%, SP=80.0%, PLL1Q=80.00 MHz)")],
        nvic_summary=[(2, "FDCAN1_IT0_IRQn", "can.FDCAN1")],
        dma_summary=[("DMA1_Stream0", "USART1.RX", "circular", "byte", 5)],
        warnings=["check [clock] escaped"],
    )
    monkeypatch.setattr(cli_mod, "check_project", lambda _root, offline=False: fake_res)
    result = runner.invoke(cli_mod.app, ["check", "--dir", str(tmp_path)])
    assert result.exit_code == 0
    assert "Peripheral Clocks & Timing" in result.output
    assert "FDCAN1" in result.output
    assert "NVIC Priority Map" in result.output
    assert "FDCAN1_IT0_IRQn" in result.output
    assert "DMA Assignments" in result.output
    assert "DMA1_Stream0" in result.output
    assert "[clock]" in result.output


def test_init_requires_clock_and_hse_for_hse_source(tmp_path: Path, monkeypatch) -> None:
    from stm32cube_cli import generator as gen_mod

    chip = ChipInfo(
        name="STM32H723VG",
        family="STM32H7",
        line="STM32H723/733",
        core_name="cm7",
        memory_regions=[
            MemoryRegion("FLASH", "flash", 0x08000000, 1048576),
            MemoryRegion("DTCM", "ram", 0x20000000, 131072),
        ],
        peripherals={},
        interrupts={},
    )
    monkeypatch.setattr(gen_mod, "get_chip_info_safe", lambda _mcu, offline=False: chip)

    # Missing --clock fails
    r_no_clk = runner.invoke(cli_mod.app, ["init", str(tmp_path / "p1"), "--mcu", "STM32H723VG"])
    assert r_no_clk.exit_code != 0

    # --clock hse without --hse fails
    r_hse_no_hz = runner.invoke(
        cli_mod.app, ["init", str(tmp_path / "p2"), "--mcu", "STM32H723VG", "--clock", "hse"]
    )
    assert r_hse_no_hz.exit_code == 1
    assert "hse_hz" in r_hse_no_hz.output

    # --clock hsi with --hse fails
    r_hsi_with_hz = runner.invoke(
        cli_mod.app, ["init", str(tmp_path / "p3"), "--mcu", "STM32H723VG", "--clock", "hsi", "--hse", "25000000"]
    )
    assert r_hsi_with_hz.exit_code == 1
    assert "hse_hz" in r_hsi_with_hz.output

    # --clock hsi without --hse succeeds and omits hse_hz
    r_hsi_ok = runner.invoke(
        cli_mod.app, ["init", str(tmp_path / "p4"), "--mcu", "STM32H723VG", "--clock", "hsi"]
    )
    assert r_hsi_ok.exit_code == 0
    toml_text = (tmp_path / "p4" / "stm32.toml").read_text(encoding="utf-8")
    assert 'source = "hsi"' in toml_text
    assert "hse_hz =" not in toml_text
    assert "# sysclk_hz = 480000000" in toml_text


def test_doctor_reports_broken_tool_and_gdb_fallback(monkeypatch) -> None:
    import subprocess
    from stm32cube_cli import doctor as doc_mod

    monkeypatch.setattr(
        doc_mod.shutil,
        "which",
        lambda name: f"/bin/{name}" if name in ("arm-none-eabi-gcc", "arm-none-eabi-gdb", "cmake") else None,
    )

    def _fake_run(argv, **kw):
        exe = argv[0]
        if "arm-none-eabi-gdb" in exe:
            return subprocess.CompletedProcess(argv, 127, stdout="", stderr="libncurses.so.5: cannot open")
        if "cmake" in exe:
            return subprocess.CompletedProcess(argv, 0, stdout="cmake version 3.18.4\n", stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="arm-none-eabi-gcc 13.3.1\n", stderr="")

    monkeypatch.setattr(doc_mod.subprocess, "run", _fake_run)
    checks = {c.name: c for c in doc_mod.check_environment()}
    assert checks["arm-none-eabi-gcc"].healthy is True
    assert checks["arm-none-eabi-gdb"].found is True and checks["arm-none-eabi-gdb"].healthy is False
    assert "exit 127" in checks["arm-none-eabi-gdb"].version
    assert checks["cmake"].healthy is False and "requires >= 3.22" in checks["cmake"].version

    monkeypatch.setattr(cli_mod, "check_environment", lambda: list(checks.values()))
    result = runner.invoke(cli_mod.app, ["doctor"])
    assert result.exit_code == 1
    assert "BROKEN" in result.output


def test_project_context_explicit_dir_does_not_walk_up(tmp_path: Path) -> None:
    parent_toml = tmp_path / "stm32.toml"
    parent_toml.write_text('[project]\nname = "parent"\nmcu = "STM32H723VG"\n\n[clock]\nsource = "hsi"\n', encoding="utf-8")
    child = tmp_path / "child"
    child.mkdir()

    root, cfg = cli_mod._project_context(child)
    assert root == child.resolve()
    assert cfg is None


def test_flash_monitor_does_not_leak_flash_port(tmp_path: Path, monkeypatch) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    elf = proj / "app.elf"
    elf.write_bytes(b"ELF")
    (proj / "stm32.toml").write_text(
        """
[project]
name = "demo"
mcu = "STM32H723VG"

[clock]
source = "hsi"

[flash]
backend = "probe-rs"
port = "/dev/ttyUSB_ISP"

[monitor]
port = "/dev/ttyACM_MON"
baud = 921600
""",
        encoding="utf-8",
    )
    mon_calls: list[dict[str, object]] = []
    monkeypatch.setattr(cli_mod, "run_flash", lambda **kw: ("probe-rs", None))
    monkeypatch.setattr(cli_mod, "run_monitor", lambda **kw: mon_calls.append(kw))
    result = runner.invoke(cli_mod.app, ["flash", "--dir", str(proj), "--file", str(elf), "-m"])
    assert result.exit_code == 0
    assert mon_calls and mon_calls[0]["port"] == "/dev/ttyACM_MON"
    assert mon_calls[0]["baud"] == 921600


def test_format_config_error_typo_suggestion_and_toml_error(tmp_path: Path) -> None:
    import tomllib
    from pydantic import ValidationError

    bad_toml = tmp_path / "bad.toml"
    bad_toml.write_text('[project]\nname = "x"\nmcu = "STM32H723VG"\n\n[clock]\nsource = "hsi"\nsysclkk_hz = 1\n', encoding="utf-8")
    try:
        cli_mod.load_config(bad_toml)
    except ValidationError as exc:
        msg = cli_mod._format_config_error(exc)
        assert "clock.sysclkk_hz" in msg
        assert "did you mean: sysclk_hz?" in msg
    else:
        raise AssertionError("Expected ValidationError")

    syntax_err = tmp_path / "syntax.toml"
    syntax_err.write_text("[project\nname = bad\n", encoding="utf-8")
    try:
        cli_mod.load_config(syntax_err)
    except tomllib.TOMLDecodeError as exc:
        msg = cli_mod._format_config_error(exc)
        assert "Invalid stm32.toml syntax" in msg
    else:
        raise AssertionError("Expected TOMLDecodeError")


def test_schema_cli_outputs_valid_json(tmp_path: Path) -> None:
    import json

    r = runner.invoke(cli_mod.app, ["schema"])
    assert r.exit_code == 0
    parsed = json.loads(r.output)
    assert parsed["title"] == "stm32.toml Configuration Schema"
    assert "console" in parsed["properties"]

    out_file = tmp_path / "stm32.schema.json"
    r2 = runner.invoke(cli_mod.app, ["schema", "-o", str(out_file)])
    assert r2.exit_code == 0 and out_file.is_file()
    assert json.loads(out_file.read_text(encoding="utf-8"))["$schema"].startswith("https://json-schema.org/")


def test_run_clean_and_unified_release_flag(tmp_path: Path, monkeypatch) -> None:
    from stm32cube_cli.builder import BuildResult

    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "stm32.toml").write_text(
        '[project]\nname = "demo"\nmcu = "STM32H723VG"\n\n[clock]\nsource = "hsi"\n',
        encoding="utf-8",
    )
    elf = proj / "build" / "Release" / "demo.elf"
    elf.parent.mkdir(parents=True)
    elf.write_bytes(b"ELF")

    seen_build: list[dict[str, object]] = []
    seen_flash: list[dict[str, object]] = []
    seen_rtt: list[list[str]] = []

    def _fake_build(root: Path, preset=None, clean=False, jobs=None, run_gen=False, no_gen=False, offline=False):
        seen_build.append({"root": root, "preset": preset, "clean": clean, "no_gen": no_gen})
        return BuildResult(root, preset or "Debug", elf.parent, elf, None, None, None)

    monkeypatch.setattr(cli_mod, "run_build", _fake_build)
    monkeypatch.setattr(cli_mod, "analyze_elf_size", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("skip")))
    monkeypatch.setattr(cli_mod, "run_flash", lambda **kw: (seen_flash.append(kw) or ("probe-rs", None)))
    monkeypatch.setattr(cli_mod, "run_rtt_session", lambda argv: seen_rtt.append(argv))

    # `stm32 run -r --no-monitor --probe-id P1`
    r1 = runner.invoke(cli_mod.app, ["run", "--dir", str(proj), "-r", "--no-monitor", "--probe-id", "P1"])
    assert r1.exit_code == 0
    assert seen_build[-1]["preset"] == "Release"
    assert seen_flash[-1]["probe_id"] == "P1"

    # `stm32 run -r --rtt --probe-id P2`
    r2 = runner.invoke(cli_mod.app, ["run", "--dir", str(proj), "-r", "--rtt", "--probe-id", "P2"])
    assert r2.exit_code == 0
    assert seen_rtt[-1][0:2] == ["probe-rs", "run"]
    assert "P2" in seen_rtt[-1]

    # `stm32 clean --preset Release`
    r3 = runner.invoke(cli_mod.app, ["clean", "--dir", str(proj), "--preset", "Release"])
    assert r3.exit_code == 0
    assert not elf.parent.exists()


def test_board_list_chip_context_and_json_outputs(tmp_path: Path, monkeypatch) -> None:
    import json
    from stm32cube_cli.chip_db import PeripheralInfo, PinMuxOption

    chip = ChipInfo(
        name="STM32H723VG",
        family="STM32H7",
        line="STM32H723/733",
        core_name="cm7",
        memory_regions=[MemoryRegion("FLASH", "flash", 0x08000000, 1048576), MemoryRegion("DTCM", "ram", 0x20000000, 131072)],
        peripherals={
            "USART1": PeripheralInfo(
                name="USART1",
                address=0x40011000,
                kind="usart",
                version="v4",
                block="USART",
                pins=[PinMuxOption("PA9", "TX", 7), PinMuxOption("PA10", "RX", 7)],
            )
        },
        interrupts={},
    )
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "stm32.toml").write_text(
        '[project]\nname = "demo"\nmcu = "STM32H723VG"\n\n[clock]\nsource = "hsi"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(cli_mod, "get_chip_info", lambda _m, refresh=False, offline=False: chip)
    monkeypatch.setattr(cli_mod, "list_probes", lambda: ProbeSummary(["p0"], ["d0"], [("/dev/ttyACM0", "ST")]))

    r_board = runner.invoke(cli_mod.app, ["board", "list", "--json"])
    assert r_board.exit_code == 0
    boards = json.loads(r_board.output)
    assert any(b["id"] == "weact-h723vg" for b in boards)

    r_doc = runner.invoke(cli_mod.app, ["doctor", "--json"])
    assert r_doc.exit_code in (0, 1)
    assert "tools" in json.loads(r_doc.output)

    r_probe = runner.invoke(cli_mod.app, ["probe", "list", "--json"])
    assert r_probe.exit_code == 0
    assert json.loads(r_probe.output)["swd_probes"] == ["p0"]

    r_info = runner.invoke(cli_mod.app, ["chip", "info", "--dir", str(proj), "--json"])
    assert r_info.exit_code == 0
    assert json.loads(r_info.output)["name"] == "STM32H723VG"

    r_pins = runner.invoke(cli_mod.app, ["chip", "pins", "USART1", "--dir", str(proj), "--json"])
    assert r_pins.exit_code == 0
    assert json.loads(r_pins.output)["peripheral"] == "USART1"

    r_pin = runner.invoke(cli_mod.app, ["chip", "pin", "PA9", "--dir", str(proj), "--json"])
    assert r_pin.exit_code == 0
    assert json.loads(r_pin.output)["functions"] == [{"peripheral": "USART1", "signal": "TX", "af": 7}]

    r_chk = runner.invoke(cli_mod.app, ["check", "--dir", str(proj), "--json"])
    assert r_chk.exit_code == 0
    assert json.loads(r_chk.output)["mcu"] == "STM32H723VG"
