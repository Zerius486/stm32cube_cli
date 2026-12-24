"""Tests for serial monitor UTF-8 streaming, reconnect behavior, and Windows key filtering."""

from __future__ import annotations

import io
import sys
import types

import serial

from stm32cube_cli import monitor as mon_mod


def test_monitor_incremental_utf8_and_single_disconnect_log(monkeypatch) -> None:
    # Split 3-byte UTF-8 character '中' (E4 B8 AD) across chunks, then disconnect twice, then exit on Ctrl+]
    utf8_bytes = "中\n".encode("utf-8")
    events: list[bytes | Exception] = [
        utf8_bytes[:2],
        utf8_bytes[2:],
        serial.SerialException("gone"),
    ]
    open_attempts = 0
    detect_calls = 0

    def _fake_detect(pref: str = "auto") -> str:
        nonlocal detect_calls
        detect_calls += 1
        return f"/dev/ttyACM{detect_calls}"

    class _FakeSerial:
        def __init__(self, port: str, baudrate: int, timeout: float):
            nonlocal open_attempts
            open_attempts += 1
            if open_attempts in (2, 3):
                raise serial.SerialException("unplugged")
            self.port = port
            self.in_waiting = 0

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, n: int) -> bytes:
            if not events:
                return b""
            item = events.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        def write(self, data: bytes) -> None:
            pass

        def flush(self) -> None:
            pass

    poll_count = 0

    def _fake_poll():
        nonlocal poll_count
        poll_count += 1
        if open_attempts >= 4:
            return b"\x1d"  # Ctrl+] exit after reconnect succeeds
        return None

    statuses: list[str] = []
    stdout_buf = io.StringIO()
    monkeypatch.setattr(mon_mod, "detect_serial_port", _fake_detect)
    monkeypatch.setattr(mon_mod.serial, "Serial", _FakeSerial)
    monkeypatch.setattr(mon_mod, "_poll_stdin_byte", _fake_poll)
    monkeypatch.setattr(mon_mod.time, "sleep", lambda _s: None)
    monkeypatch.setattr(sys, "stdout", stdout_buf)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)

    mon_mod.run_monitor(port="auto", baud=115200, reconnect=True, on_status=statuses.append)

    assert "中\n" in stdout_buf.getvalue()
    assert "\ufffd" not in stdout_buf.getvalue()
    disconnect_msgs = [s for s in statuses if "disconnected" in s]
    assert len(disconnect_msgs) == 1
    assert any("Reconnected" in s for s in statuses)
    assert detect_calls >= 3


def test_poll_stdin_filters_windows_extended_scan_codes(monkeypatch) -> None:
    seq = [b"\xe0", b"H", b"\x00", b";", b"a"]
    fake_msvcrt = types.SimpleNamespace(
        kbhit=lambda: bool(seq),
        getch=lambda: seq.pop(0),
    )
    monkeypatch.setattr(mon_mod.os, "name", "nt")
    monkeypatch.setitem(sys.modules, "msvcrt", fake_msvcrt)

    assert mon_mod._poll_stdin_byte() is None  # consumed \xe0 + H
    assert mon_mod._poll_stdin_byte() is None  # consumed \x00 + ;
    assert mon_mod._poll_stdin_byte() == b"a"


def test_address_decoder_and_monitor_log_file(tmp_path, monkeypatch) -> None:
    import subprocess

    elf = tmp_path / "fw.elf"
    elf.write_bytes(b"ELF")
    log_path = tmp_path / "logs" / "uart.log"

    calls: list[list[str]] = []

    def _fake_run(argv, **kw):
        calls.append(list(argv))
        addr = argv[-1]
        if addr.lower() == "0x08001234":
            return subprocess.CompletedProcess(argv, 0, stdout="HardFault_Handler at src/main.c:42\n", stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="?? ??:0\n", stderr="")

    monkeypatch.setattr(mon_mod.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(mon_mod.subprocess, "run", _fake_run)

    dec = mon_mod.AddressDecoder(elf)
    assert dec.resolve("0x08001234") == "HardFault_Handler at src/main.c:42"
    # Second lookup hits cache
    assert dec.resolve("0x08001234") == "HardFault_Handler at src/main.c:42"
    assert len(calls) == 1
    assert dec.resolve("0x08009999") is None

    annotated = dec.annotate_line("PC=0x08001234 LR=0x08001234 BAD=0x08009999\r\n")
    assert "/* 0x08001234: HardFault_Handler at src/main.c:42 */" in annotated
    assert annotated.endswith("\r\n")
    assert annotated.count("HardFault_Handler") == 1

    # End-to-end run_monitor with log_file and decode_elf
    chunks = [b"FAULT 0x0800", b"1234\n"]

    class _FakeSerial:
        in_waiting = 0

        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, _n: int) -> bytes:
            return chunks.pop(0) if chunks else b""

        def write(self, _d: bytes) -> None:
            pass

        def flush(self) -> None:
            pass

    poll_n = 0

    def _poll():
        nonlocal poll_n
        poll_n += 1
        return b"\x1d" if not chunks and poll_n > 2 else None

    stdout_buf = io.StringIO()
    monkeypatch.setattr(mon_mod, "detect_serial_port", lambda _p="auto": "/dev/ttyACM0")
    monkeypatch.setattr(mon_mod.serial, "Serial", _FakeSerial)
    monkeypatch.setattr(mon_mod, "_poll_stdin_byte", _poll)
    monkeypatch.setattr(sys, "stdout", stdout_buf)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)

    mon_mod.run_monitor(port="/dev/ttyACM0", log_file=log_path, decode_elf=elf)
    log_text = log_path.read_text(encoding="utf-8")
    assert "HardFault_Handler at src/main.c:42" in log_text
    assert "HardFault_Handler at src/main.c:42" in stdout_buf.getvalue()
