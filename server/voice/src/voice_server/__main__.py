from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
from pathlib import Path
from typing import Sequence

from voice_server.app import ServerApplication
from voice_server.config import ConfigError, load_config


async def run_application(application: ServerApplication) -> None:
    stopping = asyncio.Event()
    loop = asyncio.get_running_loop()
    if os.name == "posix":
        loop.add_signal_handler(signal.SIGTERM, stopping.set)
    try:
        await application.start()
        await stopping.wait()
    finally:
        try:
            await application.stop()
        finally:
            if os.name == "posix":
                loop.remove_signal_handler(signal.SIGTERM)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Xiaozhi voice server")
    parser.add_argument("--config", type=Path, default=Path("config.yaml"))
    arguments = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        config = load_config(arguments.config)
        application = ServerApplication.from_config(config)
    except ConfigError:
        logging.getLogger(__name__).error("invalid voice server configuration")
        return 2
    try:
        asyncio.run(run_application(application))
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
