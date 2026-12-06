"""Command line entry point: python -m sipfrank -c config.toml"""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys

from . import __version__
from .audio import AudioError, AudioLibrary
from .config import Config, ConfigError, load_config
from .routing import Router
from .server import Server

log = logging.getLogger("sipfrank")


def build(cfg: Config) -> tuple[Router, AudioLibrary]:
    library = AudioLibrary()
    library.preload(sorted(cfg.all_audio_files()))
    router = Router(cfg.country_audio, cfg.default_audio, cfg.route_by, cfg.default_country)
    return router, library


async def serve(cfg: Config, router: Router, library: AudioLibrary) -> None:
    server = Server(cfg, router, library)
    await server.start()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            pass
    try:
        await stop.wait()
    finally:
        log.info("shutting down")
        await server.stop()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="sip-frank",
        description="Answer SIP calls with a country-specific audio message, then hang up.")
    parser.add_argument("-c", "--config", default="config.toml", help="config file (default: %(default)s)")
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    parser.add_argument("--sip-trace", action="store_true", help="log every SIP message sent and received")
    parser.add_argument("--check", action="store_true", help="validate config and audio files, then exit")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(message)s")
    logging.getLogger("sipfrank.trace").setLevel(logging.DEBUG if args.sip_trace else logging.WARNING)

    try:
        cfg = load_config(args.config)
        router, library = build(cfg)
    except (ConfigError, AudioError) as exc:
        log.error("%s", exc)
        return 2

    for prefix, paths in sorted(cfg.country_audio.items()):
        log.info("+%-6s -> %s", prefix, ", ".join(p.name for p in paths))
    if cfg.default_audio:
        log.info("%-7s -> %s", "default", ", ".join(p.name for p in cfg.default_audio))
    if args.check:
        log.info("configuration OK")
        return 0

    try:
        asyncio.run(serve(cfg, router, library))
    except OSError as exc:
        log.error("%s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
