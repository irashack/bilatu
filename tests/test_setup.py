import httpx

from bilatu import setup
from bilatu.config import load


def test_setup_new_only(tmp_path, monkeypatch):
    path = tmp_path / "demo.toml"
    answers = iter(["", "http://search", "", "n", "", "n", "http://crw", "", "y",
                    "y", "http://trawl", "socks5h://proxy:1080", "", "any", "n"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    assert setup.wizard(path) == 0
    cfg = load(path)
    assert len(cfg.lanes) == 2 and cfg.lanes[1].session_per_site and cfg.searxng
    assert path.stat().st_mode & 0o077 == 0
    assert setup.wizard(path) == 2
    assert cfg == load(path)


async def test_doctor_reachability_and_secret_errors(tmp_path, monkeypatch, capsys):
    config = tmp_path / "demo.toml"
    config.write_text('[[lanes]]\nname="a"\ncrw="http://backend"')
    async def head(self, url):
        return httpx.Response(405)
    monkeypatch.setattr(httpx.AsyncClient, "head", head)
    assert await setup.doctor(config) == 0
    async def failed(self, url):
        raise httpx.ConnectError("sensitive")
    monkeypatch.setattr(httpx.AsyncClient, "head", failed)
    assert await setup.doctor(config) == 1
    config.write_text('[[lanes]]\nname="a"\ncrw="http://user:sensitive@backend"')
    assert await setup.doctor(config) == 2
    assert "sensitive" not in capsys.readouterr().out


async def test_missing_socks(tmp_path, monkeypatch, capsys):
    config = tmp_path / "demo.toml"
    config.write_text('[[lanes]]\nname="a"\ncrw="http://backend"')
    def missing(**kwargs):
        raise ImportError
    monkeypatch.setattr(httpx, "AsyncClient", missing)
    assert await setup.doctor(config) == 2
    assert "httpx[socks]" in capsys.readouterr().out
