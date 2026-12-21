"""Interactive configuration and read-only checks. Never print configuration values."""
import asyncio
import json
import os
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .config import load


def _endpoint(value, proxy=False):
    parts = urlsplit(value)
    schemes = ("http", "https", "socks5", "socks5h") if proxy else ("http", "https")
    if (parts.scheme not in schemes or not parts.hostname or parts.username is not None
            or parts.query or parts.fragment or parts.port == 0 or "\\" in value):
        raise ValueError("invalid endpoint")
    return value


def wizard(path):
    target = Path(path or os.environ.get("BILATU_CONFIG", "bilatu.toml"))
    if target.exists():
        print("Config exists. Choose a new path with --config.")
        return 2
    print("Use existing services. Enter URLs without credentials and paths to secret files only.")
    def ask(prompt, default=""):
        return input(prompt + (f" [{default}]" if default else "") + ": ").strip() or default

    def yes(prompt):
        return ask(prompt + " (y/N)").lower() in {"y", "yes"}

    try:
        settings = {}
        for key, prompt in (("degoog", "Degoog URL"), ("searxng", "SearXNG URL"),
                            ("camofox", "Camofox URL")):
            if value := ask(prompt + " (blank to skip)"):
                settings[key] = _endpoint(value)
        if "camofox" in settings:
            if keyfile := ask("Camofox key file (optional)"):
                settings["camofox_key_file"] = keyfile
        settings["ocr"] = "camofox" in settings and yes("Enable scanned PDF OCR?")
        settings["rerank"] = yes("Enable local reranking?")
        if settings["rerank"] and (model := ask("Model directory (blank for image default)")):
            settings["rerank_model"] = model
        if tokens := ask("Tokens file (blank for local unauthenticated use only)"):
            settings["tokens_file"] = tokens
        def lines(values):
            return [f"{key} = {json.dumps(value, ensure_ascii=False)}" for key, value in values.items()]
        output = lines(settings)
        count = 0
        while True:
            count += 1
            lane = {"name": f"lane-{count}"}
            if yes("Use a per-request proxy with a dedicated tier-4 trawl?"):
                lane["trawl"] = _endpoint(ask("Trawl URL (SCRAPE_MIN_TIER=4)"))
                lane["proxy"] = _endpoint(ask("HTTP or SOCKS proxy URL"), proxy=True)
                if password := ask("Proxy password file (optional)"):
                    lane["proxy_password_file"] = password
                if location := ask("Molebridge location (optional)"):
                    lane.update(location=location, session_per_site=True)
            else:
                print("Use backends already routed through the VPN exit.")
                if crw := ask("crw URL (optional)"):
                    lane["crw"] = _endpoint(crw)
                if trawl := ask("trawl URL (optional)"):
                    lane["trawl"] = _endpoint(trawl)
            for tool in ("crw", "trawl"):
                if tool in lane and yes(f"Does {tool} require bearer authentication?"):
                    lane[tool + "_key_file"] = ask("Bearer key file")
                    if not lane[tool + "_key_file"]:
                        raise ValueError("missing key path")
            output.extend(["", "[[lanes]]", *lines(lane)])
            if not yes("Add another lane?"):
                break
        # Publish only after parsing. link() refuses to replace even a dangling symlink.
        with tempfile.NamedTemporaryFile("w", dir=target.parent, encoding="utf-8") as tmp:
            tmp.write("\n".join(output) + "\n")
            tmp.flush()
            load(tmp.name)
            os.link(tmp.name, target)
    except (EOFError, ValueError, TypeError, OSError):
        print("Setup failed. Check the path, URLs, lane settings and secret files. Existing files are unchanged.")
        return 2
    print("Config written. Run bilatu doctor with the same --config option before serving.")
    return 0


async def doctor(path):
    from .server import _load_tokens
    from .ocr import available
    try:
        cfg = load(path)
        _load_tokens(cfg.tokens_file)
        cfg.camofox_key()
        endpoints = [("Degoog", cfg.degoog), ("SearXNG", cfg.searxng), ("Camofox", cfg.camofox)]
        for n, lane in enumerate(cfg.lanes, 1):
            lane.backend_key("crw")
            lane.backend_key("trawl")
            endpoints.extend([(f"Lane {n} crw", lane.crw), (f"Lane {n} trawl", lane.trawl)])
            if proxy := lane.trawl_proxy():
                parts = urlsplit(proxy)
                if not parts.hostname or parts.scheme not in ("http", "https", "socks5", "socks5h") or parts.port == 0:
                    raise ValueError
                print(f"Lane {n} proxy configured. Check tier 4 and proxy reachability from trawl.")
        endpoints = [(name, _endpoint(url)) for name, url in endpoints if url]
    except (ValueError, TypeError, OSError, AttributeError, KeyError):
        print("Invalid configuration. Check TOML, lane URLs and secret files including name:token lines.")
        return 2
    print("Config OK." if cfg.tokens_file else "Config OK. No authentication. Bind to loopback only.")
    failed = False
    if not cfg.degoog and not cfg.searxng and not cfg.lane_search:
        print("Search unavailable. Configure a search backend or enable lane_search.")
        failed = True
    if cfg.ocr and cfg.camofox and (missing := available()):
        print("OCR unavailable. Install " + missing + " or disable OCR.")
        failed = True
    if cfg.rerank:
        from .rerank import Reranker
        model = Reranker(cfg.rerank_model)
        model._load()
        if model.broken:
            print("Reranking unavailable. Install bilatu[rerank] and check the model directory.")
            failed = True
    try:
        async with httpx.AsyncClient(timeout=4, follow_redirects=False) as client:
            async def probe(name, url):
                try:
                    async with asyncio.timeout(5):
                        response = await client.head(url)
                        if response.status_code < 500:
                            print(f"{name} reachable (HTTP {response.status_code}).")
                            return True
                except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, ValueError):
                    pass
                print(f"{name} failed. Check its service, address and proxy exclusions.")
                return False
            results = await asyncio.gather(*(probe(*endpoint) for endpoint in endpoints))
    except ImportError:
        print("SOCKS transport unavailable. Install httpx[socks].")
        return 2
    except (ValueError, httpx.InvalidURL):
        print("Invalid proxy environment. Check proxy URLs and NO_PROXY.")
        return 2
    return int(failed or not all(results))
