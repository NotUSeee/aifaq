from __future__ import annotations

import asyncio
import logging
import time
from typing import Any
from urllib.parse import urlsplit

import httpx

from . import USER_AGENT, ProbeResult
from .public_dns import RESOLVED, resolve_public

logger = logging.getLogger("status_service.probes.http")

DEGRADED_THRESHOLD_MS = 2000

# Set on the website result when an attempt asked the public resolvers:
# RESOLVED, NO_ADDRESS or UNREACHABLE (probes/public_dns.py). The scheduler
# reads it to judge a failed lookup of its own.
PUBLIC_LOOKUP_KEY = "public_lookup"

# Written on rows for services we could not look at this cycle because the
# website (our only window into the platform) was unreachable. remeasure.py
# matches the pre-rework spelling of this to find old guessed rows.
NOT_MEASURED_ERROR = "not measured: website unreachable"


def _classify(elapsed_ms: int, http_status: int) -> str:
    if 200 <= http_status < 300 and elapsed_ms < DEGRADED_THRESHOLD_MS:
        return "operational"
    if 200 <= http_status < 300:
        return "degraded"
    return "down"


async def probe_health(client: httpx.AsyncClient, base_url: str) -> ProbeResult:
    """Hit the public dashboard's /health endpoint. Maps to 'Public Site'."""
    return await _probe_one(client, base_url, "/health", "Public Site")


async def probe_readiness(
    client: httpx.AsyncClient,
    base_url: str,
    attempts: int = 1,
    retry_delay: float = 2.0,
    resolver_urls: list[str] | None = None,
) -> tuple[ProbeResult, dict[str, Any]]:
    """Hit /readiness, which returns dependency status (db, redis).

    Returns the parent probe plus the parsed body so the scheduler can
    derive db/redis ProbeResults from the same response.

    One failed request is not evidence of an outage. Over 2026-10-04..06
    this probe "failed" 11 times, each a single cycle, and the load
    balancer's own log shows none of those requests ever arrived: they
    died on the monitor's side of the internet while the site answered
    every request that reached it. So a failure is retried up to
    ``attempts`` times, ``retry_delay`` seconds apart (growing a little
    each time), and only reported when every attempt failed. Anything
    genuinely down fails the retries too.

    Retries alone did not stop it: the router on the monitor's network
    answers every lookup itself and can stay silent for longer than all
    the attempts take (probes/public_dns.py). So when an attempt gets no
    connection at all and ``resolver_urls`` are given, that attempt asks
    the public resolvers where the site is and tries once more at that
    address. An attempt that connected and then failed (an error status,
    no answer in time) is the site's own answer and is not tried again
    this way.
    """
    attempts = max(1, int(attempts))
    result, body = await _attempt(client, base_url, resolver_urls)
    tries = 1
    while result.status == "down" and tries < attempts:
        await asyncio.sleep(max(0.0, retry_delay) * tries)
        result, body = await _attempt(client, base_url, resolver_urls)
        tries += 1
    if result.status == "down":
        result.extra = {**(result.extra or {}), "attempts": tries}
    return result, body


async def _attempt(
    client: httpx.AsyncClient,
    base_url: str,
    resolver_urls: list[str] | None,
) -> tuple[ProbeResult, dict[str, Any]]:
    """One attempt: by name, then, when that got no connection, at the
    address the public resolvers give."""
    result, body, connected = await _readiness_once(client, base_url)
    host = urlsplit(base_url).hostname
    if result.status != "down" or connected or not resolver_urls or not host:
        return result, body
    lookup = await resolve_public(client, host, resolver_urls)
    if lookup.outcome != RESOLVED:
        logger.warning("website: no connection to %s, and public resolvers gave no address (%s: %s)",
                       host, lookup.outcome, lookup.detail)
        result.extra = {**(result.extra or {}), PUBLIC_LOOKUP_KEY: lookup.outcome}
        return result, body
    at_address, body, _connected = await _readiness_once(client, base_url, address=lookup.addresses[0])
    if at_address.status == "down":
        logger.warning("website: no connection to %s, nor at the address public resolvers gave (%s)",
                       host, at_address.error)
    else:
        logger.info("website: no connection to %s by name (%s); it answered at the address public "
                    "resolvers gave, so the lookup failed on the monitor's network", host, result.error)
    at_address.extra = {**(at_address.extra or {}), PUBLIC_LOOKUP_KEY: RESOLVED}
    return at_address, body


async def _readiness_once(
    client: httpx.AsyncClient,
    base_url: str,
    address: str | None = None,
) -> tuple[ProbeResult, dict[str, Any], bool]:
    """One request. With `address`, it goes to that address and still names
    the site in the Host header and the TLS handshake, so the certificate is
    checked against the site's name as usual. The last value says whether a
    connection was made (False: the lookup or the connect itself failed)."""
    started = time.perf_counter()
    url = f"{base_url.rstrip('/')}/readiness"
    headers = {"User-Agent": USER_AGENT}
    extensions = None
    if address:
        parts = urlsplit(url)
        host = parts.hostname or ""
        headers["Host"] = parts.netloc
        extensions = {"sni_hostname": host}
        url = parts._replace(netloc=address if parts.port is None else f"{address}:{parts.port}").geturl()
    try:
        r = await client.get(url, headers=headers, extensions=extensions)
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        body: dict[str, Any] = {}
        try:
            parsed = r.json()
            if isinstance(parsed, dict):
                body = parsed
        except Exception:
            pass
        status = _classify(elapsed_ms, r.status_code)
        result = ProbeResult(
            service_name="Public Site",
            status=status,
            response_ms=elapsed_ms,
            http_status=r.status_code,
            source="external",
            extra=body,
            error=None if status != "down" else f"HTTP {r.status_code}",
        )
        return result, body, True
    except httpx.TimeoutException as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        return (
            ProbeResult(
                service_name="Public Site",
                status="down",
                response_ms=elapsed_ms,
                error="timeout",
                source="external",
            ),
            {},
            not isinstance(exc, httpx.ConnectTimeout),
        )
    except httpx.HTTPError as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        return (
            ProbeResult(
                service_name="Public Site",
                status="down",
                response_ms=elapsed_ms,
                error=(str(exc) or type(exc).__name__)[:200],
                source="external",
            ),
            {},
            not isinstance(exc, httpx.ConnectError),
        )


async def _probe_one(
    client: httpx.AsyncClient,
    base_url: str,
    path: str,
    service_name: str,
) -> ProbeResult:
    started = time.perf_counter()
    url = f"{base_url.rstrip('/')}{path}"
    try:
        r = await client.get(url, headers={"User-Agent": USER_AGENT})
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        return ProbeResult(
            service_name=service_name,
            status=_classify(elapsed_ms, r.status_code),
            response_ms=elapsed_ms,
            http_status=r.status_code,
            source="external",
        )
    except httpx.TimeoutException:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        return ProbeResult(
            service_name=service_name,
            status="down",
            response_ms=elapsed_ms,
            error="timeout",
            source="external",
        )
    except httpx.HTTPError as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        return ProbeResult(
            service_name=service_name,
            status="down",
            response_ms=elapsed_ms,
            error=(str(exc) or type(exc).__name__)[:200],
            source="external",
        )


def derive_db_redis(parent: ProbeResult, body: dict) -> list[ProbeResult]:
    """The platform's /readiness response includes db/redis fields
    (`"ok"` | `"timeout"` | `"error"` | `"unavailable"`). Map them to
    individual ProbeResults so the page shows a row per dependency.

    When the parent probe failed we learned NOTHING about the database or
    the cache, so they are reported `unknown`, not `down`. They used to be
    written `down` on the theory that a visitor could not reach them
    either, which published two outages per website blip for services
    whose own records show them up the whole time.
    """
    out: list[ProbeResult] = []
    for service_name, key in (("Database", "db"), ("Cache", "redis")):
        if parent.status in ("down", "unknown"):
            out.append(ProbeResult(
                service_name=service_name,
                status="unknown",
                error=NOT_MEASURED_ERROR,
                source="external",
            ))
            continue
        raw = body.get(key) if isinstance(body, dict) else None
        if raw == "ok":
            status = "operational"
        elif raw in ("timeout", "error"):
            status = "down"
        else:
            status = "unknown"
        out.append(ProbeResult(
            service_name=service_name,
            status=status,
            response_ms=parent.response_ms,
            source="external",
            error=None if status == "operational" else (raw or "no data"),
        ))
    return out
