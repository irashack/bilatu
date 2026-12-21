# Bilatu's stack

An experimental [guard overlay](guard/README.md) adds destination filtering for both Molebridge exits on Linux Docker.

One `docker compose up` that brings up Bilatu with everything it sits on (Degoog, crw,
LightPanda, camofox-browser and trawl) behind your own VPN exits.

**Experimental.** It has run with real VPN exits under rootless Podman (2026-12-02 and 12-03)
and on rootful Docker Engine (2026-12-04), both times with two PIA exits;
[what has been tested](#what-has-been-tested) says exactly what has and hasn't.

Two forms, equal in what Bilatu gets from them:

| File | Exits |
|---|---|
| [`compose.yaml`](compose.yaml) | [Molebridge](https://github.com/irashack/molebridge) (the recommended exit): one full native sidecar plus a proxy-only exit, from a pinned Molebridge release |
| [`compose.gluetun.yaml`](compose.gluetun.yaml) | [gluetun](https://github.com/qdm12/gluetun): one gluetun for the tools, a second one used only as an HTTP proxy |

## The shape (Molebridge)

| Service | What |
|---|---|
| `exit-a` | A Molebridge [native sidecar](https://github.com/irashack/molebridge/blob/main/docs/native-sidecar.md) (PIA or Mullvad). Bilatu and all its tools join its namespace, so everything they open leaves through its tunnel or not at all. Bilatu's port is published here. |
| `bilatu`, `degoog`, `crw`, `crw-b`, `lightpanda`, `camofox`, `trawl`, `trawl-b` | In `exit-a`'s namespace, on `127.0.0.1`: no capabilities, read-only roots where the tool allows it |
| `degoog-setup` | Runs once: installs Degoog's search engines from its official store ([`degoog-setup.py`](degoog-setup.py)), then exits |
| `exit-b`, `proxy-b` | A proxy-only exit: a native sidecar with nothing in it but `molebridge proxy` (Mullvad by default) |
| `crw-b` | A crw whose every request goes through `proxy-b` (HTTP tiers only) |

Bilatu's lanes ([`bilatu.toml`](bilatu.toml)):

- **`a`**: `exit-a` with the whole ladder (crw's HTTP, impersonated, LightPanda and Camoucat tiers,
  then trawl).
- **`b`**: `proxy-b`. Its crw is `crw-b`, and its trawl, `trawl-b`, is handed the proxy per
  request with the username `<location>.s_<hash of the site>`, so each site keeps one server
  while it works. `trawl-b` starts at its last tier (`SCRAPE_MIN_TIER=4`): from its cheaper
  tiers a page would leave straight out of `exit-a` (the main README, "Configuration").

Every crw is tried before any trawl, and each step has its own time cap, so a slow trawl on
`a` can't keep lane `b` from its turn (the main README, "Lanes").

The layout follows Molebridge's
[several exits in one Compose project](https://github.com/irashack/molebridge/blob/main/docs/several-exits.md).
Every Molebridge service `extends:` the one the pinned release ships, so it keeps that release's
image, capabilities, read-only root, limits and health check. This file replaces only the mounts
(`!override`), the build and env file (`!reset`) and the names. To move Molebridge, point `MB`
at a newer release.

To add an exit, copy `exit-b`, `proxy-b` and `crw-b` under a new name, with a directory, an
address (`C_ADDRESS`) and a crw port (3002) of its own, and add a `[[lanes]]` entry for it.

## Set it up (Molebridge)

Needs Docker Compose 2.24.4 or later (for `!override` and `!reset`). podman-compose is untested.

1. Unpack a Molebridge release (v0.14.6 is the pinned one) and set `MB` to its directory. Copy
   `.env.example` to `.env` and set each exit's provider and server. Choose an unused private
   `PROJECT_SUBNET`, and if you change `B_ADDRESS`, change it in `bilatu.toml` too.
2. Set up each exit's directories as Molebridge's
   [setup](https://github.com/irashack/molebridge/blob/main/docs/setup.md) does for one exit:
   - `exit-a/tunnel/wg_confs/<A_EXIT_IF>.conf` (mode 0600);
   - `exit-a/state/panel` and `exit-a/state/applier`;
   - `exit-a/secrets/pia` (empty unless the exit is PIA);
   - `exit-a/resolv.conf`: a copy of [`resolv.conf.pia`](resolv.conf.pia) or
     [`resolv.conf.mullvad`](resolv.conf.mullvad), for the exit's provider ([DNS](#dns)).

   Do the same for `exit-b`, plus `exit-b/state/proxy` and `exit-b/secrets/proxy/password`, owned
   by `PANEL_USER` (Molebridge
   [the proxy](https://github.com/irashack/molebridge/blob/main/docs/proxy.md#set-it-up-with-compose)).
   Every state directory must be readable and traversable by `PANEL_USER` (mode 0755; under
   `umask 077` the proxy refuses with "can't read /state/applier/result.json", and its hint about
   `STATE_GID` is a red herring).
3. `exit-b/secrets/crw-proxy.env` gives `crw-b` its proxy, password included (mode 0600):

   ```sh
   printf 'CRW_CRAWLER__PROXY=socks5h://any.s_crw:%s@%s:1080\n' \
     "$(cat exit-b/secrets/proxy/password)" 172.31.250.11 > exit-b/secrets/crw-proxy.env
   ```

4. `secrets/bilatu-tokens` holds one `name:token` line per client (main README, "Clients"), and
   `state/bilatu` is Bilatu's directory, both owned by `PANEL_USER`.
5. `secrets/degoog.env` holds Degoog's settings password, `DEGOOG_SETTINGS_PASSWORDS=<a long
   random string>` (mode 0600, owned by you), and `state/degoog` is Degoog's directory, owned by
   `PANEL_USER`. Compose reads `degoog.env` as you and hands the password to `degoog` and
   `degoog-setup` in their environment (`env_file:`), so neither container reads the file and it
   stays 0600 under rootless Podman too.
6. camofox-browser's API key, which `camofox`, `crw` and Bilatu share (the main README,
   "Configuration"). `secrets/camofox.env` (mode 0600, owned by you) gives it to `camofox`
   and `crw` through `env_file:`. `secrets/camofox-key` (the key alone, owned by
   `PANEL_USER`) is the file Bilatu reads:

   ```sh
   (umask 077; head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n' > secrets/camofox-key)
   printf 'CAMOFOX_API_KEY=%s\nCRW_RENDERER__CAMOUFOX__API_KEY=%s\n' \
     "$(cat secrets/camofox-key)" "$(cat secrets/camofox-key)" > secrets/camofox.env
   ```

7. `docker compose up -d`. Bilatu builds from this checkout, camofox-browser from upstream's image
   plus [`camofox/`](camofox), and crw from its upstream release tag with the Camoucat tier
   (a long Rust build, once; or set `BILATU_IMAGE`, `CAMOFOX_IMAGE`, `CRW_IMAGE`). The proxy
   starts once its exit is healthy, and the tools once `exit-a` is. If an exit takes longer to
   verify than its health check allows, `up` gives up with "dependency failed to start: exit-b is
   unhealthy"; run `up -d` again once it's verified.

Then `http://127.0.0.1:8080/healthz`, and with a token
`/v1/search?q=…`, `/v1/fetch?url=…`, `/mcp` and the Tavily endpoints (main README).

### Degoog's engines

Degoog starts with no search engines, so until some are installed every search is empty.
`degoog-setup` adds Degoog's official extension store and installs `DEGOOG_ENGINES`
(DuckDuckGo, Startpage, Wikipedia and Brave by default) through Degoog's settings API, using
the password in `secrets/degoog.env`, then exits. It's safe to run again
(`docker compose up degoog-setup`) and never removes an engine. The engines answer from
`exit-a`, since Degoog lives in its namespace. Bilatu keeps no empty search result in its cache,
so searches made before the engines arrived don't linger. Degoog's own settings page
(`/settings` on its port, inside the namespace) does the same by hand. Or point Bilatu at a
SearXNG instead (`searxng` in `bilatu.toml`).

### DNS

Each exit, and every application in its namespace, reads its own `exit-*/resolv.conf`, which
names the provider's resolver inside the tunnel (PIA `10.0.0.243` and `10.0.0.242`, Mullvad
`10.64.0.1`), so lookups leave through the tunnel like everything else. The exit's own lookups
(its provider's login and server list, before the tunnel is up) go to `*_SIDECAR_HOST_RESOLVERS`,
which also makes the exit's firewall drop the applications' DNS to the project network
(Molebridge [native sidecar, "DNS"](https://github.com/irashack/molebridge/blob/main/docs/native-sidecar.md#dns)).

- **Rootless Podman:** the project network's gateway (`172.31.250.1` for the default subnet),
  where Podman's DNS answers. This is what ran on a host, for `exit-b`. Podman's `dns:` setting
  doesn't help: its resolver forwards from the host's side.
- **Docker:** a resolver the host reaches, such as your LAN's or a public one (`1.1.1.1` ran,
  for both exits, on Docker Engine 29). A capture showed only the exits' own lookups going to it
  (their provider's login and server list, at start); the applications' lookups all went
  through the tunnels.

Without this, an exit whose `SIDECAR_LAN_CIDRS` doesn't cover the engine's resolver (`exit-b`)
never verifies, and its proxy refuses everything; and with one that does (`exit-a`), the
applications' lookups are answered outside the tunnel, though their traffic stays in it.

### The tunnel MTU

The exits' WireGuard tunnels use an MTU of 1420, so the path to the provider must carry
1480-byte packets. Rootless Podman's network (pasta) drops a larger packet instead of
fragmenting it: on a host or pod whose path is smaller, the exits verify and searches look
fine at first, but every TLS handshake through the tunnel fails, so search, fetch, the proxy
and `degoog-setup` all fail. Set `EXIT_MTU` in `.env` to the path's MTU minus 60, or lower; it
applies to both exits. It needs Molebridge v0.14.6 or later in `MB`
(irashack/molebridge#192; Molebridge's docs/configuration.md, "The tunnel MTU"). On a pod whose
path carried 1230 bytes (its `eth0` said 1280), `1160` worked and 1220 did not. Check it with a
fetch of a page of a few KB, not a short request.

Rootful Docker routes the tunnel's packets through the host's kernel, which fragments them
instead: on the same 1230-byte path, Docker Engine needed no `EXIT_MTU`; at 1420, a 420 KB
page came back through `exit-a` and a 37 KB one through `exit-b`'s proxy.

### Running it

- **Restarting an exit:** the applications in its namespace stay in the old one and can't reach
  anything (closed, not leaking) until they are recreated:
  `docker compose up -d --no-deps --force-recreate bilatu degoog crw crw-b lightpanda camofox trawl trawl-b`
  (and `proxy-b` after `exit-b`). Compose's `restart: true` restarts them, but in the old namespace.
- **Podman:** an exit can't be recreated while a container is in its namespace ("has dependent
  containers"): remove `proxy-b`, or the applications, first.
- **PIA's region ids** are mixed: `de_berlin` but `de-frankfurt` (Molebridge lists them).

**Passwords stay out of command lines.** The proxy's password lives in its file, and Bilatu
reads it from there. Anything on the project network can reach the proxy's port, so the
password is what keeps others out.

## With gluetun

`compose.gluetun.yaml` is the same stack, with gluetun as the exit:

- `gluetun` holds Bilatu and its tools in its namespace, and its firewall keeps them on the
  tunnel. `FIREWALL_OUTBOUND_SUBNETS` lets the published port's replies and the second exit's
  proxy through.
- `gluetun-b` is a second gluetun used only for its HTTP proxy (`HTTPPROXY=on`). It is lane `b`
  in [`bilatu.gluetun.toml`](bilatu.gluetun.toml), and `trawl-b` is handed it per request.

Each gluetun's provider settings go in its own env file (`secrets/gluetun-a.env`,
`secrets/gluetun-b.env`), as gluetun's documentation lists them per provider. Degoog's password
and engines are as above (`secrets/degoog.env`, `degoog-setup`). gluetun answers its namespace's
DNS itself, through the tunnel, so no `resolv.conf` is needed. Then
`docker compose -f compose.gluetun.yaml up -d`.

gluetun's proxy has no idea of a location or a session per site: one gluetun is one exit at one
server.

Any other HTTP or SOCKS proxy plugs in the same way: a `[[lanes]]` entry with its `proxy` URL
(and `proxy_password_file` if it takes one). trawl can't log in to a SOCKS proxy, so Bilatu hands
it a SOCKS proxy with a password as HTTP CONNECT at the same address, which Molebridge's proxy
serves on its one port. A SOCKS-only proxy with a password needs an HTTP proxy for trawl, or a
lane without trawl.

## What has been tested

| What | How | Result |
|---|---|---|
| Both Compose files resolve against Molebridge v0.14.5. Its exits keep the shipped image; every tool is in `exit-a`'s namespace with no capabilities and reads `exit-a`'s `resolv.conf`; the proxy is in `exit-b`'s | `docker compose config` in CI ([`stack.yml`](../.github/workflows/stack.yml)), every change to `deploy/` | Checked in CI |
| A lane through a plain HTTP proxy: Bilatu hands trawl the proxy, the page comes back, and the proxy saw the request | A smoke run on CI's Docker host with real network and no VPN ([`ci/smoke.sh`](ci/smoke.sh)) | Checked in CI |
| Proxy lanes, the Molebridge username (`<location>.s_<hash>`), SOCKS-with-a-password handed to trawl as HTTP, the crw-first ladder and its per-step caps; `degoog-setup` against a fake Degoog | Unit tests (`tests/test_lanes.py`, `tests/test_degoog_setup.py`) | Checked in CI |
| **`compose.yaml` with real exits on a host:** exit-a PIA Chicago (full sidecar), exit-b PIA Berlin (proxy only); all ten services up; search (8 results, reranked, 1.25 s), fetch through `a` from Chicago, through `b`'s crw and trawl from Berlin, lane fallback when `b`'s crw stopped; the proxy reached from `exit-a`'s namespace over SOCKS5h and HTTP CONNECT, a wrong password refused | A test host: NixOS, rootless Podman 5.8 with **Docker Compose 5.6.1** on Podman's socket, 2026-12-02. It ran this directory at Bilatu v0.6.0 with six fixes made by hand, all now in these files, and Degoog's engines installed by hand (now `degoog-setup`) | **Works.** Idle memory: trawl 506 MB, Bilatu 132 MB, camofox 112 MB, the rest under 50 MB each; 1.4 GiB for the host in all |
| **Fail-closed:** `exit-a` stopped | Same run | **Pass:** the published port goes with it, nothing in the namespace reaches any address or resolves, nothing left through the host's address. After `exit-a` restarts, the applications stay closed until recreated ([Running it](#running-it)) |
| The DNS recipe | Same run, on `exit-b` only (the gateway as host resolver, PIA's resolvers in `resolv.conf`); then rootless Podman with both exits, 2026-12-03; then Docker Engine with `1.1.1.1` as both exits' host resolver, 2026-12-04 (below) | **Works** on both exits, under rootless Podman and on Docker Engine |
| `degoog-setup` itself, and the LightPanda and Degoog fixes as written here | Bilatu v0.6.2's files on a rootless Podman host and on a Kubernetes pod running rootless Podman, 2026-12-03 | **Works**, after two hand fixes now in these files: `degoog-setup` couldn't read the 0600 `degoog.env` through a bind mount (it now gets the password through `env_file:`), and on the pod every TLS connection through the tunnels failed until their MTU was lowered to 1160 ([the tunnel MTU](#the-tunnel-mtu)). The `env_file:` form itself not yet run on a host |
| The same tools behind a PIA native sidecar, plus NordVPN and Mullvad proxy lanes | A Kubernetes deployment of the same tools (not this Compose file), checked live 2026-12-02 | Works there, but that isn't this Compose file |
| **Mullvad as `exit-b`, with `location` and a session per site** | Both exits were PIA, whose proxy offers only its exit's current server | **Not run** |
| **A capture showing nothing leaves outside the tunnel while running** | tcpdump on the Docker Engine host's uplink (below), headers only, three windows: 84 s of 4 fresh searches and 9 fetches through both lanes and their fallback (3,172 packets); a `down` and `up` of the whole stack and a search (65 s); `exit-a` stopped (12 s) | **Pass.** While running: only the two exits' WireGuard endpoints (UDP 1337 and the fragments of their packets) and ARP; no DNS, nothing else. At start, only what the exits do themselves before their tunnels exist: DNS to `*_SIDECAR_HOST_RESOLVERS` (A and AAAA for `serverlist.piaservers.net` and `www.privateinternetaccess.com`), HTTPS to those two, and PIA's key registration on each server's TCP 1337. With `exit-a` stopped: `exit-b`'s tunnel and the stopped tunnel's last packets, nothing else |
| camofox through Bilatu's browse tools in this stack | | **Not run** |
| `bilatu-camofox` asks for its key on every route but `GET /health` (no key, a wrong key: 403 on `/tabs`, a snapshot, a screenshot; the key: 200) | CI's camofox workflow, on the built image before it is pushed ([`camofox.yml`](../.github/workflows/camofox.yml)), 2026-12-04 | Checked in CI |
| `bilatu-camofox` logs no query string or fragment: a tab opened on a URL with both logs its `tab created` line with scheme, host and path only, and no line holds either | CI's `camofox-live` job on the real image ([`ci.yml`](../.github/workflows/ci.yml)), and the preload's own tests ([`camofox/quiet-urls.test.cjs`](camofox/quiet-urls.test.cjs)), 2026-12-14 | Checked in CI |
| A proxy lane's trawl at `SCRAPE_MIN_TIER=4` on a network whose only way out is the proxy: the page comes back at tier 4 and the proxy saw it | The smoke run ([`ci/smoke.sh`](ci/smoke.sh)) | Checked in CI |
| onnxruntime makes no network connection with `ORT_DISABLE_TELEMETRY=1` (without it, 6 uploads to `mobile.events.data.microsoft.com` in 200 s) | onnxruntime 1.32.0's wheel run for 200 s under a connect() logger, 2026-12-04 | **Works**; the image sets it, and CI checks it is set |
| Molebridge's proxy on NordVPN, and drilled on PIA beyond the run above | irashack/molebridge#189 | **Not drilled** |
| `compose.gluetun.yaml` with real gluetun exits | | **Not run** |
| podman-compose | | **Not run** |
| **Docker Engine:** the README's steps as written, from a fresh checkout to the first search; `compose.yaml` with exit-a PIA Chicago and exit-b PIA Berlin at Molebridge v0.14.5, every image built from source (bilatu, crw with Camoucat, camofox), `PANEL_USER` the host user's uid (not 1000), `*_SIDECAR_HOST_RESOLVERS=1.1.1.1` | Docker Engine 29.10.1 and Compose 5.8.1 from Docker's Fedora repository, rootful, on Fedora 45 in a Kata VM (kernel 6.18) whose path MTU is 1230, 2026-12-04 | **Works.** The first `docker compose up -d` succeeded (12.4 min, nearly all crw's Rust build; 26 s with images cached), all eleven services up and `degoog-setup` exit 0 with its four engines; first search 8 results; fetches through `a` (Chicago) and, with `a`'s crw and trawl stopped, `b`'s crw and then `b`'s trawl at tier 4 (Berlin); no lane left gave a clean error; the proxy from `exit-a`'s namespace over HTTP CONNECT and SOCKS5h came out in Berlin, a wrong password refused; fail-closed as above (port gone, no route, no DNS) and the recovery recipe in [Running it](#running-it) restored it. Idle memory: trawl 503 MB, trawl-b 362 MB, Bilatu 131 MB, camofox 102 MB, the rest under 41 MB; 1.7 GiB for the guest |
| A challenge or empty page served with HTTP 200, seen live | Unit tests simulate these responses | **Not run** |
