"""Cross-platform interactive serial monitor for STM32 UART/VCP debugging."""

from __future__ import annotations

import codecs
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import serial
from serial.tools import list_ports

_PREFERRED_KEYWORDS = ("stlink", "st-link", "cmsis-dap", "daplink", "cp210", "ch340", "ftdi", "usb", "acm")
_FLASH_ADDR_RE = re.compile(r"\b(0x08[0-9a-fA-F]{6})\b")


class AddressDecoder:
    """Resolve STM32 Flash addresses (0x08xxxxxx) to function/file:line via arm-none-eabi-addr2line."""

    def __init__(self, elf_path: Path) -> None:
        self.elf_path = elf_path
        addr2line = shutil.which("arm-none-eabi-addr2line")
        if not addr2line:
            raise RuntimeError("`arm-none-eabi-addr2line` not found on PATH; required for --decode.")
        self._bin = addr2line
        self._cache: dict[str, str | None] = {}

    def resolve(self, addr: str) -> str | None:
        key = addr.lower()
        if key in self._cache:
            return self._cache[key]
        try:
            proc = subprocess.run(
                [self._bin, "-e", str(self.elf_path), "-f", "-C", "-p", addr],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            out = proc.stdout.strip()
            resolved = out if proc.returncode == 0 and out and "??" not in out else None
        except Exception:
            resolved = None
        self._cache[key] = resolved
        return resolved

    def annotate_line(self, line: str) -> str:
        seen: set[str] = set()
        notes: list[str] = []
        for match in _FLASH_ADDR_RE.finditer(line):
            addr = match.group(1)
            key = addr.lower()
            if key in seen:
                continue
            seen.add(key)
            info = self.resolve(addr)
            if info:
                notes.append(f"{addr}: {info}")
        if not notes:
            return line
        stripped = line.rstrip("\r\n")
        ending = line[len(stripped) :]
        return f"{stripped}  /* {'; '.join(notes)} */{ending}"


def detect_serial_port(preferred: str = "auto") -> str:
    """Resolve 'auto' to the best matching USB serial port."""
    if preferred and preferred.lower() != "auto":
        return preferred

    ports = list(list_ports.comports())
    if not ports:
        raise RuntimeError("No serial ports detected. Pass `--port <PORT>` explicitly.")

    def _score(port_info) -> tuple[int, str]:
        desc = f"{port_info.device} {port_info.description} {port_info.manufacturer or ''}".lower()
        for idx, kw in enumerate(_PREFERRED_KEYWORDS):
            if kw in desc:
                return (idx, port_info.device)
        return (len(_PREFERRED_KEYWORDS), port_info.device)

    ports.sort(key=_score)
    return ports[0].device


def _poll_stdin_byte() -> bytes | None:
    """Non-blocking single-byte read from stdin across POSIX and Windows."""
    if os.name == "nt":
        import msvcrt  # type: ignore[import-not-found]

        if msvcrt.kbhit():
            ch = msvcrt.getch()
            # Filter extended key scan-code prefixes (arrow/function keys) so they do not leak to UART TX
            if ch in (b"\x00", b"\xe0"):
                msvcrt.getch()
                return None
            return b"\r" if ch == b"\r" else ch
        return None

    import select

    if not sys.stdin.isatty():
        return None
    ready, _, _ = select.select([sys.stdin], [], [], 0.0)
    if ready:
        ch = os.read(sys.stdin.fileno(), 1)
        return ch if ch else None
    return None


def run_monitor(
    port: str = "auto",
    baud: int = 115200,
    timestamp: bool = False,
    hex_mode: bool = False,
    reconnect: bool = True,
    log_file: Path | None = None,
    decode_elf: Path | None = None,
    on_status=None,
) -> None:
    """Stream serial RX to stdout and forward interactive TX until Ctrl+C / Ctrl+]."""
    is_auto = not port or port.lower() == "auto"
    resolved_port = detect_serial_port(port)
    decoder_addr = AddressDecoder(decode_elf) if (decode_elf is not None and not hex_mode) else None
    log_handle = None
    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        log_handle = log_file.open("a", encoding="utf-8")

    if on_status:
        on_status(f"Monitoring {resolved_port} @ {baud} baud (Ctrl+C or Ctrl+] to exit)")

    posix_old_attrs = None
    if os.name != "nt" and sys.stdin.isatty():
        import termios
        import tty

        fd = sys.stdin.fileno()
        posix_old_attrs = termios.tcgetattr(fd)
        tty.setcbreak(fd)

    def _emit(text: str) -> None:
        sys.stdout.write(text)
        sys.stdout.flush()
        if log_handle is not None:
            log_handle.write(text)
            log_handle.flush()

    line_buf = ""
    try:
        at_line_start = True
        disconnected = False
        utf8_dec = codecs.getincrementaldecoder("utf-8")(errors="replace")

        def _write_text(chunk: str) -> None:
            nonlocal at_line_start, line_buf
            if decoder_addr is not None:
                line_buf += chunk
                while "\n" in line_buf:
                    idx = line_buf.index("\n")
                    complete = decoder_addr.annotate_line(line_buf[: idx + 1])
                    line_buf = line_buf[idx + 1 :]
                    if timestamp:
                        ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
                        _emit(f"[{ts}] {complete}")
                    else:
                        _emit(complete)
                return

            if timestamp:
                out_parts: list[str] = []
                for ch in chunk:
                    if at_line_start and ch not in ("\r", "\n"):
                        ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
                        out_parts.append(f"[{ts}] ")
                        at_line_start = False
                    out_parts.append(ch)
                    if ch == "\n":
                        at_line_start = True
                _emit("".join(out_parts))
            else:
                _emit(chunk)

        while True:
            try:
                if disconnected and is_auto:
                    try:
                        resolved_port = detect_serial_port("auto")
                    except RuntimeError:
                        time.sleep(0.5)
                        continue

                with serial.Serial(resolved_port, baudrate=baud, timeout=0.05) as ser:
                    if disconnected:
                        disconnected = False
                        utf8_dec.reset()
                        at_line_start = True
                        if on_status:
                            on_status(f"Reconnected to {resolved_port} @ {baud} baud")
                    while True:
                        data = ser.read(ser.in_waiting or 1)
                        if data:
                            if hex_mode:
                                formatted = " ".join(f"{b:02X}" for b in data)
                                if timestamp:
                                    ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
                                    _emit(f"[{ts}] {formatted}\n")
                                else:
                                    _emit(formatted + "\n")
                            else:
                                _write_text(utf8_dec.decode(data, final=False))

                        tx = _poll_stdin_byte()
                        if tx:
                            if tx == b"\x1d":  # Ctrl+]
                                return
                            ser.write(tx)
                            ser.flush()
            except serial.SerialException as exc:
                if decoder_addr is not None and line_buf:
                    _emit(decoder_addr.annotate_line(line_buf))
                    line_buf = ""
                if not reconnect:
                    raise RuntimeError(f"Serial error on {resolved_port}: {exc}") from exc
                if not disconnected:
                    disconnected = True
                    if on_status:
                        on_status(f"Port {resolved_port} disconnected, waiting to reconnect...")
                time.sleep(0.5)
    except KeyboardInterrupt:
        return
    finally:
        if decoder_addr is not None and line_buf:
            _emit(decoder_addr.annotate_line(line_buf))
        if log_handle is not None:
            log_handle.close()
        if posix_old_attrs is not None:
            import termios

            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, posix_old_attrs)
