"""Sunshine, o servidor de jogo que o app Moonlight usa (instalado à parte neste PC)."""

import asyncio
import time
import xml.etree.ElementTree as ET

import aiohttp

SERVERINFO = "http://127.0.0.1:47989/serverinfo"
CACHE_SECONDS = 30

_cache: tuple[float, dict | None] = (-CACHE_SECONDS, None)


async def info(http: aiohttp.ClientSession) -> dict | None:
    """{"uuid", "name"} com que o Moonlight conhece este PC, ou None se o Sunshine não estiver rodando."""
    global _cache
    checked, value = _cache
    if time.monotonic() - checked < CACHE_SECONDS:
        return value
    try:
        async with http.get(SERVERINFO, timeout=aiohttp.ClientTimeout(total=2)) as res:
            root = ET.fromstring(await res.read())
        uuid = root.findtext("uniqueid")
        value = {"uuid": uuid, "name": root.findtext("hostname")} if uuid else None
    except (aiohttp.ClientError, asyncio.TimeoutError, ET.ParseError):
        value = None
    _cache = (time.monotonic(), value)
    return value
