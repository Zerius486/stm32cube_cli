"""Cross-platform interactive serial monitor for STM32 UART/VCP debugging."""

from __future__ import annotations

import codecs
import os
import sys
import time
from datetime import datetime

import serial
from serial.tools import list_ports

_PREFERRED_KEYWORDS = ("stlink", "st-link", "cmsis-dap", "daplink", "cp210", "ch340", "ftdi", "usb", "acm")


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
    on_status=None,
) -> None:
    """Stream serial RX to stdout and forward interactive TX until Ctrl+C / Ctrl+]."""
    is_auto = not port or port.lower() == "auto"
    resolved_port = detect_serial_port(port)
    if on_status:
        on_status(f"Monitoring {resolved_port} @ {baud} baud (Ctrl+C or Ctrl+] to exit)")

    posix_old_attrs = None
    if os.name != "nt" and sys.stdin.isatty():
        import termios
        import tty

        fd = sys.stdin.fileno()
        posix_old_attrs = termios.tcgetattr(fd)
        tty.setcbreak(fd)

    try:
        at_line_start = True
        disconnected = False
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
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
                        decoder.reset()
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
                                    sys.stdout.write(f"[{ts}] {formatted}\n")
                                else:
                                    sys.stdout.write(formatted + "\n")
                            else:
                                text = decoder.decode(data, final=False)
                                if timestamp:
                                    for ch in text:
                                        if at_line_start and ch not in ("\r", "\n"):
                                            ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
                                            sys.stdout.write(f"[{ts}] ")
                                            at_line_start = False
                                        sys.stdout.write(ch)
                                        if ch == "\n":
                                            at_line_start = True
                                else:
                                    sys.stdout.write(text)
                            sys.stdout.flush()

                        tx = _poll_stdin_byte()
                        if tx:
                            if tx == b"\x1d":  # Ctrl+]
                                return
                            ser.write(tx)
                            ser.flush()
            except serial.SerialException as exc:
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
        if posix_old_attrs is not None:
            import termios

            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, posix_old_attrs)
