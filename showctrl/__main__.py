"""Main showctrl daemon."""
from __future__ import annotations
import asyncio
import logging
import signal
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware

from showctrl.config import settings, Settings
from showctrl.mcu.registry import DeviceRegistry
from showctrl.sync import MultiSyncListener, MultiSyncController
from showctrl.api import create_app

# Configure logging
logging.basicConfig(
    level=getattr(logging, settings.log.level.upper()),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


class ShowController:
    """Main application controller."""

    def __init__(self, config: Settings):
        self._config = config
        self._registry: DeviceRegistry | None = None
        self._sync_listener: MultiSyncListener | None = None
        self._sync_controller: MultiSyncController | None = None
        self._app: FastAPI | None = None
        self._server: uvicorn.Server | None = None
        self._running = False

    async def start(self) -> None:
        """Start all components."""
        logger.info("Starting showctrl...")

        # Initialize device registry
        self._registry = DeviceRegistry(
            config_path=self._config.devices_file,
            usb_allowlist=self._config.mcu.usb_vid_pid_allowlist,
            usb_baudrate=self._config.mcu.usb_baudrate,
        )
        await self._registry.start()

        # Initialize MultiSync listener
        self._sync_listener = MultiSyncListener(
            port=self._config.sync.listen_port,
            bind=self._config.sync.bind_address,
            on_packet=self._on_sync_packet,
        )
        await self._sync_listener.start()

        # Initialize MultiSync controller if in control mode
        if self._config.sync.mode == "control":
            self._sync_controller = MultiSyncController(
                target_host=self._config.sync.fpp_host,
                port=self._config.sync.listen_port,
            )
            await self._sync_controller.start()

        # Create and start web API (port 8000 — FPP typically uses 80/8080)
        self._app = create_app(self._registry, self._sync_listener, self._sync_controller)
        config = uvicorn.Config(
            self._app,
            host=self._config.web.host,
            port=self._config.web.port,
            log_level=settings.log.level.lower(),
            lifespan="on",
        )
        self._server = uvicorn.Server(config)

        self._running = True
        logger.info(f"Web UI available at http://{self._config.web.host}:{self._config.web.port}")

        # Run server (blocks)
        await self._server.serve()

    async def stop(self) -> None:
        """Stop all components."""
        logger.info("Stopping showctrl...")
        self._running = False

        if self._server:
            self._server.should_exit = True

        if self._sync_listener:
            await self._sync_listener.stop()

        if self._sync_controller:
            await self._sync_controller.stop()

        if self._registry:
            await self._registry.stop()

        logger.info("showctrl stopped")

    def _on_sync_packet(self, packet) -> None:
        """Handle MultiSync packet - drive time-synchronized devices."""
        # This is where you'd trigger cues based on timestamp
        # For now, just log
        logger.debug(f"Sync: {packet}")

        # Example: trigger devices at specific timestamps
        # You could maintain a cue list and fire them here
        # asyncio.create_task(self._process_cues(packet.timestamp_us))


async def main() -> None:
    """Entry point."""
    # Ensure config directories exist (use user-writable paths)
    Path("/home/fpp/.config/showctrl").mkdir(parents=True, exist_ok=True)
    Path("/home/fpp/light-show-control/firmware").mkdir(parents=True, exist_ok=True)

    controller = ShowController(settings)

    # Handle signals
    loop = asyncio.get_event_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, lambda: asyncio.create_task(controller.stop()))

    try:
        await controller.start()
    except Exception as e:
        logger.exception(f"Fatal error: {e}")
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())