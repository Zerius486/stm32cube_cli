"""Pure-Python STM32 AN3155 USART Bootloader (UART ISP) client."""

from __future__ import annotations

import struct
import time
from dataclasses import dataclass
from typing import Callable, Protocol

import serial

ACK = 0x79
NACK = 0x1F

CMD_GET = 0x00
CMD_GET_ID = 0x02
CMD_READ_MEM = 0x11
CMD_GO = 0x21
CMD_WRITE_MEM = 0x31
CMD_ERASE = 0x43
CMD_EXTENDED_ERASE = 0x44


class SerialLike(Protocol):
    """Minimal serial port interface for dependency injection and testing."""

    timeout: float | None

    def write(self, data: bytes) -> int | None: ...
    def read(self, size: int = 1) -> bytes: ...
    def flush(self) -> None: ...
    def reset_input_buffer(self) -> None: ...
    def setDTR(self, value: bool) -> None: ...
    def setRTS(self, value: bool) -> None: ...


class BootloaderError(RuntimeError):
    """Raised when STM32 AN3155 bootloader communication fails."""


@dataclass(frozen=True)
class BootloaderInfo:
    version: int
    supported_commands: list[int]
    chip_id: int


def xor_checksum(data: bytes) -> int:
    """Compute AN3155 byte-wise XOR checksum."""
    acc = 0
    for b in data:
        acc ^= b
    return acc


class Stm32UartBootloader:
    """Client implementing STMicroelectronics AN3155 USART bootloader protocol."""

    def __init__(self, port: SerialLike) -> None:
        self.port = port

    def _read_exact(self, length: int) -> bytes:
        buf = bytearray()
        while len(buf) < length:
            chunk = self.port.read(length - len(buf))
            if not chunk:
                raise BootloaderError(
                    f"Timeout waiting for {length} byte(s) from STM32 bootloader (got {len(buf)})"
                )
            buf.extend(chunk)
        return bytes(buf)

    def _expect_ack(self, context: str) -> None:
        resp = self.port.read(1)
        if not resp:
            raise BootloaderError(f"Timeout waiting for ACK ({context})")
        byte = resp[0]
        if byte == ACK:
            return
        if byte == NACK:
            raise BootloaderError(f"Received NACK ({context})")
        raise BootloaderError(f"Unexpected response 0x{byte:02X} ({context})")

    def _send_command(self, cmd: int) -> None:
        self.port.write(bytes([cmd, cmd ^ 0xFF]))
        self.port.flush()
        self._expect_ack(f"command 0x{cmd:02X}")

    def sync(self, dtr_rts_reset: bool = False) -> None:
        """Synchronize baud rate with the STM32 ROM bootloader (0x7F -> ACK)."""
        if dtr_rts_reset:
            # Common USB-TTL auto-ISP wiring: DTR -> BOOT0, RTS -> NRST
            self.port.setDTR(True)
            self.port.setRTS(True)
            time.sleep(0.05)
            self.port.setRTS(False)
            time.sleep(0.05)

        self.port.reset_input_buffer()
        self.port.write(bytes([0x7F]))
        self.port.flush()
        resp = self.port.read(1)
        if not resp:
            raise BootloaderError(
                "No response to bootloader sync (0x7F). Check BOOT0=1, NRST, TX/RX wiring, and baud rate."
            )
        if resp[0] not in (ACK, NACK):
            raise BootloaderError(f"Unexpected sync byte 0x{resp[0]:02X}; expected ACK (0x79)")

    def get_commands(self) -> tuple[int, list[int]]:
        """Execute AN3155 Get command (0x00) -> (bootloader_version, command_list)."""
        self._send_command(CMD_GET)
        n_bytes = self._read_exact(1)[0]
        payload = self._read_exact(n_bytes + 1)
        self._expect_ack("Get end")
        version = payload[0]
        commands = list(payload[1:])
        return version, commands

    def get_id(self) -> int:
        """Execute AN3155 Get ID command (0x02) -> 16-bit product ID."""
        self._send_command(CMD_GET_ID)
        n_bytes = self._read_exact(1)[0]
        pid_bytes = self._read_exact(n_bytes + 1)
        self._expect_ack("Get ID end")
        if len(pid_bytes) == 2:
            return (pid_bytes[0] << 8) | pid_bytes[1]
        return int.from_bytes(pid_bytes, "big")

    def probe(self, dtr_rts_reset: bool = False) -> BootloaderInfo:
        """Sync and query bootloader capabilities and chip Product ID."""
        self.sync(dtr_rts_reset=dtr_rts_reset)
        version, cmds = self.get_commands()
        chip_id = self.get_id()
        return BootloaderInfo(version=version, supported_commands=cmds, chip_id=chip_id)

    def mass_erase(self, supported_commands: list[int]) -> None:
        """Perform global mass erase using Extended Erase (0x44) or Standard Erase (0x43)."""
        old_timeout = self.port.timeout
        self.port.timeout = max(old_timeout or 1.0, 20.0)
        try:
            if CMD_EXTENDED_ERASE in supported_commands:
                self._send_command(CMD_EXTENDED_ERASE)
                # Global mass erase: 0xFFFF + checksum (0xFF ^ 0xFF = 0x00)
                self.port.write(bytes([0xFF, 0xFF, 0x00]))
                self.port.flush()
                self._expect_ack("Extended mass erase")
            elif CMD_ERASE in supported_commands:
                self._send_command(CMD_ERASE)
                self.port.write(bytes([0xFF, 0x00]))
                self.port.flush()
                self._expect_ack("Standard mass erase")
            else:
                raise BootloaderError("Bootloader reported neither Extended Erase (0x44) nor Erase (0x43)")
        finally:
            self.port.timeout = old_timeout

    def write_memory(
        self,
        address: int,
        data: bytes,
        progress_cb: Callable[[int, int], None] | None = None,
    ) -> None:
        """Write binary payload to Flash starting at address in <=256-byte chunks."""
        total = len(data)
        offset = 0
        while offset < total:
            chunk = data[offset : offset + 256]
            # Pad to 4-byte alignment with 0xFF per AN3155 requirement
            if len(chunk) % 4 != 0:
                chunk = chunk + b"\xFF" * (4 - len(chunk) % 4)

            target_addr = address + offset
            self._send_command(CMD_WRITE_MEM)
            addr_bytes = struct.pack(">I", target_addr)
            self.port.write(addr_bytes + bytes([xor_checksum(addr_bytes)]))
            self.port.flush()
            self._expect_ack(f"Write address 0x{target_addr:08X}")

            n_minus_1 = len(chunk) - 1
            frame = bytes([n_minus_1]) + chunk
            self.port.write(frame + bytes([xor_checksum(frame)]))
            self.port.flush()
            self._expect_ack(f"Write payload at 0x{target_addr:08X}")

            offset += min(256, total - offset)
            if progress_cb:
                progress_cb(offset, total)

    def read_memory(self, address: int, length: int) -> bytes:
        """Read memory bytes starting at address in <=256-byte chunks."""
        out = bytearray()
        offset = 0
        while offset < length:
            chunk_len = min(256, length - offset)
            target_addr = address + offset
            self._send_command(CMD_READ_MEM)
            addr_bytes = struct.pack(">I", target_addr)
            self.port.write(addr_bytes + bytes([xor_checksum(addr_bytes)]))
            self.port.flush()
            self._expect_ack(f"Read address 0x{target_addr:08X}")

            n_minus_1 = chunk_len - 1
            self.port.write(bytes([n_minus_1, n_minus_1 ^ 0xFF]))
            self.port.flush()
            self._expect_ack(f"Read length {chunk_len}")
            out.extend(self._read_exact(chunk_len))
            offset += chunk_len
        return bytes(out)

    def go(self, address: int = 0x08000000) -> None:
        """Jump to application reset vector at address."""
        self._send_command(CMD_GO)
        addr_bytes = struct.pack(">I", address)
        self.port.write(addr_bytes + bytes([xor_checksum(addr_bytes)]))
        self.port.flush()
        self._expect_ack(f"Go 0x{address:08X}")


def flash_uart_isp(
    port_name: str,
    payload: bytes,
    address: int = 0x08000000,
    baud: int = 115200,
    verify: bool = False,
    dtr_rts_reset: bool = False,
    progress_cb: Callable[[int, int], None] | None = None,
) -> BootloaderInfo:
    """Open serial port in 8E1 mode, mass-erase, write payload, optionally verify, and run."""
    with serial.Serial(
        port=port_name,
        baudrate=baud,
        bytesize=serial.EIGHTBITS,
        parity=serial.PARITY_EVEN,
        stopbits=serial.STOPBITS_ONE,
        timeout=2.0,
    ) as ser:
        bl = Stm32UartBootloader(ser)
        info = bl.probe(dtr_rts_reset=dtr_rts_reset)
        bl.mass_erase(info.supported_commands)
        bl.write_memory(address, payload, progress_cb=progress_cb)
        if verify:
            readback = bl.read_memory(address, len(payload))
            if readback != payload:
                raise BootloaderError("Flash verification failed: readback mismatch")
        bl.go(address)
        return info
