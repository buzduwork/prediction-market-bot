"""
DNS patch for py_clob_client.

Polymarket domains may be DNS-blocked on some networks.
This module patches socket.getaddrinfo to resolve blocked domains via Google DNS (8.8.8.8) 
before connecting. This preserves SNI and is more robust than transport-level patching.

Usage:
    from connectors.dns_patch import patch_clob_client, create_clob_client
    patch_clob_client()  # call once before using ClobClient
    client = create_clob_client()  # pre-configured client
"""

import subprocess
import re
import socket
import sys
from loguru import logger

# Cache resolved IPs
_dns_cache: dict[str, str] = {}

DOMAINS_TO_RESOLVE = [
    "clob.polymarket.com",
    "gamma-api.polymarket.com",
    "data-api.polymarket.com",
]

# Store original getaddrinfo
_orig_getaddrinfo = socket.getaddrinfo


def _nslookup(host: str) -> str | None:
    """Resolve hostname to IPv4 via Google DNS."""
    if host in _dns_cache:
        return _dns_cache[host]
    try:
        result = subprocess.run(
            ["nslookup", host, "8.8.8.8"],
            capture_output=True, text=True, timeout=5,
        )
        # Handle cases where nslookup might not be on path or fail
        if result.returncode != 0:
            return None
            
        ipv4s = re.findall(r"(\d+\.\d+\.\d+\.\d+)", result.stdout)
        ipv4s = [ip for ip in ipv4s if ip != "8.8.8.8"]
        if ipv4s:
            _dns_cache[host] = ipv4s[0]
            # logger.debug(f"DNS: {host} -> {ipv4s[0]}")
            return ipv4s[0]
    except Exception as e:
        logger.warning(f"DNS resolve failed for {host}: {e}")
    return None


def patched_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    if host in DOMAINS_TO_RESOLVE:
        ip = _nslookup(host)
        if ip:
            # logger.debug(f"Intercepted getaddrinfo for {host} -> {ip}")
            return _orig_getaddrinfo(ip, port, family, type, proto, flags)
    return _orig_getaddrinfo(host, port, family, type, proto, flags)


def patch_clob_client():
    """Globally patch socket.getaddrinfo."""
    if socket.getaddrinfo != patched_getaddrinfo:
        socket.getaddrinfo = patched_getaddrinfo
        # logger.info("DNS patch (socket.getaddrinfo) applied")


def create_clob_client():
    """Create a fully configured ClobClient with DNS patch and API creds."""
    from py_clob_client import ClobClient, ApiCreds
    from py_clob_client.constants import POLYGON
    from config import settings

    patch_clob_client()

    key = settings.POLYMARKET_KEY
    if not key:
        raise ValueError("POLYMARKET_KEY not set in .env")

    # Build client with or without API credentials
    kwargs = {
        "host": "https://clob.polymarket.com",
        "chain_id": POLYGON,
        "key": key,
    }

    funder_val = settings.POLYMARKET_FUNDER
    if funder_val: funder_val = funder_val.strip(' "\'')
    
    if funder_val and funder_val.startswith("0x"):
        kwargs["funder"] = funder_val
        kwargs["signature_type"] = settings.POLYMARKET_SIGNATURE_TYPE
        logger.info(f"Polymarket: using Proxy Wallet {funder_val} (type {settings.POLYMARKET_SIGNATURE_TYPE})")
    else:
        logger.info("Polymarket: using EOA Wallet (direct signer)")

    if settings.POLYMARKET_API_KEY:
        kwargs["creds"] = ApiCreds(
            api_key=settings.POLYMARKET_API_KEY,
            api_secret=settings.POLYMARKET_API_SECRET,
            api_passphrase=settings.POLYMARKET_API_PASSPHRASE,
        )
        logger.debug("Polymarket: API credentials loaded from config")

    client = ClobClient(**kwargs)
    try:
        logger.info(f"Polymarket Client: Signer Address = {client.get_address()}")
    except Exception:
        pass
    return client
