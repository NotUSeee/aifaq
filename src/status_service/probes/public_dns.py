"""Ask public resolvers, over HTTPS and by address, where a name points.

The monitor's own lookups are not answered by the server they are sent to.
The router on its network answers every DNS question itself: a question sent
to an address where no DNS server runs gets an answer too, even with the
packet limited to one hop (measured on the monitor's machine and on a PC
beside it, 2026-12-11). Now and then that router takes seconds to answer, or
gives no answer. The website check then failed before a request left the
building. In every failed minute that was checked, the load balancer's log has
no request from the monitor, and every request that did arrive was answered in
about 40 ms. Each time, the public page showed a website incident, several
times a day.

DNS over HTTPS to an address (1.1.1.1, 8.8.8.8) needs no lookup of its own,
and the router cannot answer in the resolver's place. So it tells three
cases apart:

* the name resolves: the failed lookup was the monitor's network, and the
  site can still be checked at the address the resolvers gave;
* the name does not resolve (no such name, a failure at the domain's own name
  servers, no address record): that is real, visitors cannot reach the site
  either;
* no resolver can be reached: the monitor's own connection is in trouble,
  which the scheduler's self-check (probes/monitor.py) settles as before.
"""

from __future__ import annotations

import asyncio
import functools
import ipaddress
import logging
from dataclasses import dataclass, field

import httpx

from . import USER_AGENT

logger = logging.getLogger("status_service.probes.public_dns")

RESOLVED = "resolved"
NO_ADDRESS = "no address"
UNREACHABLE = "unreachable"

_TIMEOUT = httpx.Timeout(connect=3.0, read=3.0, write=3.0, pool=3.0)
_RCODE_NAMES = {1: "FORMERR", 2: "SERVFAIL", 3: "NXDOMAIN", 5: "REFUSED"}


@dataclass
class PublicLookup:
    """What the public resolvers said about a name.

    `outcome` is RESOLVED (with at least one IPv4 address), NO_ADDRESS (a
    resolver answered, and the answer had no address) or UNREACHABLE (no
    resolver gave a DNS answer at all)."""

    outcome: str
    addresses: list[str] = field(default_factory=list)
    detail: str = ""


def parse_resolver_urls(raw: str) -> list[str]:
    """The resolvers of PUBLIC_RESOLVER_URLS (comma separated). An entry that
    is not an http(s) URL with a host is left out, with a warning once per
    setting: one mistyped entry must not stop the check that runs when the
    site cannot be reached."""
    return list(_usable_urls(raw or ""))


@functools.lru_cache(maxsize=8)
def _usable_urls(raw: str) -> tuple[str, ...]:
    usable: list[str] = []
    for entry in (u.strip() for u in raw.split(",")):
        if not entry:
            continue
        try:
            url = httpx.URL(entry)
            ok = url.scheme in ("https", "http") and bool(url.host)
        except httpx.InvalidURL:
            ok = False
        if ok:
            usable.append(entry)
        else:
            logger.warning("PUBLIC_RESOLVER_URLS: %r is not a usable URL, left out", entry)
    return tuple(usable)


async def _ask(client: httpx.AsyncClient, url: str, host: str) -> PublicLookup:
    """One resolver, in the JSON form that Cloudflare (1.1.1.1/dns-query) and
    Google (8.8.8.8/resolve) both answer."""
    try:
        r = await client.get(
            url,
            params={"name": host, "type": "A"},
            headers={"accept": "application/dns-json", "User-Agent": USER_AGENT},
            timeout=_TIMEOUT,
        )
    except (httpx.HTTPError, httpx.InvalidURL, OSError) as exc:  # InvalidURL is not an HTTPError
        return PublicLookup(UNREACHABLE, detail=type(exc).__name__)
    if r.status_code != 200:
        return PublicLookup(UNREACHABLE, detail=f"HTTP {r.status_code}")
    try:
        body = r.json()
    except ValueError:
        body = None
    status = body.get("Status") if isinstance(body, dict) else None
    if not isinstance(status, int) or isinstance(status, bool):
        return PublicLookup(UNREACHABLE, detail="not a DNS answer")
    addresses: list[str] = []
    answers = body.get("Answer")
    for record in answers if isinstance(answers, list) else []:
        if not isinstance(record, dict) or record.get("type") != 1:
            continue        # a CNAME on the way, or another type: only addresses count
        try:
            addresses.append(str(ipaddress.IPv4Address(str(record.get("data", "")).strip())))
        except ValueError:
            continue
    if status == 0 and addresses:
        return PublicLookup(RESOLVED, addresses)
    return PublicLookup(NO_ADDRESS, detail=_RCODE_NAMES.get(status, f"rcode {status}") if status else "no address record")


async def resolve_public(client: httpx.AsyncClient, host: str, resolver_urls: list[str]) -> PublicLookup:
    """Ask every resolver at once. One that finds an address is enough (the
    name resolves for the world); otherwise a resolver's definite answer
    without one beats a resolver that could not be asked."""
    if not resolver_urls:
        return PublicLookup(UNREACHABLE, detail="no public resolvers configured")
    answers = await asyncio.gather(*(_ask(client, url, host) for url in resolver_urls))
    for answer in answers:
        if answer.outcome == RESOLVED:
            return answer
    refused = sorted({a.detail for a in answers if a.outcome == NO_ADDRESS})
    if refused:
        return PublicLookup(NO_ADDRESS, detail=", ".join(refused))
    return PublicLookup(UNREACHABLE, detail=", ".join(sorted({a.detail for a in answers})))
