"""FastAPI application factory."""
from __future__ import annotations
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from showctrl.config import settings
from showctrl.mcu.registry import DeviceRegistry, DeviceConfig, DeviceKind, TransportConfig
from showctrl.mcu.protocol import Command, Frame, ResponseCode
from showctrl.sync import MultiSyncListener, MultiSyncController, MultiSyncCommand
from showctrl.flash import (
    detect_mcu_type,
    list_all_mcus,
    MCUInfo,
    flash_esp32,
    flash_rp2040,
    ESP32Flasher,
    RP2040Flasher,
    FlashResult,
)
from showctrl.firmware import generator as firmware_generator

logger = logging.getLogger(__name__)


# Global references (set by create_app)
_registry: Optional[DeviceRegistry] = None
_sync_listener: Optional[MultiSyncListener] = None
_sync_controller: Optional[MultiSyncController] = None


# --- Pydantic Models ---

class RelayRequest(BaseModel):
    state: bool
    fade_ms: int = 0


class ServoRequest(BaseModel):
    position_us: int
    speed_us_per_s: int = 0


class DMXRequest(BaseModel):
    data: list[int]  # 0-255 values


class LEDRequest(BaseModel):
    r: int
    g: int
    b: int
    w: int = 0


class LEDFillRequest(BaseModel):
    start: int
    count: int
    r: int
    g: int
    b: int
    w: int = 0


class FlashRequest(BaseModel):
    port: str
    firmware_path: str
    method: str = "auto"  # auto, esptool, uf2, picotool
    address: int = 0x10000


class DeviceCreateRequest(BaseModel):
    name: str
    kind: DeviceKind
    transport: str
    address: str
    channel: int
    board_type: Optional[int] = None
    fade_ms: int = 0
    min_us: int = 500
    max_us: int = 2500
    universe: int = 0
    start_channel: int = 1
    count: int = 1


class TransportCreateRequest(BaseModel):
    type: str  # usb, espnow-uart, espnow
    port: Optional[str] = None
    baudrate: int = 115200
    interface: str = "wlan0"
    channel: int = 1


class SyncControlRequest(BaseModel):
    command: str  # play, pause, stop, seek, sync
    timestamp_us: int = 0
    filename: str = ""


# --- WebSocket Manager ---

class ConnectionManager:
    """Manages WebSocket connections for real-time updates."""

    def __init__(self):
        self._connections: list[WebSocket] = []

    async def connect(self, ws: WebSocket):
        await ws.accept()
        self._connections.append(ws)
        logger.debug(f"WS connected: {ws.client}")

    def disconnect(self, ws: WebSocket):
        if ws in self._connections:
            self._connections.remove(ws)
        logger.debug(f"WS disconnected: {ws.client}")

    async def broadcast(self, message: dict):
        for ws in self._connections[:]:
            try:
                await ws.send_json(message)
            except Exception:
                self.disconnect(ws)


ws_manager = ConnectionManager()


# --- Lifespan ---

@asynccontextmanager
async def lifespan(app: FastAPI):
    global _registry, _sync_listener, _sync_controller
    # Startup
    logger.info("API starting up")
    yield
    # Shutdown
    logger.info("API shutting down")


def create_app(
    registry: DeviceRegistry,
    sync_listener: MultiSyncListener,
    sync_controller: Optional[MultiSyncController] = None,
) -> FastAPI:
    """Create FastAPI app with all routes."""
    global _registry, _sync_listener, _sync_controller
    _registry = registry
    _sync_listener = sync_listener
    _sync_controller = sync_controller

    app = FastAPI(
        title="ShowCtrl API",
        version="0.1.0",
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.web.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # --- Static files (web UI) ---
    web_dir = Path(__file__).parent.parent / "web"
    if web_dir.exists():
        app.mount("/static", StaticFiles(directory=web_dir / "static"), name="static")

    # --- Root / Dashboard ---
    @app.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request):
        return FileResponse(web_dir / "index.html")

    # --- System Status ---
    @app.get("/api/status")
    async def get_status():
        return {
            "sync": {
                "playing": _sync_listener.is_playing if _sync_listener else False,
                "current_file": _sync_listener.current_file if _sync_listener else "",
                "last_timestamp_us": _sync_listener.last_timestamp_us if _sync_listener else 0,
                "last_sync_age": _sync_listener.last_sync_age if _sync_listener else None,
                "mode": settings.sync.mode,
            },
            "transports": {
                name: {
                    "connected": t.is_connected,
                    "address": t.address,
                }
                for name, t in _registry.list_transports().items()
            } if _registry else {},
            "devices_count": len(_registry.list_devices()) if _registry else 0,
        }

    # --- Transports ---
    @app.get("/api/transports")
    async def list_transports():
        if not _registry:
            return {"transports": []}
        return {
            "transports": [
                {
                    "name": name,
                    "connected": t.is_connected,
                    "address": t.address,
                    "type": type(t).__name__,
                }
                for name, t in _registry.list_transports().items()
            ]
        }

    @app.post("/api/transports")
    async def add_transport(req: TransportCreateRequest):
        if not _registry:
            return {"error": "Registry not initialized"}
        # Generate name
        name = f"{req.type}_{len(_registry.list_transports()) + 1}"
        config = TransportConfig(**req.model_dump())
        await _registry.add_transport(name, config)
        return {"name": name, "status": "added"}

    @app.delete("/api/transports/{name}")
    async def remove_transport(name: str):
        # Not implemented yet - would need to disconnect and remove from config
        return {"error": "Not implemented"}

    # --- Devices ---
    @app.get("/api/devices")
    async def list_devices():
        if not _registry:
            return {"devices": []}
        devices = []
        for dev in _registry.list_devices():
            devices.append({
                "name": dev.config.name,
                "kind": dev.config.kind.value,
                "transport": dev.config.transport,
                "address": dev.config.address,
                "channel": dev.config.channel,
                "connected": dev.transport.is_connected if dev.transport else False,
                "last_state": dev.last_state,
            })
        return {"devices": devices}

    @app.post("/api/devices")
    async def create_device(req: DeviceCreateRequest):
        if not _registry:
            return {"error": "Registry not initialized"}
        config = DeviceConfig(**req.model_dump())
        await _registry.add_device(config)
        await ws_manager.broadcast({"type": "device_added", "device": req.model_dump()})
        return {"status": "created"}

    @app.delete("/api/devices/{name}")
    async def delete_device(name: str):
        if not _registry:
            return {"error": "Registry not initialized"}
        await _registry.remove_device(name)
        await ws_manager.broadcast({"type": "device_removed", "name": name})
        return {"status": "deleted"}

    # --- Device Control ---
    @app.post("/api/devices/{name}/relay")
    async def control_relay(name: str, req: RelayRequest):
        if not _registry:
            return {"error": "Registry not initialized"}
        success = await _registry.set_relay(name, req.state, req.fade_ms)
        if success:
            await ws_manager.broadcast({"type": "device_state", "name": name, "state": req.state})
        return {"success": success}

    @app.post("/api/devices/{name}/servo")
    async def control_servo(name: str, req: ServoRequest):
        if not _registry:
            return {"error": "Registry not initialized"}
        success = await _registry.set_servo(name, req.position_us, req.speed_us_per_s)
        if success:
            await ws_manager.broadcast({"type": "device_state", "name": name, "position_us": req.position_us})
        return {"success": success}

    @app.post("/api/devices/{name}/dmx")
    async def control_dmx(name: str, req: DMXRequest):
        if not _registry:
            return {"error": "Registry not initialized"}
        data = bytes(req.data)
        success = await _registry.set_dmx(name, data)
        return {"success": success}

    @app.post("/api/devices/{name}/led")
    async def control_led(name: str, req: LEDRequest):
        if not _registry:
            return {"error": "Registry not initialized"}
        success = await _registry.set_led(name, req.r, req.g, req.b, req.w)
        if success:
            await ws_manager.broadcast({"type": "device_state", "name": name, "color": [req.r, req.g, req.b, req.w]})
        return {"success": success}

    @app.post("/api/devices/{name}/led/fill")
    async def fill_led(name: str, req: LEDFillRequest):
        if not _registry:
            return {"error": "Registry not initialized"}
        success = await _registry.fill_led(name, req.start, req.count, req.r, req.g, req.b, req.w)
        return {"success": success}

    # --- MCU Flashing ---
    @app.get("/api/mcu/detect")
    async def detect_mcus():
        """Detect all MCUs on USB."""
        mcus = await list_all_mcus()
        return {
            "mcus": [
                {
                    "port": m.port,
                    "type": m.mcu_type.value,
                    "flash_method": m.flash_method,
                    "vid": f"{m.vid:04x}" if m.vid else "",
                    "pid": f"{m.pid:04x}" if m.pid else "",
                    "serial": m.serial,
                    "manufacturer": m.manufacturer,
                    "product": m.product,
                }
                for m in mcus
            ]
        }

    @app.get("/api/mcu/firmware/list")
    async def list_firmware():
        """List available firmware files."""
        fw_dir = settings.flash.firmware_dir
        if not fw_dir.exists():
            return {"files": []}
        files = []
        for f in fw_dir.rglob("*"):
            if f.is_file() and f.suffix.lower() in (".bin", ".uf2", ".hex"):
                rel = f.relative_to(fw_dir)
                files.append({
                    "name": f.name,
                    "path": str(rel),
                    "size": f.stat().st_size,
                    "type": f.suffix.lower(),
                })
        return {"files": files}

    @app.post("/api/mcu/flash")
    async def flash_mcu(req: FlashRequest):
        """Flash firmware to MCU."""
        fw_path = settings.flash.firmware_dir / req.firmware_path
        if not fw_path.exists():
            return {"success": False, "message": f"Firmware not found: {req.firmware_path}"}

        # Auto-detect method if not specified
        if req.method == "auto":
            # Try to detect from port
            import serial.tools.list_ports
            mcu_type = MCUType.UNKNOWN
            for p in serial.tools.list_ports.comports():
                if p.device == req.port:
                    info = detect_mcu_type(USBDevice(
                        port=p.device, vid=p.vid or 0, pid=p.pid or 0,
                        serial_number=p.serial_number or "",
                        manufacturer=p.manufacturer or "",
                        product=p.product or "",
                    ))
                    mcu_type = info.mcu_type
                    break

            if mcu_type in (MCUType.ESP32, MCUType.ESP32_S2, MCUType.ESP32_S3, MCUType.ESP32_C3):
                req.method = "esptool"
            elif mcu_type in (MCUType.RP2040, MCUType.RP2350):
                req.method = "uf2"

        if req.method == "esptool":
            result = await flash_esp32(req.port, fw_path, address=req.address)
        elif req.method in ("uf2", "picotool"):
            result = await flash_rp2040(req.port, fw_path, method=req.method)
        else:
            return {"success": False, "message": f"Unknown method: {req.method}"}

        return {"success": result.success, "message": result.message, "output": result.output}

    # --- Firmware Generation ---
    class FirmwareGenerateRequest(BaseModel):
        mcu_type: str  # esp32, esp32-s2, esp32-s3, esp32-c3, rp2040, rp2350
        device_type: str  # relay, servo, led, dmx
        pin: int
        wifi_ssid: str = "FPP"
        wifi_password: str = "falcon"
        espnow_mode: str = "none"  # none, sender, receiver
        espnow_channel: int = 1
        espnow_peer_mac: str = ""

    @app.post("/api/firmware/generate")
    async def generate_firmware(req: FirmwareGenerateRequest):
        """Generate firmware code based on device configuration."""
        try:
            code, path = firmware_generator.generate_firmware(
                mcu_type=req.mcu_type,
                device_type=req.device_type,
                pin=req.pin,
                wifi_ssid=req.wifi_ssid,
                wifi_password=req.wifi_password,
                espnow_mode=req.espnow_mode,
                espnow_channel=req.espnow_channel,
                espnow_peer_mac=req.espnow_peer_mac,
            )
            return {
                "success": True,
                "message": "Firmware generated",
                "filename": path.name,
                "code": code,
                "path": str(path),
            }
        except Exception as e:
            return {"success": False, "message": str(e)}

    @app.get("/api/firmware/list")
    async def list_generated_firmware():
        """List generated firmware files."""
        files = []
        for f in firmware_generator.output_dir.glob("*"):
            if f.is_file():
                files.append({
                    "name": f.name,
                    "path": str(f),
                    "size": f.stat().st_size,
                })
        return {"files": files}

    @app.post("/api/mcu/erase")
    async def erase_mcu(port: str):
        """Erase ESP32 flash."""
        flasher = ESP32Flasher()
        result = await flasher.erase(port)
        return {"success": result.success, "message": result.message, "output": result.output}

    @app.get("/api/mcu/info")
    async def get_mcu_info(port: str):
        """Get chip info."""
        flasher = ESP32Flasher()
        result = await flasher.get_chip_info(port)
        return {"success": result.success, "message": result.message, "output": result.output}

    # --- Sync Control (if in control mode) ---
    @app.post("/api/sync/control")
    async def sync_control(req: SyncControlRequest):
        if not _sync_controller:
            return {"error": "Sync control not enabled (mode=listen)"}

        cmd = req.command.lower()
        ts = req.timestamp_us

        if cmd == "play":
            _sync_controller.play(req.filename, ts)
        elif cmd == "pause":
            _sync_controller.pause(ts)
        elif cmd == "stop":
            _sync_controller.stop()
        elif cmd == "seek":
            _sync_controller.seek(ts)
        elif cmd == "sync":
            _sync_controller.sync(ts)
        else:
            return {"error": f"Unknown command: {cmd}"}

        return {"status": "sent", "command": cmd}

    # --- Identify MCUs ---
    @app.post("/api/mcu/identify")
    async def identify_mcus():
        if not _registry:
            return {"error": "Registry not initialized"}
        results = await _registry.identify_all()
        return {"devices": results}

    # --- WebSocket ---
    @app.websocket("/ws")
    async def websocket_endpoint(ws: WebSocket):
        await ws_manager.connect(ws)
        try:
            # Send initial state
            await ws.send_json({"type": "status", "data": {
                "sync": {
                    "playing": _sync_listener.is_playing if _sync_listener else False,
                    "current_file": _sync_listener.current_file if _sync_listener else "",
                },
                "devices": [
                    {"name": d.config.name, "kind": d.config.kind.value, "connected": d.transport.is_connected if d.transport else False}
                    for d in _registry.list_devices()
                ] if _registry else [],
            }})

            while True:
                data = await ws.receive_json()
                # Handle incoming messages (ping, commands, etc.)
                if data.get("type") == "ping":
                    await ws.send_json({"type": "pong"})
        except WebSocketDisconnect:
            ws_manager.disconnect(ws)
        except Exception as e:
            logger.error(f"WS error: {e}")
            ws_manager.disconnect(ws)

    return app