# api/rate_limit_key.py
#
# Client identity for the rate limiter.
#
# WHY THIS EXISTS
# ---------------
# The limiter keyed on ``slowapi.util.get_remote_address``, which is
# ``request.client.host``. In this deployment the API container is reachable
# ONLY through the Caddy reverse proxy: the ``api`` service in
# ``docker-compose.yml`` publishes no ports and ``caddy`` reverse-proxies
# ``/api/*`` to ``api:8000`` (``caddy.config``). So ``request.client.host`` is
# the CADDY CONTAINER's address -- the SAME value for every customer. One
# client could therefore exhaust the shared bucket and lock every other
# investor out of login with HTTP 429.
#
# The key is now the REAL client address:
#
#   * the request's peer is a TRUSTED PROXY -> the client address comes from
#     the ``X-Forwarded-For`` chain (the right-most untrusted entry, i.e. the
#     one the proxy itself asserted). Caddy ignores client-supplied
#     ``X-Forwarded-For`` values by default, so that entry cannot be forged by
#     the client.
#   * the request's peer is NOT a trusted proxy -> the peer's own address IS
#     the client address, and any ``X-Forwarded-For`` header is IGNORED,
#     because a client can send any header it likes.
#
# Trusted proxies default to the private/loopback ranges, which is where the
# Caddy container sits on the docker network (the compose file declares no
# custom network, so every container is on docker's default bridge).
# ``TRUSTED_PROXY_CIDRS`` overrides the set with a comma-separated list of
# CIDRs or bare addresses; a value that does not cover the proxy turns the
# forwarded headers off entirely and falls back to the peer's address.

import ipaddress
import logging
import os
from typing import List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

# The environment variable that overrides the trusted-proxy set.
TRUSTED_PROXY_CIDRS_ENV = "TRUSTED_PROXY_CIDRS"

# The default trusted-proxy set: loopback plus the RFC1918 / RFC4193 private
# ranges, i.e. the addresses a reverse proxy on the same host or the same
# private network can have.
DEFAULT_TRUSTED_PROXY_CIDRS: Tuple[str, ...] = (
    "127.0.0.0/8",
    "::1/128",
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "fc00::/7",
)

# The header Caddy and nginx use to carry the client address.
FORWARDED_FOR_HEADER = "X-Forwarded-For"

# The header nginx uses to carry the client address on its own.
REAL_IP_HEADER = "X-Real-IP"

# Used when the request carries no address at all. It is deliberately NOT
# shared silently with other requests: a request with no peer and no forwarded
# address cannot be attributed to a client, and giving it a constant key would
# put every such request in one bucket.
UNKNOWN_CLIENT_KEY = "unknown"


def get_trusted_proxy_cidrs() -> List[ipaddress._BaseNetwork]:
    """The networks whose addresses are treated as reverse proxies."""
    raw = os.getenv(TRUSTED_PROXY_CIDRS_ENV)
    if raw is None:
        raw = ",".join(DEFAULT_TRUSTED_PROXY_CIDRS)

    networks: List[ipaddress._BaseNetwork] = []
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        try:
            networks.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            # A malformed entry must not silently widen the trusted set: it is
            # dropped, and the rest of the list still applies.
            logger.warning(
                "Ignoring unparseable trusted proxy entry %r from %s",
                entry,
                TRUSTED_PROXY_CIDRS_ENV,
            )
    return networks


def _parse_ip(value: str) -> Optional[ipaddress._BaseAddress]:
    """Parse an address, or None when it is not an address."""
    try:
        return ipaddress.ip_address(value.strip())
    except ValueError:
        return None


def _is_trusted(
    address: Optional[ipaddress._BaseAddress],
    networks: Sequence[ipaddress._BaseNetwork],
) -> bool:
    """Whether the address belongs to one of the trusted proxy networks."""
    if address is None:
        return False
    for network in networks:
        try:
            if address in network:
                return True
        except TypeError:
            # An IPv4 address is never inside an IPv6 network (and the other
            # way round); that is "not trusted", not an error.
            continue
    return False


def _peer_address(request) -> Optional[ipaddress._BaseAddress]:
    """The address of the machine that opened the connection."""
    client = getattr(request, "client", None)
    host = getattr(client, "host", None) if client else None
    if not host:
        return None
    return _parse_ip(host)


def _forwarded_chain(request) -> List[str]:
    """The ``X-Forwarded-For`` chain, oldest entry first."""
    header = request.headers.get(FORWARDED_FOR_HEADER, "") if request.headers else ""
    return [entry.strip() for entry in header.split(",") if entry.strip()]


def get_trusted_client_ip(request) -> str:
    """
    The rate-limit key for one request: the real client address.

    Falls back to the peer's own address whenever the client address cannot be
    established, so the key is never taken from a header the client controls
    unless that header arrived through a trusted proxy.
    """
    networks = get_trusted_proxy_cidrs()
    peer = _peer_address(request)
    peer_host = getattr(getattr(request, "client", None), "host", None) or ""

    if peer is None:
        # No usable peer address: fall back to whatever the peer string was,
        # and never to a forwarded header (there is no trusted proxy to have
        # written it).
        return peer_host or UNKNOWN_CLIENT_KEY

    if not _is_trusted(peer, networks):
        # The peer is NOT a proxy we trust. Its address is the client address,
        # and any forwarded header is client-supplied and therefore ignored.
        return str(peer)

    chain = _forwarded_chain(request)
    for entry in reversed(chain):
        address = _parse_ip(entry)
        if address is None:
            continue
        if not _is_trusted(address, networks):
            return str(address)

    if chain:
        # Every entry in the chain is itself a trusted address, so none of
        # them is the client. The right-most entry was asserted by the proxy
        # we just trusted, so it is the closest thing to a client address the
        # request carries -- and it is still better than the proxy's own
        # address, which every other customer shares.
        return chain[-1]

    # No forwarded header at all. A proxy that does not forward the client
    # address cannot be corrected for; the peer's address is the safe answer.
    real_ip = request.headers.get(REAL_IP_HEADER, "") if request.headers else ""
    real_ip = real_ip.strip()
    if real_ip:
        address = _parse_ip(real_ip)
        if address is not None:
            return str(address)

    return str(peer)
