#!/usr/bin/env python3
"""Give the stack's Degoog its search engines (deploy/README.md, "Degoog's engines").

Degoog starts with no engines, so every search comes back empty until some are installed.
This adds Degoog's official extension store and installs ENGINES (or DEGOOG_ENGINES, a comma
list) through Degoog's settings API, then exits. It is idempotent: an engine already installed
is left as it is, and nothing is removed.

The settings password is DEGOOG_SETTINGS_PASSWORDS (the first of a comma list), from the
environment: Compose passes it from the env file Degoog itself reads (`env_file:`), which it reads
as the host user, so a host-only 0600 file works under rootless Podman too. DEGOOG_ENV_FILE, a
path to that file, is the fallback when the variable is unset. Never from the command line.
Nothing from the API's answers, the password or the session token is printed.
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request

OFFICIAL = "https://github.com/degoog-org/official-extensions.git"
ENGINES = ["duckduckgo", "startpage", "wikipedia", "brave"]


def first_password(value: str) -> str:
    return value.strip().strip("'\"").split(",")[0].strip()


def password_from(env_file: str) -> str:
    for line in open(env_file, encoding="utf-8"):
        key, _, value = line.strip().partition("=")
        if key == "DEGOOG_SETTINGS_PASSWORDS":
            return first_password(value)
    return ""


def password(environ: dict) -> str:
    """The settings password: DEGOOG_SETTINGS_PASSWORDS, else the file DEGOOG_ENV_FILE names."""
    if "DEGOOG_SETTINGS_PASSWORDS" in environ:
        return first_password(environ["DEGOOG_SETTINGS_PASSWORDS"])
    if environ.get("DEGOOG_ENV_FILE"):
        return password_from(environ["DEGOOG_ENV_FILE"])
    return ""


class Degoog:
    def __init__(self, base: str):
        self.base, self.headers = base.rstrip("/"), {"content-type": "application/json"}

    def call(self, method: str, path: str, body: dict | None = None) -> dict:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=self.headers)
        with urllib.request.urlopen(req, timeout=120) as r:
            raw = r.read()
        return json.loads(raw) if raw else {}


def key(url: str) -> str:
    return url.rstrip("/").removesuffix(".git")


def setup(base: str, password: str, engines: list[str], wait: float = 120) -> list[str]:
    """Install `engines`; returns the ones installed now. Waits up to `wait` s for Degoog."""
    d = Degoog(base)
    deadline = time.monotonic() + wait
    while True:
        try:
            token = d.call("POST", "/api/settings/auth", {"password": password}).get("token")
            break
        except (urllib.error.URLError, ConnectionError, TimeoutError) as e:
            if isinstance(e, urllib.error.HTTPError) and e.code in (401, 403):
                raise SystemExit("degoog-setup: Degoog refused the settings password") from None
            if time.monotonic() > deadline:
                raise SystemExit("degoog-setup: Degoog did not answer") from None
            time.sleep(2)
    if not isinstance(token, str) or not token:
        raise SystemExit("degoog-setup: Degoog gave no settings token")
    d.headers["x-settings-token"] = token
    if not any(key(r.get("url", "")) == key(OFFICIAL) for r in d.call("GET", "/api/store/repos").get("repos", [])):
        d.call("POST", "/api/store/repos", {"url": OFFICIAL})
    items = {}
    for item in d.call("GET", "/api/store/items").get("items", []):
        if item.get("type") == "engine" and key(item.get("repoUrl", "")) == key(OFFICIAL):
            items[item["path"].rstrip("/").split("/")[-1]] = item
    done = []
    for name in engines:
        item = items.get(name)
        if item is None:
            print(f"degoog-setup: no engine {name!r} in the official store", file=sys.stderr)
        elif not item.get("installed"):
            d.call("POST", "/api/store/install", {"repoUrl": item["repoUrl"], "itemPath": item["path"], "type": "engine"})
            done.append(name)
    return done


def main() -> int:
    try:
        pw = password(dict(os.environ))
    except OSError:
        print("degoog-setup: cannot read DEGOOG_ENV_FILE", file=sys.stderr)
        return 1
    if not pw:
        print("degoog-setup: no DEGOOG_SETTINGS_PASSWORDS (env_file: secrets/degoog.env)", file=sys.stderr)
        return 1
    engines = [e.strip() for e in os.environ.get("DEGOOG_ENGINES", ",".join(ENGINES)).split(",") if e.strip()]
    try:
        done = setup(os.environ.get("DEGOOG_URL", "http://127.0.0.1:4444"), pw, engines)
    except urllib.error.HTTPError as e:
        print(f"degoog-setup: Degoog answered {e.code}", file=sys.stderr)
        return 1
    print("degoog-setup: installed " + (", ".join(done) if done else "nothing new") + f" (wanted {', '.join(engines)})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
