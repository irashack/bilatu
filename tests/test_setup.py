import httpx

from bilatu import setup
from bilatu.config import load


def test_setup_new_only(tmp_path, monkeypatch):
    path = tmp_path / "demo.toml"
    answers = iter(["", "http://search", "", "n", "", "n", "http://crw", "", "n", "y",
                    "y", "http://trawl", "socks5h://proxy:1080", "", "any", "n", "n"])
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


async def test_backend_authorization_scoped_to_each_service(tmp_path):
    import secrets
    from bilatu.backends import Crw
    from bilatu.config import Lane
    from bilatu.fetcher import Fetcher
    from test_bilatu import cfg, crw_blocked

    for tool in ("crw", "trawl"):
        (tmp_path / tool).write_text(secrets.token_hex())
    lane = Lane("first", "http://crw", "http://trawl", crw_key_file=str(tmp_path / "crw"),
                trawl_key_file=str(tmp_path / "trawl"))
    seen = []
    def handler(request):
        host = request.url.host
        seen.append((host, request.url.path))
        assert secrets.compare_digest(request.headers.get("authorization", ""),
                                      "Bearer " + (tmp_path / host).read_text())
        if host == "trawl":
            return httpx.Response(200, json={"html": "<p>" + "hello " * 30 + "</p>"})
        if request.url.path == "/v1/scrape":
            return crw_blocked(request)
        return httpx.Response(200, json={"id": "one", "status": "completed", "links": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        reader = Fetcher(cfg(lanes=(lane,)), client)
        assert (await reader.fetch("https://test.example")).ok
        assert seen == [("crw", "/v1/scrape"), ("trawl", "/scrape")]
        crw = Crw(lane.crw, client, lane.backend_key("crw"))
        await crw.map("https://test.example")
        await crw.crawl("https://test.example", 1, 1)
        await crw._cancel("one")
        assert len(seen) == 6
        assert "authorization" not in client.headers
        (tmp_path / "crw").unlink()
        assert (await reader.fetch("https://test.example/other")).ok
        assert seen[6:] == [("trawl", "/scrape")]
