"""RP2040 firmware flashing via UF2 drag-and-drop or picotool."""
from __future__ import annotations
import asyncio
import logging
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class FlashResult:
    success: bool
    message: str
    output: str = ""


class RP2040Flasher:
    """Flashes RP2040 firmware via UF2 mass storage or picotool."""

    def __init__(self, mount_point: str = "/mnt/rp2040", mount_timeout: float = 10.0):
        self._mount_point = Path(mount_point)
        self._mount_timeout = mount_timeout

    async def flash_uf2(self, device_path: str, firmware_path: Path) -> FlashResult:
        """Flash UF2 by putting RP2040 in BOOTSEL mode and copying file.

        device_path: /dev/sdX (block device) or /dev/ttyACMX (serial)
        """
        if not firmware_path.exists():
            return FlashResult(False, f"Firmware not found: {firmware_path}")

        if firmware_path.suffix.lower() != ".uf2":
            return FlashResult(False, f"Not a UF2 file: {firmware_path}")

        # If given a serial port, try to trigger BOOTSEL via DTR/RTS toggle
        if device_path.startswith("/dev/tty"):
            await self._enter_bootsel_via_serial(device_path)

        # Wait for mass storage device to appear
        block_device = await self._wait_for_block_device(device_path)
        if not block_device:
            return FlashResult(False, "RP2040 BOOTSEL drive did not appear")

        # Mount
        mount_result = await self._mount(block_device)
        if not mount_result.success:
            return mount_result

        try:
            # Copy UF2
            dest = self._mount_point / firmware_path.name
            logger.info(f"Copying {firmware_path} to {dest}")
            shutil.copy2(firmware_path, dest)
            sync_result = await asyncio.to_thread(subprocess.run, ["sync"], capture_output=True)
            if sync_result.returncode != 0:
                return FlashResult(False, "Sync failed", sync_result.stderr.decode())

            # RP2040 reboots automatically after copy
            await asyncio.sleep(1.0)
            return FlashResult(True, "UF2 flash successful")
        except Exception as e:
            return FlashResult(False, f"Copy failed: {e}")
        finally:
            await self._unmount()

    async def flash_picotool(self, firmware_path: Path, device_path: str = "") -> FlashResult:
        """Flash using picotool (requires picotool installed)."""
        if not firmware_path.exists():
            return FlashResult(False, f"Firmware not found: {firmware_path}")

        cmd = ["picotool", "load", str(firmware_path), "-v"]
        if device_path:
            cmd.extend(["-d", device_path])
        cmd.append("-x")  # reboot after

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            stdout, _ = await proc.communicate()
            output = stdout.decode("utf-8", errors="replace")

            if proc.returncode == 0:
                return FlashResult(True, "picotool flash successful", output)
            return FlashResult(False, f"picotool failed (code {proc.returncode})", output)
        except FileNotFoundError:
            return FlashResult(False, "picotool not found. Install from: https://github.com/raspberrypi/picotool")
        except Exception as e:
            return FlashResult(False, f"picotool error: {e}")

    async def _enter_bootsel_via_serial(self, port: str) -> None:
        """Trigger BOOTSEL mode via DTR/RTS toggle (1200 baud trick)."""
        import serial
        try:
            # Open at 1200 baud, toggle DTR/RTS
            ser = serial.Serial(port, 1200, timeout=0.1)
            ser.dtr = False
            ser.rts = True
            time.sleep(0.1)
            ser.dtr = True
            ser.rts = False
            time.sleep(0.1)
            ser.close()
            logger.debug(f"Sent BOOTSEL trigger to {port}")
        except Exception as e:
            logger.warning(f"Could not trigger BOOTSEL via serial: {e}")

    async def _wait_for_block_device(self, hint: str) -> Optional[str]:
        """Wait for RP2040 mass storage device to appear."""
        start = time.time()
        seen = set()

        while time.time() - start < self._mount_timeout:
            # Scan /dev for new block devices
            for block in Path("/dev").glob("sd*"):
                if block.name in seen:
                    continue
                if block.is_block_device():
                    # Check if it's RP2040 (vendor ID 2e8a)
                    try:
                        result = await asyncio.to_thread(
                            subprocess.run,
                            ["udevadm", "info", "--query=property", "--name", str(block)],
                            capture_output=True, text=True
                        )
                        if "ID_VENDOR_ID=2e8a" in result.stdout or "ID_MODEL_ID=0003" in result.stdout:
                            return str(block)
                    except Exception:
                        pass
                    seen.add(block.name)
            await asyncio.sleep(0.2)
        return None

    async def _mount(self, device: str) -> FlashResult:
        """Mount the RP2040 BOOTSEL drive."""
        self._mount_point.mkdir(parents=True, exist_ok=True)
        try:
            proc = await asyncio.create_subprocess_exec(
                "mount", "-o", "rw,uid=1000,gid=1000", device, str(self._mount_point),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            stdout, _ = await proc.communicate()
            if proc.returncode == 0:
                return FlashResult(True, "Mounted")
            return FlashResult(False, f"Mount failed: {stdout.decode()}")
        except Exception as e:
            return FlashResult(False, f"Mount error: {e}")

    async def _unmount(self) -> None:
        """Unmount the drive."""
        try:
            await asyncio.to_thread(subprocess.run, ["umount", str(self._mount_point)], capture_output=True)
        except Exception:
            pass


async def flash_rp2040(
    device_path: str,
    firmware_path: Path,
    method: str = "uf2",  # or "picotool"
) -> FlashResult:
    """Convenience function for single flash operation."""
    flasher = RP2040Flasher()
    if method == "uf2":
        return await flasher.flash_uf2(device_path, firmware_path)
    elif method == "picotool":
        return await flasher.flash_picotool(firmware_path, device_path)
    else:
        return FlashResult(False, f"Unknown method: {method}")