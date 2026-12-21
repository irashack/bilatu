# Guarded Molebridge exits

This experimental overlay for rootful Linux Docker filters packets inside both VPN
network namespaces. It checks the destination after name resolution, including
redirects, browser subrequests and connections opened by the second exit's proxy.
The default Compose files and remote deployments do not install it.

Use a new project with the [Molebridge setup](../README.md). Choose a numeric
nonroot `PANEL_USER` outside UIDs 31001–31003. Use the supplied IPv4 VPN DNS
files and keep the proxy address in sync with the lane configuration. The kernel
needs nftables, connection tracking, socket UID matching and FIB support. Run
the following from `deploy/` in place of the usual startup command.

```sh
docker compose -f compose.yaml -f compose.guard.yaml up --build -d
docker compose -f compose.yaml -f compose.guard.yaml ps -a
```

Both guard jobs must exit successfully before their dependent services start.
Each job has NET_ADMIN only inside its exit's namespace and installs the
`inet bilatu` table in one transaction. The readers and proxy keep all
capabilities dropped. The VPN's existing firewall still applies. The overlay
turns off automatic restarts for guarded processes. Use the same pair of files
for all Compose commands. After a reboot, firewall reset or namespace replacement,
bring down the entire project and start it again with the overlay. Never start
readers separately in a fresh namespace. Do not mix in a default-stack startup.

* UIDs 31001 and 31003 serve direct readers and the browser. They can reply to
  callers and contact public IPv4 destinations. The policy denies new connections
  to local addresses, private ranges, link-local addresses, other special ranges
  and IPv6. Only UDP DNS to the configured VPN resolvers is exempt.
* UID 31002 serves the proxy lane. It can reach only the resolver and exit B's
  proxy port. Exit B applies the destination checks to the proxy's own UID.
* Bilatu keeps access to the control ports. The overlay disables crw's integrated
  renderer because it requires loopback access. Browser features that need
  private sockets or writable user directories can fail. Use a dedicated host
  without internal services on globally routed addresses. Protect browser and
  server APIs with the existing key and token files.

CI validates the Compose model and exercises both policies against a private
listener in a disposable Linux network namespace. A full VPN/browser startup
with this overlay still needs verification. Check ordinary reads, rendered
reads, authentication and exit selection in staging before adopting it. For
other deployments enforce equivalent restrictions at every actual network
exit, including external proxies. Application-level DNS checks alone cannot
enforce the destination opened by a separate process.

## Reader authentication

For each lane, set `crw_key_file` to a mounted file holding one key accepted by
[crw's server authentication](https://github.com/fastcrw/crw/blob/v0.52.0/crates/crw-server/src/main.rs#L251-L256).
Configure the server separately with its matching `[auth].api_keys`. For a
bearer-authenticated gateway in front of trawl, point the lane at that gateway
and set `trawl_key_file`. The stock trawl dashboard token does not configure
a scrape gateway. Keep the raw service private. Bilatu sends each bearer header
only on that backend's requests, including crw map, crawl status and cancellation.
The overlay does not generate credentials or enable gateway authentication.
