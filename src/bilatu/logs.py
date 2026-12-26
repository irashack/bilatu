"""Logging setup. Bilatu is a privacy tool: what people search for and read stays out of the logs.

At the default level Bilatu logs timings, counts, site names and failure types, never a search
query or a full URL. httpx (and httpx2) and httpcore log each request's URL (a search backend's URL carries the
query), so they are kept at WARNING unless request logging is asked for, and even then every URL
they log has its query string replaced."""
from __future__ import annotations

import logging

import httpx

FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


class RedactQuery(logging.Filter):
    """Drops the query string from URLs in a log record's arguments (httpx logs
    `HTTP Request: GET <url> ...` with the URL as an argument)."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple) and record.args:
            record.args = tuple(_redact(a) for a in record.args)
        return True


def _redact(value):
    """A URL (a str, or an httpx/httpx2 URL object) without its query string."""
    if isinstance(value, (str, httpx.URL)) or type(value).__name__ == "URL":
        text = str(value)
        if text.startswith(("http://", "https://")) and "?" in text:
            return text.split("?", 1)[0] + "?redacted"
    return value


def configure(level: str = "info", log_requests: bool = False) -> None:
    """Bilatu's loggers at `level`; HTTP client loggers at WARNING, or INFO with redacted URLs when
    `log_requests` (their DEBUG output, which carries headers and bodies, is never turned on), as the MCP library's."""
    logging.basicConfig(format=FORMAT)
    logging.getLogger().setLevel(getattr(logging, level.upper()))
    # The MCP library's DEBUG lines carry whole requests, with their queries and URLs.
    logging.getLogger("mcp").setLevel(max(logging.INFO, logging.getLogger().level))
    for name in ("httpx", "httpx2", "httpcore"):
        logger = logging.getLogger(name)
        logger.setLevel(logging.INFO if log_requests and name in ("httpx", "httpx2") else logging.WARNING)
        if not any(isinstance(f, RedactQuery) for f in logger.filters):
            logger.addFilter(RedactQuery())
