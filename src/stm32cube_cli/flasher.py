"""Multi-backend STM32 flashing, reset, erase, probe listing, and GDB debug."""

from __future__ import annotations

import shutil
import socket
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from serial.tools import list_ports

from stm32cube_cli.builder import ensure_bin_from_elf
from stm32cube_cli.uart_isp import BootloaderInfo, flash_uart_isp

OPENOCD_INTERFACE_MAP = {
    "auto": "interface/cmsis-dap.cfg",
    "cmsis-dap": "interface/cmsis-dap.cfg",
    "stlink": "interface/stlink.cfg",
    "jlink": "interface/jlink.cfg",
}

OPENOCD_TARGET_MAP = {
    "h7": "target/stm32h7x.cfg",
    "f4": "target/stm32f4x.cfg",
    "g4": "target/stm32g4x.cfg",
    "f1": "target/stm32f1x.cfg",
    "f0": "target/stm32f0x.cfg",
    "f3": "target/stm32f3x.cfg",
    "f7": "target/stm32f7x.cfg",
    "l4": "target/stm32l4x.cfg",
    "g0": "target/stm32g0x.cfg",
    "h5": "target/stm32h5x.cfg",
    "u5": "target/stm32u5x.cfg",
}


@dataclass(frozen=True)
class ProbeSummary:
    swd_probes: list[str]
    dfu_devices: list[str]
    serial_ports: list[tuple[str, str]]


def infer_series_from_mcu(mcu: str | None) -> str:
    """Infer lowercase STM32 series ('h7', 'f4', etc.) from MCU name."""
    if not mcu:
        return "h7"
    up = mcu.strip().upper()
    if up.startswith("STM32") and len(up) >= 7:
        return up[5:7].lower()
    return "h7"


def detect_backend(preferred: str = "auto", probe: str = "auto") -> str:
    """Resolve 'auto' flashing backend based on installed CLI tools."""
    pref = preferred.lower()
    if pref != "auto":
        return pref

    for tool in ("probe-rs", "pyocd", "openocd"):
        if shutil.which(tool):
            return tool

    if shutil.which("dfu-util"):
        return "dfu"

    raise RuntimeError(
        "No SWD/DFU flasher found on PATH (checked probe-rs, pyocd, openocd, dfu-util). "
        "Install probe-rs or openocd, or pass `--backend uart --port <PORT>` for UART ISP."
    )


def _append_probe_id(cmd: list[str], backend: str, probe_id: str | None) -> list[str]:
    if not probe_id:
        return cmd
    if backend == "probe-rs":
        cmd.extend(["--probe", probe_id])
    elif backend == "pyocd":
        cmd.extend(["-u", probe_id])
    elif backend == "openocd":
        cmd.extend(["-c", f"adapter serial {probe_id}"])
    return cmd


def build_flash_argv(
    backend: str,
    artifact: Path,
    mcu: str | None = None,
    probe: str = "auto",
    speed_khz: int = 4000,
    address: int = 0x08000000,
    verify: bool = False,
    connect_under_reset: bool = False,
    probe_id: str | None = None,
) -> list[str]:
    """Construct subprocess argv for external flasher backends (probe-rs, openocd, pyocd, dfu)."""
    b = backend.lower()
    if b == "probe-rs":
        if not mcu:
            raise ValueError("`--chip <MCU>` (or stm32.toml) is required for probe-rs")
        cmd = ["probe-rs", "download", "--chip", mcu, "--speed", str(speed_khz)]
        _append_probe_id(cmd, "probe-rs", probe_id)
        if connect_under_reset:
            cmd.append("--connect-under-reset")
        if verify:
            cmd.append("--verify")
        if artifact.suffix.lower() == ".bin":
            cmd.extend(["--binary-format", "bin", "--base-address", f"0x{address:08X}"])
        cmd.append(str(artifact))
        return cmd

    if b == "pyocd":
        cmd = ["pyocd", "flash", "-f", f"{speed_khz}k"]
        _append_probe_id(cmd, "pyocd", probe_id)
        if connect_under_reset:
            cmd.extend(["-M", "under-reset"])
        if mcu:
            cmd.extend(["-t", mcu.lower()])
        if artifact.suffix.lower() == ".bin":
            cmd.extend(["-a", f"0x{address:08X}"])
        cmd.append(str(artifact))
        return cmd

    if b == "openocd":
        iface = OPENOCD_INTERFACE_MAP.get(probe.lower(), "interface/cmsis-dap.cfg")
        target = OPENOCD_TARGET_MAP.get(infer_series_from_mcu(mcu), "target/stm32h7x.cfg")
        prog_path = artifact.as_posix()
        verify_kw = " verify" if verify else ""
        if artifact.suffix.lower() == ".bin":
            prog_cmd = f'program "{prog_path}" 0x{address:08X}{verify_kw} reset exit'
        else:
            prog_cmd = f'program "{prog_path}"{verify_kw} reset exit'
        cmd = ["openocd", "-f", iface, "-f", target]
        _append_probe_id(cmd, "openocd", probe_id)
        if connect_under_reset:
            cmd.extend(["-c", "reset_config srst_only srst_nogate connect_assert_srst"])
        cmd.extend(["-c", prog_cmd])
        return cmd

    if b == "dfu":
        bin_file = ensure_bin_from_elf(artifact) if artifact.suffix.lower() == ".elf" else artifact
        return [
            "dfu-util",
            "-a",
            "0",
            "-d",
            "0483:df11",
            "-s",
            f"0x{address:08X}:leave",
            "-D",
            str(bin_file),
        ]

    raise ValueError(f"Unsupported external flash backend '{backend}'")


def build_reset_argv(
    backend: str,
    mcu: str | None = None,
    probe: str = "auto",
    probe_id: str | None = None,
) -> list[str]:
    """Construct subprocess argv to reset the target MCU."""
    b = backend.lower()
    if b == "probe-rs":
        if not mcu:
            raise ValueError("`--chip <MCU>` (or stm32.toml) is required for probe-rs reset")
        cmd = ["probe-rs", "reset", "--chip", mcu]
        return _append_probe_id(cmd, "probe-rs", probe_id)
    if b == "pyocd":
        cmd = ["pyocd", "reset"]
        _append_probe_id(cmd, "pyocd", probe_id)
        if mcu:
            cmd.extend(["-t", mcu.lower()])
        return cmd
    if b == "openocd":
        iface = OPENOCD_INTERFACE_MAP.get(probe.lower(), "interface/cmsis-dap.cfg")
        target = OPENOCD_TARGET_MAP.get(infer_series_from_mcu(mcu), "target/stm32h7x.cfg")
        cmd = ["openocd", "-f", iface, "-f", target]
        _append_probe_id(cmd, "openocd", probe_id)
        cmd.extend(["-c", "init; reset run; exit"])
        return cmd
    raise ValueError(f"Reset is not supported for backend '{backend}'")


def build_erase_argv(
    backend: str,
    mcu: str | None = None,
    probe: str = "auto",
    probe_id: str | None = None,
) -> list[str]:
    """Construct subprocess argv to mass-erase the target MCU flash."""
    b = backend.lower()
    if b == "probe-rs":
        if not mcu:
            raise ValueError("`--chip <MCU>` (or stm32.toml) is required for probe-rs erase")
        cmd = ["probe-rs", "erase", "--chip", mcu]
        return _append_probe_id(cmd, "probe-rs", probe_id)
    if b == "pyocd":
        cmd = ["pyocd", "erase", "--chip"]
        _append_probe_id(cmd, "pyocd", probe_id)
        if mcu:
            cmd.extend(["-t", mcu.lower()])
        return cmd
    if b == "openocd":
        iface = OPENOCD_INTERFACE_MAP.get(probe.lower(), "interface/cmsis-dap.cfg")
        target = OPENOCD_TARGET_MAP.get(infer_series_from_mcu(mcu), "target/stm32h7x.cfg")
        erase_cmd = (
            "init; reset halt; for {set i 0} {$i < [llength [flash list]]} {incr i} { stm32h7x mass_erase $i }; exit"
            if infer_series_from_mcu(mcu) == "h7"
            else "init; reset halt; flash erase_sector 0 0 last; exit"
        )
        cmd = ["openocd", "-f", iface, "-f", target]
        _append_probe_id(cmd, "openocd", probe_id)
        cmd.extend(["-c", erase_cmd])
        return cmd
    raise ValueError(f"Erase via CLI is not supported for backend '{backend}'")


def build_rtt_run_argv(
    elf_path: Path,
    mcu: str,
    speed_khz: int = 4000,
    connect_under_reset: bool = False,
    probe_id: str | None = None,
) -> list[str]:
    """Construct `probe-rs run` argv for flash + reset + RTT streaming."""
    cmd = ["probe-rs", "run", "--chip", mcu, "--speed", str(speed_khz)]
    _append_probe_id(cmd, "probe-rs", probe_id)
    if connect_under_reset:
        cmd.append("--connect-under-reset")
    cmd.append(str(elf_path))
    return cmd


def build_rtt_attach_argv(
    elf_path: Path,
    mcu: str,
    speed_khz: int = 4000,
    probe_id: str | None = None,
) -> list[str]:
    """Construct `probe-rs attach` argv for non-intrusive RTT streaming."""
    cmd = ["probe-rs", "attach", "--chip", mcu, "--speed", str(speed_khz)]
    _append_probe_id(cmd, "probe-rs", probe_id)
    cmd.append(str(elf_path))
    return cmd


def run_rtt_session(argv: list[str]) -> None:
    """Execute a probe-rs RTT run/attach session."""
    if not shutil.which("probe-rs"):
        raise RuntimeError("`probe-rs` not found on PATH; install probe-rs to use --rtt.")
    proc = subprocess.run(argv, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"probe-rs RTT session exited with code {proc.returncode}")


def run_flash(
    artifact: Path,
    backend: str = "auto",
    probe: str = "auto",
    mcu: str | None = None,
    speed_khz: int = 4000,
    address: int = 0x08000000,
    verify: bool = False,
    connect_under_reset: bool = False,
    probe_id: str | None = None,
    port: str | None = None,
    baud: int = 115200,
    dtr_rts_reset: bool = False,
    progress_cb=None,
) -> tuple[str, BootloaderInfo | None]:
    """Flash firmware artifact via SWD, DFU, or UART ISP."""
    resolved = detect_backend(backend, probe)
    if resolved == "uart":
        if not port:
            raise ValueError("`--port <PORT>` is required for UART ISP flashing")
        bin_path = ensure_bin_from_elf(artifact) if artifact.suffix.lower() == ".elf" else artifact
        payload = bin_path.read_bytes()
        info = flash_uart_isp(
            port_name=port,
            payload=payload,
            address=address,
            baud=baud,
            verify=verify,
            dtr_rts_reset=dtr_rts_reset,
            progress_cb=progress_cb,
        )
        return "uart", info

    argv = build_flash_argv(
        backend=resolved,
        artifact=artifact,
        mcu=mcu,
        probe=probe,
        speed_khz=speed_khz,
        address=address,
        verify=verify,
        connect_under_reset=connect_under_reset,
        probe_id=probe_id,
    )
    proc = subprocess.run(argv, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"Flash command failed ({resolved}, exit {proc.returncode}): {' '.join(argv)}")

    if resolved == "probe-rs":
        # probe-rs download does not always reset the core automatically
        reset_argv = build_reset_argv("probe-rs", mcu=mcu, probe=probe, probe_id=probe_id)
        reset_proc = subprocess.run(reset_argv, check=False)
        if reset_proc.returncode != 0:
            raise RuntimeError(
                f"probe-rs reset failed after flashing (exit {reset_proc.returncode}): {' '.join(reset_argv)}"
            )

    return resolved, None


def run_reset(
    backend: str = "auto",
    probe: str = "auto",
    mcu: str | None = None,
    probe_id: str | None = None,
) -> str:
    resolved = detect_backend(backend, probe)
    argv = build_reset_argv(resolved, mcu=mcu, probe=probe, probe_id=probe_id)
    proc = subprocess.run(argv, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"Reset failed ({resolved}, exit {proc.returncode})")
    return resolved


def run_erase(
    backend: str = "auto",
    probe: str = "auto",
    mcu: str | None = None,
    probe_id: str | None = None,
) -> str:
    resolved = detect_backend(backend, probe)
    argv = build_erase_argv(resolved, mcu=mcu, probe=probe, probe_id=probe_id)
    proc = subprocess.run(argv, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"Erase failed ({resolved}, exit {proc.returncode})")
    return resolved


def list_probes() -> ProbeSummary:
    """Aggregate connected SWD probes, DFU devices, and serial ports."""
    swd: list[str] = []
    if shutil.which("probe-rs"):
        proc = subprocess.run(["probe-rs", "list"], capture_output=True, text=True, check=False)
        if proc.returncode == 0:
            swd.extend(line.strip() for line in proc.stdout.splitlines() if line.strip())
    elif shutil.which("pyocd"):
        proc = subprocess.run(["pyocd", "list"], capture_output=True, text=True, check=False)
        if proc.returncode == 0:
            swd.extend(line.strip() for line in proc.stdout.splitlines() if line.strip())

    dfu: list[str] = []
    if shutil.which("dfu-util"):
        proc = subprocess.run(["dfu-util", "-l"], capture_output=True, text=True, check=False)
        if proc.returncode == 0:
            dfu.extend(line.strip() for line in proc.stdout.splitlines() if "Found DFU" in line)

    serials = [(p.device, p.description or "") for p in sorted(list_ports.comports(), key=lambda x: x.device)]
    return ProbeSummary(swd_probes=swd, dfu_devices=dfu, serial_ports=serials)


def _wait_for_tcp_port(
    host: str,
    port: int,
    timeout_s: float = 5.0,
    proc: subprocess.Popen | None = None,
) -> bool:
    """Wait until a TCP port accepts connections, failing fast if proc exits early."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            stderr = ""
            if proc.stderr is not None:
                stderr = proc.stderr.read().strip()
            detail = f": {stderr}" if stderr else ""
            raise RuntimeError(f"GDB server exited early (code {proc.returncode}){detail}")
        try:
            with socket.create_connection((host, port), timeout=0.2):
                return True
        except OSError:
            time.sleep(0.1)
    return False


def _find_gdb() -> str | None:
    """Return a working GDB executable, preferring arm-none-eabi-gdb over gdb-multiarch."""
    for candidate in ("arm-none-eabi-gdb", "gdb-multiarch"):
        path = shutil.which(candidate)
        if not path:
            continue
        try:
            proc = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=5, check=False)
            if proc.returncode == 0:
                return path
        except Exception:
            continue
    return None


def run_debug_session(
    elf_path: Path,
    backend: str = "auto",
    probe: str = "auto",
    probe_id: str | None = None,
    mcu: str | None = None,
    port: int = 3333,
    no_gdb: bool = False,
) -> None:
    """Start GDB server and optionally attach arm-none-eabi-gdb."""
    resolved = detect_backend(backend, probe)
    if resolved == "probe-rs":
        if not mcu:
            raise ValueError("`--chip <MCU>` (or stm32.toml) is required for probe-rs gdb")
        srv_cmd = ["probe-rs", "gdb", "--chip", mcu, "--gdb-connection-string", f"127.0.0.1:{port}"]
        _append_probe_id(srv_cmd, "probe-rs", probe_id)
    elif resolved == "pyocd":
        srv_cmd = ["pyocd", "gdbserver", "-p", str(port)]
        _append_probe_id(srv_cmd, "pyocd", probe_id)
        if mcu:
            srv_cmd.extend(["-t", mcu.lower()])
    elif resolved == "openocd":
        iface = OPENOCD_INTERFACE_MAP.get(probe.lower(), "interface/cmsis-dap.cfg")
        target = OPENOCD_TARGET_MAP.get(infer_series_from_mcu(mcu), "target/stm32h7x.cfg")
        srv_cmd = ["openocd", "-f", iface, "-f", target]
        _append_probe_id(srv_cmd, "openocd", probe_id)
        srv_cmd.extend(["-c", f"gdb_port {port}"])
    else:
        raise ValueError(f"GDB debug is not supported with backend '{resolved}'")

    if no_gdb:
        subprocess.run(srv_cmd, check=False)
        return

    gdb = _find_gdb()
    if not gdb:
        raise RuntimeError(
            "No working arm-none-eabi-gdb or gdb-multiarch found on PATH "
            "(pass --no-gdb to launch server only)"
        )

    server = subprocess.Popen(srv_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    try:
        if not _wait_for_tcp_port("127.0.0.1", port, timeout_s=5.0, proc=server):
            raise RuntimeError(f"Timed out waiting for GDB server on 127.0.0.1:{port}")
        subprocess.run(
            [gdb, str(elf_path), "-ex", f"target extended-remote 127.0.0.1:{port}"],
            check=False,
        )
    finally:
        server.terminate()
        try:
            server.wait(timeout=3)
        except subprocess.TimeoutExpired:
            server.kill()
