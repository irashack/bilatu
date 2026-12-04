"""deploy/degoog-setup.py against a fake Degoog settings API."""
import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

spec = importlib.util.spec_from_file_location("degoog_setup", Path(__file__).parent.parent / "deploy" / "degoog-setup.py")
ds = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ds)

REPO = "https://github.com/degoog-org/official-extensions"


def fake_degoog():
    state = {"repos": [], "installed": {"wikipedia"}, "calls": []}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def answer(self, code, body):
            raw = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.headers.get("x-settings-token") != "tok":
                return self.answer(401, {"error": "auth"})
            if self.path == "/api/store/repos":
                return self.answer(200, {"repos": [{"url": u} for u in state["repos"]]})
            if self.path == "/api/store/items":
                items = [{"type": "engine", "repoUrl": REPO + ".git", "path": f"engines/{n}",
                          "installed": n in state["installed"]} for n in ("duckduckgo", "wikipedia", "brave")]
                items.append({"type": "theme", "repoUrl": REPO, "path": "themes/x", "installed": False})
                return self.answer(200, {"items": items})
            self.answer(404, {})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            state["calls"].append((self.path, body))
            if self.path == "/api/settings/auth":
                return self.answer(200, {"token": "tok"}) if body["password"] == "pw" else self.answer(401, {})
            if self.headers.get("x-settings-token") != "tok":
                return self.answer(401, {"error": "auth"})
            if self.path == "/api/store/repos":
                state["repos"].append(body["url"])
                return self.answer(200, {})
            if self.path == "/api/store/install":
                state["installed"].add(body["itemPath"].split("/")[-1])
                return self.answer(200, {})
            self.answer(404, {})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, state


def test_password_from_env_file(tmp_path):
    f = tmp_path / "degoog.env"
    f.write_text("OTHER=1\nDEGOOG_SETTINGS_PASSWORDS='first,second'\n")
    assert ds.password_from(str(f)) == "first"


def test_password_from_the_environment_first(tmp_path):
    f = tmp_path / "degoog.env"
    f.write_text("DEGOOG_SETTINGS_PASSWORDS=" + "in-file" + "\n")
    env = {"DEGOOG_SETTINGS_PASSWORDS": "in-env,old", "DEGOOG_ENV_FILE": str(f)}
    assert ds.password(env) == "in-env"
    assert ds.password({"DEGOOG_ENV_FILE": str(f)}) == "in-file"
    assert ds.password({}) == ""


def test_main_reads_no_file_by_default(monkeypatch, capsys):
    # The stack passes the password through env_file; no mounted file is read unless named.
    monkeypatch.delenv("DEGOOG_SETTINGS_PASSWORDS", raising=False)
    monkeypatch.delenv("DEGOOG_ENV_FILE", raising=False)
    assert ds.main() == 1
    assert "no DEGOOG_SETTINGS_PASSWORDS" in capsys.readouterr().err


def test_installs_missing_engines_once():
    srv, state = fake_degoog()
    try:
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        assert ds.setup(base, "pw", ["duckduckgo", "wikipedia", "startpage"]) == ["duckduckgo"]
        assert state["repos"] == [ds.OFFICIAL]
        assert ds.setup(base, "pw", ["duckduckgo", "wikipedia"]) == []     # idempotent
        assert state["repos"] == [ds.OFFICIAL]                              # the store is added once
    finally:
        srv.shutdown()


def test_wrong_password_stops():
    srv, _ = fake_degoog()
    try:
        import pytest
        with pytest.raises(SystemExit, match="refused"):
            ds.setup(f"http://127.0.0.1:{srv.server_address[1]}", "nope", ["brave"], wait=1)
    finally:
        srv.shutdown()
