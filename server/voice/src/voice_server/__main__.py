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


def _report(checks: dict[str, bool]) -> int:
    for name, ok in checks.items():
        print("PASS" if ok else "FAIL", name)
    return 0 if all(checks.values()) else 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Xiaozhi voice server")
    parser.add_argument("--config", type=Path, default=Path("config.yaml"))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--probe", action="store_true", help="probe running local HTTP and WS listeners, then exit")
    mode.add_argument("--check", action="store_true", help="offline preflight, then exit")
    parser.add_argument("--release", action="store_true", help="also require release access policy")
    arguments = parser.parse_args(argv)
    if arguments.release and not arguments.check:
        parser.error("--release requires --check")
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        config = load_config(arguments.config)
        if arguments.check:
            from voice_server.preflight import check_deployment

            return _report(check_deployment(config, release=arguments.release))
        if arguments.probe:
            from voice_server.local_testing import probe_service

            return _report(asyncio.run(probe_service(config)))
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
