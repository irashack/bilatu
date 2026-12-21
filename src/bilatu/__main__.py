"""bilatu serve [--host H] [--port P] | bilatu stdio"""
from __future__ import annotations

import argparse
import asyncio

from . import __version__
from .config import load


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="bilatu", description="Search, fetch and browse for agents and apps.")
    p.add_argument("--config", help="TOML config (default: $BILATU_CONFIG or ./bilatu.toml)")
    p.add_argument("--version", action="version", version=__version__)
    p.add_argument("--log-level", default="info", choices=("debug", "info", "warning", "error"),
                   help="Bilatu's own log level (default info: timings and failures, never queries or URLs)")
    p.add_argument("--log-requests", action="store_true",
                   help="also log each backend request, with query strings redacted")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="HTTP: MCP at /mcp, REST at /v1")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8080)
    sub.add_parser("stdio", help="MCP over stdio, for a local client")
    sub.add_parser("setup", help="write a new TOML configuration interactively")
    sub.add_parser("doctor", help="check configuration and backend connectivity")
    rc = sub.add_parser("rerank-check", help="load the reranker model and rank two passages")
    rc.add_argument("model", nargs="?", default=None)
    oc = sub.add_parser("ocr-check", help="OCR the bundled two-page scanned PDF and check its words")
    oc.add_argument("pdf", nargs="?", default=None)
    args = p.parse_args(argv)
    if args.cmd == "setup":
        from .setup import wizard
        raise SystemExit(wizard(args.config))
    if args.cmd == "doctor":
        import logging
        from .setup import doctor
        previous = logging.root.manager.disable
        try:
            logging.disable(logging.CRITICAL)  # configuration and transport exceptions can contain URLs
            raise SystemExit(asyncio.run(doctor(args.config)))
        finally:
            logging.disable(previous)
    if args.cmd == "ocr-check":
        from .ocr import check
        return check(args.pdf)
    if args.cmd == "rerank-check":
        from .rerank import DEFAULT_MODEL, check
        return check(args.model or DEFAULT_MODEL)
    from .logs import configure
    configure(args.log_level, args.log_requests)
    cfg = load(args.config)
    if args.cmd == "serve":
        import uvicorn
        from .server import asgi_app
        uvicorn.run(asgi_app(cfg), host=args.host, port=args.port, log_level="info", access_log=False)
    else:
        from .server import build
        mcp, _ = build(cfg)
        asyncio.run(mcp.run_stdio_async())


if __name__ == "__main__":
    main()
