"""Mock-serial tests for STM32 AN3155 UART ISP bootloader client."""

import struct

import pytest

from stm32cube_cli.uart_isp import (
    ACK,
    CMD_EXTENDED_ERASE,
    CMD_GET,
    CMD_GET_ID,
    CMD_GO,
    CMD_READ_MEM,
    CMD_WRITE_MEM,
    NACK,
    BootloaderError,
    Stm32UartBootloader,
    xor_checksum,
)


class MockSerial:
    def __init__(self, rx_script: list[bytes]) -> None:
        self.timeout: float | None = 1.0
        self.tx_log: list[bytes] = []
        self._rx = bytearray(b"".join(rx_script))

    def write(self, data: bytes) -> int:
        self.tx_log.append(bytes(data))
        return len(data)

    def read(self, size: int = 1) -> bytes:
        chunk = bytes(self._rx[:size])
        del self._rx[:size]
        return chunk

    def flush(self) -> None:
        pass

    def reset_input_buffer(self) -> None:
        pass

    def setDTR(self, value: bool) -> None:
        pass

    def setRTS(self, value: bool) -> None:
        pass


def test_uart_isp_probe_erase_write_read_go() -> None:
    payload = b"\x01\x02\x03\x04\x05"  # 5 bytes -> padded to 8 bytes in write_memory
    rx = [
        bytes([ACK]),  # sync
        # Get: ACK, N=2 (3 cmds: ver + 2 cmds), ver=0x31, cmds=[0x44, 0x31], ACK
        bytes([ACK, 2, 0x31, CMD_EXTENDED_ERASE, CMD_WRITE_MEM, ACK]),
        # Get ID: ACK, N=1 (2 bytes), PID=0x0483, ACK
        bytes([ACK, 1, 0x04, 0x83, ACK]),
        # Extended erase: cmd ACK, mass erase ACK
        bytes([ACK, ACK]),
        # Write memory: cmd ACK, addr ACK, payload ACK
        bytes([ACK, ACK, ACK]),
        # Read memory: cmd ACK, addr ACK, len ACK, 5 bytes
        bytes([ACK, ACK, ACK]) + payload,
        # Go: cmd ACK, addr ACK
        bytes([ACK, ACK]),
    ]
    ser = MockSerial(rx)
    bl = Stm32UartBootloader(ser)

    info = bl.probe()
    assert info.version == 0x31
    assert info.chip_id == 0x0483
    assert CMD_EXTENDED_ERASE in info.supported_commands

    bl.mass_erase(info.supported_commands)
    bl.write_memory(0x08000000, payload)
    readback = bl.read_memory(0x08000000, len(payload))
    assert readback == payload
    bl.go(0x08000000)

    # Verify protocol wire frames
    assert ser.tx_log[0] == bytes([0x7F])
    assert ser.tx_log[1] == bytes([CMD_GET, CMD_GET ^ 0xFF])
    assert ser.tx_log[2] == bytes([CMD_GET_ID, CMD_GET_ID ^ 0xFF])
    assert ser.tx_log[4] == bytes([0xFF, 0xFF, 0x00])
    # Address frame for Write Memory
    expected_addr = struct.pack(">I", 0x08000000)
    assert ser.tx_log[6] == expected_addr + bytes([xor_checksum(expected_addr)])
    # Padded 8-byte write payload frame: len-1 (7) + 5 bytes + 3x 0xFF + checksum
    padded = payload + b"\xFF\xFF\xFF"
    expected_frame = bytes([7]) + padded
    assert ser.tx_log[7] == expected_frame + bytes([xor_checksum(expected_frame)])
    assert ser.tx_log[-1] == expected_addr + bytes([xor_checksum(expected_addr)])


def test_uart_isp_nack_raises() -> None:
    ser = MockSerial([bytes([ACK, NACK])])
    bl = Stm32UartBootloader(ser)
    bl.sync()
    with pytest.raises(BootloaderError, match="NACK"):
        bl.get_id()
