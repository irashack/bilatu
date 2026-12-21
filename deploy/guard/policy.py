"""Restrict the destination the kernel actually routes, including after a DNS change."""
import ipaddress
import os
import subprocess
from pathlib import Path


def rules(exit_name, proxy, user, resolv):
    address = ipaddress.IPv4Address(proxy)
    uid = int(user.split(":")[0])
    if not 0 < uid < 2**32 - 1 or uid in range(31001, 31004):
        raise ValueError("choose a nonroot PANEL_USER outside 31001–31003")
    dns = {str(ipaddress.IPv4Address(line.split()[1])) for line in resolv.splitlines()
           if line.split()[:1] == ["nameserver"]}
    if not dns or exit_name not in ("a", "b"):
        raise ValueError("expected a named exit and its IPv4 VPN resolver")
    users = "31001, 31002, 31003" if exit_name == "a" else str(uid)
    # Only the proxy lane may open connections to the second exit. It cannot
    # fall through to an unproxied connection, even to a public destination.
    proxy_rule = f"""
        meta skuid 31002 ip daddr {address} tcp dport 1080 accept
        meta skuid 31002 reject
    """ if exit_name == "a" else ""
    return f"""add table inet bilatu
flush table inet bilatu
table inet bilatu {{
    chain output {{
        type filter hook output priority filter; policy accept;
        meta skuid {{ {users} }} jump lane
    }}
    chain lane {{
        ct direction reply accept
        ip daddr {{ {', '.join(sorted(dns))} }} udp dport 53 accept
        {proxy_rule}
        meta nfproto ipv6 reject
        fib daddr type local reject
        ip daddr {{ 0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8,
                   169.254.0.0/16, 172.16.0.0/12, 192.0.0.0/24, 192.0.2.0/24,
                   192.88.99.0/24, 192.168.0.0/16, 198.18.0.0/15, 198.51.100.0/24,
                   203.0.113.0/24, 224.0.0.0/4, 240.0.0.0/4 }} reject
    }}
}}
"""


if __name__ == "__main__":
    policy = rules(os.environ["EXIT_NAME"], os.environ["PROXY_ADDRESS"],
                   os.environ["PROXY_USER"], Path("/etc/resolv.conf").read_text())
    subprocess.run(["nft", "-f", "-"], input=policy, text=True, check=True)
