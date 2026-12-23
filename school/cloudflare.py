"""Cloudflare edge IP ranges and trusted client-IP extraction.

Update the CIDR lists from https://www.cloudflare.com/ips/ when Cloudflare
publishes changes. Only CF-Connecting-IP is trusted when the immediate peer
(REMOTE_ADDR) is inside these ranges — otherwise axes/rate limits would share
one false IP across every school behind the proxy.
"""

from __future__ import annotations

import ipaddress

# Cloudflare published IPv4 ranges (https://www.cloudflare.com/ips-v4).
CLOUDFLARE_IPV4_CIDRS = (
    "173.245.48.0/20",
    "103.21.244.0/22",
    "103.22.200.0/22",
    "103.31.4.0/22",
    "141.101.64.0/18",
    "108.162.192.0/18",
    "190.93.240.0/20",
    "188.114.96.0/20",
    "197.234.240.0/22",
    "198.41.128.0/17",
    "162.158.0.0/15",
    "104.16.0.0/13",
    "104.24.0.0/14",
    "172.64.0.0/13",
    "131.0.72.0/22",
)

# Cloudflare published IPv6 ranges (https://www.cloudflare.com/ips-v6).
CLOUDFLARE_IPV6_CIDRS = (
    "2400:cb00::/32",
    "2606:4700::/32",
    "2803:f800::/32",
    "2405:b500::/32",
    "2405:8100::/32",
    "2a06:98c0::/29",
    "2c0f:f248::/32",
)

_CF_NETWORKS = tuple(
    ipaddress.ip_network(cidr) for cidr in (*CLOUDFLARE_IPV4_CIDRS, *CLOUDFLARE_IPV6_CIDRS)
)


def is_cloudflare_ip(value: str | None) -> bool:
    if not value:
        return False
    try:
        addr = ipaddress.ip_address(value.strip())
    except ValueError:
        return False
    return any(addr in network for network in _CF_NETWORKS)


def _valid_ip(value) -> str | None:
    try:
        return str(ipaddress.ip_address((value or "").strip()))
    except ValueError:
        return None


def client_ip_from_request(meta: dict, *, behind_proxy=False) -> str | None:
    """Return the real client IP, trusting CF-Connecting-IP only from Cloudflare peers.

    ``behind_proxy`` is for our Docker setup, where every request comes from Caddy on a
    private address. Caddy checks Cloudflare itself and always overwrites X-Real-IP.
    """
    peer = (meta.get("REMOTE_ADDR") or "").strip() or None
    if behind_proxy and _valid_ip(peer) and ipaddress.ip_address(peer).is_private:
        return _valid_ip(meta.get("HTTP_X_REAL_IP")) or peer
    cf_ip = (meta.get("HTTP_CF_CONNECTING_IP") or "").strip() or None
    if peer and is_cloudflare_ip(peer) and cf_ip:
        try:
            ipaddress.ip_address(cf_ip.split(",")[0].strip())
        except ValueError:
            return peer
        return cf_ip.split(",")[0].strip()
    return peer
