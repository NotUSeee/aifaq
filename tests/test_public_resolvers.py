"""A failed lookup on the monitor's own network is not a website outage.

The router on the monitor's network answers every DNS question itself and now
and then not at all. The website check then got no connection, the load
balancer never saw a request, and the page published a website incident
(several a day in December 2026). When a check gets no connection, it now asks
public resolvers over HTTPS, at an address, where the site is, and checks the
site there. These pin both halves: the router's silence is no longer an
outage, and a real one still is.
"""

from __future__ import annotations

import logging

import httpx
import pytest

from status_service import db
from status_service.aggregator import latest_per_service, overall_status
from status_service.config import get_settings, reset_settings
from status_service.probes import ProbeResult
from status_service.probes.http import PUBLIC_LOOKUP_KEY, probe_readiness
from status_service.probes.public_dns import (
    NO_ADDRESS,
    RESOLVED,
    UNREACHABLE,
    parse_resolver_urls,
    resolve_public,
)
from status_service.scheduler import LOOKUP_ONLY_HERE_ERROR, MONITOR_SERVICE, Scheduler
from tests.test_measurement import BASE, CONTROLS, DISCORD, _healthy, _rows, _statuses

HOST = "test.example.com"
RESOLVER_A = "https://resolver-a.example/dns-query"
RESOLVER_B = "https://resolver-b.example/resolve"
RESOLVERS = [RESOLVER_A, RESOLVER_B]
ADDRESS = "203.0.113.10"        # a documentation address: the site as the resolvers give it
AT_ADDRESS = f"https://{ADDRESS}/readiness"
READY = {"ok": True, "db": "ok", "redis": "ok"}


def _answer(status: int = 0, addresses: tuple[str, ...] = (), cname: bool = False) -> httpx.Response:
    """A DNS-over-HTTPS answer in the JSON form both resolvers use."""
    records = []
    if cname:
        records.append({"name": HOST, "type": 5, "TTL": 300, "data": "edge.example.net."})
    records += [{"name": HOST, "type": 1, "TTL": 300, "data": a} for a in addresses]
    body = {"Status": status, "TC": False, "RD": True, "RA": True, "Question": [{"name": HOST, "type": 1}]}
    if records:
        body["Answer"] = records
    return httpx.Response(200, json=body)


def _resolvers(respx_mock, a, b=None):
    """Routes for the two resolvers; each answer is a response or an exception."""
    routes = []
    for host, path, answer in (("resolver-a.example", "/dns-query", a), ("resolver-b.example", "/resolve", b or a)):
        route = respx_mock.get(host=host, path=path)
        if isinstance(answer, Exception):
            route.mock(side_effect=answer)
        else:
            route.mock(return_value=answer)
        routes.append(route)
    return routes


# ── the resolvers ─────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_name_the_resolvers_know_is_resolved(respx_mock):
    a, b = _resolvers(respx_mock, _answer(addresses=(ADDRESS,), cname=True), httpx.ConnectError("no route"))
    async with httpx.AsyncClient() as client:
        lookup = await resolve_public(client, HOST, RESOLVERS)
    assert lookup.outcome == RESOLVED and lookup.addresses == [ADDRESS]   # the CNAME on the way is not an address
    request = a.calls.last.request
    assert dict(request.url.params) == {"name": HOST, "type": "A"}
    assert request.headers["accept"] == "application/dns-json"
    assert b.called


@pytest.mark.asyncio
async def test_one_resolver_with_an_address_is_enough(respx_mock):
    _resolvers(respx_mock, _answer(status=2), _answer(addresses=(ADDRESS, "203.0.113.11")))
    async with httpx.AsyncClient() as client:
        lookup = await resolve_public(client, HOST, RESOLVERS)
    assert lookup.outcome == RESOLVED and lookup.addresses == [ADDRESS, "203.0.113.11"]


@pytest.mark.asyncio
@pytest.mark.parametrize("answer,detail", [
    (_answer(status=3), "NXDOMAIN"),
    (_answer(status=2), "SERVFAIL"),
    (_answer(status=0), "no address record"),
    # Only IPv4 address records count; anything else in the answer is not an address.
    (httpx.Response(200, json={"Status": 0, "Answer": [{"type": 28, "data": "2001:db8::1"},
                                                       {"type": 1, "data": "not an address"},
                                                       {"type": 16, "data": "203.0.113.99"}]}),
     "no address record"),
    # Addresses inside a failure answer are not trusted.
    (httpx.Response(200, json={"Status": 2, "Answer": [{"type": 1, "data": ADDRESS}]}), "SERVFAIL"),
])
async def test_an_answer_without_an_address_is_no_address(respx_mock, answer, detail):
    _resolvers(respx_mock, answer)
    async with httpx.AsyncClient() as client:
        lookup = await resolve_public(client, HOST, RESOLVERS)
    assert (lookup.outcome, lookup.addresses, lookup.detail) == (NO_ADDRESS, [], detail)


@pytest.mark.asyncio
async def test_a_definite_answer_beats_a_resolver_that_could_not_be_asked(respx_mock):
    _resolvers(respx_mock, httpx.ConnectTimeout("slow"), _answer(status=3))
    async with httpx.AsyncClient() as client:
        lookup = await resolve_public(client, HOST, RESOLVERS)
    assert lookup.outcome == NO_ADDRESS and lookup.detail == "NXDOMAIN"


@pytest.mark.asyncio
@pytest.mark.parametrize("a,b", [
    (httpx.ConnectError("no route"), httpx.ConnectTimeout("slow")),
    (httpx.Response(503), httpx.Response(200, text="<html>not json</html>")),
    (httpx.Response(200, json={"Status": True}), httpx.Response(200, json=["not", "an", "answer"])),
    # An error page is not an answer, whatever it contains.
    (httpx.Response(503, json={"Status": 0, "Answer": [{"type": 1, "data": ADDRESS}]}), httpx.Response(404)),
])
async def test_resolvers_that_give_no_dns_answer_are_unreachable(respx_mock, a, b):
    _resolvers(respx_mock, a, b)
    async with httpx.AsyncClient() as client:
        lookup = await resolve_public(client, HOST, RESOLVERS)
    assert lookup.outcome == UNREACHABLE and lookup.addresses == []


@pytest.mark.asyncio
async def test_no_resolvers_configured_asks_nobody():
    async with httpx.AsyncClient() as client:
        lookup = await resolve_public(client, HOST, [])
    assert lookup.outcome == UNREACHABLE


# ── the website check ─────────────────────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("by_name", [httpx.ConnectError("[Errno -3] Temporary failure in name resolution"),
                                     httpx.ConnectTimeout("lookup took too long")])
async def test_no_connection_by_name_is_checked_at_the_address_the_resolvers_give(respx_mock, by_name):
    named = respx_mock.get(f"{BASE}/readiness").mock(side_effect=by_name)
    _resolvers(respx_mock, _answer(addresses=(ADDRESS,)))
    at_address = respx_mock.get(AT_ADDRESS).mock(return_value=httpx.Response(200, json=READY))
    async with httpx.AsyncClient() as client:
        result, body = await probe_readiness(client, BASE, attempts=3, retry_delay=0, resolver_urls=RESOLVERS)
    assert result.status == "operational" and result.http_status == 200 and body == READY
    assert result.extra[PUBLIC_LOOKUP_KEY] == RESOLVED
    assert named.call_count == 1                 # answered in the first attempt: nothing to retry
    request = at_address.calls.last.request
    # Sent to the address, still naming the site: the Host header, and the TLS
    # handshake, so the certificate is checked against the site's name.
    assert request.headers["host"] == HOST
    assert request.extensions["sni_hostname"] == HOST


@pytest.mark.asyncio
async def test_a_port_in_the_site_address_is_kept(respx_mock):
    respx_mock.get("https://test.example.com:8443/readiness").mock(side_effect=httpx.ConnectError("lookup"))
    _resolvers(respx_mock, _answer(addresses=(ADDRESS,)))
    at_address = respx_mock.get(f"https://{ADDRESS}:8443/readiness").mock(return_value=httpx.Response(200, json=READY))
    async with httpx.AsyncClient() as client:
        result, _ = await probe_readiness(client, "https://test.example.com:8443/", resolver_urls=RESOLVERS)
    assert result.status == "operational"
    request = at_address.calls.last.request
    assert request.headers["host"] == f"{HOST}:8443" and request.extensions["sni_hostname"] == HOST


@pytest.mark.asyncio
@pytest.mark.parametrize("by_name,status", [
    (httpx.Response(200, json=READY), "operational"),
    (httpx.Response(503), "down"),                     # the site's own answer
    (httpx.ReadTimeout("connected, no answer"), "down"),  # connected: the lookup was fine
])
async def test_a_check_that_reached_the_site_never_asks_the_resolvers(respx_mock, by_name, status):
    route = respx_mock.get(f"{BASE}/readiness")
    if isinstance(by_name, Exception):
        route.mock(side_effect=by_name)
    else:
        route.mock(return_value=by_name)
    a, b = _resolvers(respx_mock, _answer(addresses=(ADDRESS,)))
    async with httpx.AsyncClient() as client:
        result, _ = await probe_readiness(client, BASE, attempts=2, retry_delay=0, resolver_urls=RESOLVERS)
    assert result.status == status
    assert not a.called and not b.called
    assert PUBLIC_LOOKUP_KEY not in (result.extra or {})


@pytest.mark.asyncio
async def test_a_site_down_at_its_address_too_is_down_after_every_attempt(respx_mock):
    named = respx_mock.get(f"{BASE}/readiness").mock(side_effect=httpx.ConnectError("lookup"))
    _resolvers(respx_mock, _answer(addresses=(ADDRESS,)))
    at_address = respx_mock.get(AT_ADDRESS).mock(side_effect=httpx.ConnectTimeout("no answer at the address"))
    async with httpx.AsyncClient() as client:
        result, body = await probe_readiness(client, BASE, attempts=3, retry_delay=0, resolver_urls=RESOLVERS)
    assert result.status == "down" and result.error == "timeout" and body == {}
    assert result.extra == {PUBLIC_LOOKUP_KEY: RESOLVED, "attempts": 3}
    assert named.call_count == 3 and at_address.call_count == 3


@pytest.mark.asyncio
async def test_a_name_that_resolves_nowhere_is_down(respx_mock):
    respx_mock.get(f"{BASE}/readiness").mock(side_effect=httpx.ConnectError("[Errno -2] Name or service not known"))
    _resolvers(respx_mock, _answer(status=3))
    at_address = respx_mock.get(AT_ADDRESS).mock(return_value=httpx.Response(200, json=READY))
    async with httpx.AsyncClient() as client:
        result, _ = await probe_readiness(client, BASE, attempts=2, retry_delay=0, resolver_urls=RESOLVERS)
    assert result.status == "down" and result.error.startswith("[Errno -2]")
    assert result.extra == {PUBLIC_LOOKUP_KEY: NO_ADDRESS, "attempts": 2}
    assert not at_address.called


@pytest.mark.asyncio
async def test_without_resolvers_the_check_is_as_before(respx_mock):
    respx_mock.get(f"{BASE}/readiness").mock(side_effect=httpx.ConnectError("lookup"))
    async with httpx.AsyncClient() as client:
        result, _ = await probe_readiness(client, BASE, attempts=2, retry_delay=0, resolver_urls=[])
    assert result.status == "down" and result.extra == {"attempts": 2}



def test_a_mistyped_resolver_url_is_left_out(caplog):
    raw = "https://1.1.1.1:443x/dns-query, https://8.8.8.8/resolve, ftp://x.example/y, nohost, https:///dns-query"
    with caplog.at_level(logging.WARNING, logger="status_service.probes.public_dns"):
        assert parse_resolver_urls(raw) == ["https://8.8.8.8/resolve"]
    assert len([r for r in caplog.records if "left out" in r.getMessage()]) == 4
    assert parse_resolver_urls("") == [] and parse_resolver_urls(" , ") == []


@pytest.mark.asyncio
async def test_a_resolver_url_httpx_cannot_read_is_unreachable_not_a_crash():
    async with httpx.AsyncClient() as client:
        answer = await resolve_public(client, HOST, ["https://1.1.1.1:443x/dns-query"])
    assert answer.outcome == UNREACHABLE and answer.detail == "InvalidURL"


# ── a whole cycle ─────────────────────────────────────────────────────────

@pytest.fixture
def sched(monkeypatch):
    """The scheduler with the public resolvers on, its own lookup and the
    certificate check faked, and retries that do not sleep."""
    monkeypatch.setenv("PROBE_RETRY_DELAY_SECONDS", "0")
    monkeypatch.setenv("MONITOR_CONTROL_URLS", ",".join(CONTROLS))
    monkeypatch.setenv("DISCORD_STATUS_URL", DISCORD)
    monkeypatch.setenv("PUBLIC_RESOLVER_URLS", ",".join(RESOLVERS))
    reset_settings()
    state = {"dns": "operational"}

    async def fake_dns(base_url, timeout=3.0, attempts=1, retry_delay=1.0):
        st = state["dns"]
        return ProbeResult(service_name="DNS", status=st, response_ms=12, source="dns",
                           error=None if st == "operational" else "resolve timeout")

    async def fake_ssl(base_url, warn_days, critical_days, timeout=5.0):
        return ProbeResult(service_name="SSL Certificate", status="operational", response_ms=140,
                           source="ssl", extra={"days_left": 60})

    monkeypatch.setattr("status_service.scheduler.probe_dns", fake_dns)
    monkeypatch.setattr("status_service.scheduler.probe_ssl", fake_ssl)
    s = Scheduler(get_settings())
    s.dns_state = state
    return s


def _open_incidents() -> set[str]:
    with db.connect() as conn:
        return {r["service_name"] for r in conn.execute("SELECT service_name FROM incidents WHERE resolved=0")}


@pytest.mark.asyncio
async def test_the_routers_silence_is_not_an_outage(respx_mock, sched):
    """Production, 2026-12-11: no connection by name, our own lookup slow or
    failing, the site fine. Before: a website incident."""
    _healthy(respx_mock)
    respx_mock.get(f"{BASE}/readiness").mock(side_effect=httpx.ConnectTimeout("lookup took too long"))
    _resolvers(respx_mock, _answer(addresses=(ADDRESS,)))
    respx_mock.get(AT_ADDRESS).mock(return_value=httpx.Response(200, json=READY))
    controls = [respx_mock.get(url).mock(return_value=httpx.Response(204)) for url in CONTROLS]
    sched.dns_state["dns"] = "down"
    await sched._cycle()

    st = _statuses()
    assert st["Public Site"] == "operational"
    assert st["Database"] == "operational" and st["Bot"] == "operational"
    assert st["DNS"] == "unknown"
    assert _rows("DNS")[-1]["error"] == "lookup failed while the site answered"
    assert overall_status(latest_per_service()) == "operational"
    assert _open_incidents() == set()
    assert not any(c.called for c in controls)     # nothing failed, so the monitor did not doubt itself
    await sched.aclose()


@pytest.mark.asyncio
async def test_a_site_that_is_down_at_its_address_is_still_an_outage(respx_mock, sched):
    _healthy(respx_mock)
    await sched._cycle()                       # a healthy minute first

    respx_mock.get(f"{BASE}/readiness").mock(side_effect=httpx.ConnectError("connection refused"))
    _resolvers(respx_mock, _answer(addresses=(ADDRESS,)))
    respx_mock.get(AT_ADDRESS).mock(side_effect=httpx.ConnectError("connection refused"))
    for url in CONTROLS:
        respx_mock.get(url).mock(return_value=httpx.Response(204))
    sched.dns_state["dns"] = "down"
    await sched._cycle()

    st = _statuses()
    assert st["Public Site"] == "down"
    assert overall_status(latest_per_service()) == "outage"
    assert _open_incidents() == {"Public Site"}
    # The name is fine for the world: our failed lookup is not a second outage.
    assert st["DNS"] == "unknown"
    assert _rows("DNS")[-1]["error"] == LOOKUP_ONLY_HERE_ERROR
    await sched.aclose()


@pytest.mark.asyncio
async def test_a_name_that_resolves_nowhere_is_down_on_both_rows(respx_mock, sched):
    _healthy(respx_mock)
    respx_mock.get(f"{BASE}/readiness").mock(side_effect=httpx.ConnectError("[Errno -2] Name or service not known"))
    _resolvers(respx_mock, _answer(status=3))
    for url in CONTROLS:
        respx_mock.get(url).mock(return_value=httpx.Response(204))
    sched.dns_state["dns"] = "down"
    await sched._cycle()

    st = _statuses()
    assert st["Public Site"] == "down" and st["DNS"] == "down"
    assert _open_incidents() == {"Public Site", "DNS"}
    await sched.aclose()


@pytest.mark.asyncio
async def test_no_connection_anywhere_is_still_the_monitors_own_problem(respx_mock, sched):
    """The resolvers cannot be reached either, and neither can the control
    endpoints: the monitor is offline, as before. No downtime."""
    _healthy(respx_mock)
    respx_mock.get(f"{BASE}/readiness").mock(side_effect=httpx.ConnectError("network unreachable"))
    _resolvers(respx_mock, httpx.ConnectError("network unreachable"))
    for url in CONTROLS:
        respx_mock.get(url).mock(side_effect=httpx.ConnectError("network unreachable"))
    sched.dns_state["dns"] = "down"
    await sched._cycle()

    st = _statuses()
    assert st["Public Site"] == "unknown" and st["DNS"] == "unknown"
    assert _rows("Public Site")[-1]["error"] == "monitor offline"
    assert _rows(MONITOR_SERVICE)[-1]["status"] == "down"
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM incidents").fetchone()["n"] == 0
    await sched.aclose()


@pytest.mark.asyncio
async def test_a_failed_lookup_next_to_a_site_error_asks_the_resolvers(respx_mock, sched):
    """The site answered with an error (connected, so the website check did
    not ask), and our own lookup failed a moment later. The scheduler asks:
    the name is fine, so only the website is down."""
    _healthy(respx_mock)
    respx_mock.get(f"{BASE}/readiness").mock(return_value=httpx.Response(503))
    a, _b = _resolvers(respx_mock, _answer(addresses=(ADDRESS,)))
    for url in CONTROLS:
        respx_mock.get(url).mock(return_value=httpx.Response(204))
    sched.dns_state["dns"] = "down"
    await sched._cycle()

    st = _statuses()
    assert st["Public Site"] == "down" and st["DNS"] == "unknown"
    assert _rows("DNS")[-1]["error"] == LOOKUP_ONLY_HERE_ERROR
    assert _open_incidents() == {"Public Site"}
    assert a.call_count == 1
    await sched.aclose()


@pytest.mark.asyncio
async def test_a_healthy_cycle_asks_the_resolvers_nothing(respx_mock, sched):
    _healthy(respx_mock)
    a, b = _resolvers(respx_mock, _answer(addresses=(ADDRESS,)))
    await sched._cycle()
    assert _statuses()["Public Site"] == "operational"
    assert not a.called and not b.called
    await sched.aclose()


@pytest.mark.asyncio
async def test_a_mistyped_resolver_setting_does_not_stop_the_cycle(respx_mock, sched, monkeypatch):
    """One entry httpx cannot read. Before, the cycle raised exactly when the
    site could not be reached by name, and wrote no rows."""
    monkeypatch.setenv("PUBLIC_RESOLVER_URLS", f"https://1.1.1.1:443x/dns-query,{RESOLVER_A}")
    reset_settings()
    s = Scheduler(get_settings())
    _healthy(respx_mock)
    respx_mock.get(f"{BASE}/readiness").mock(side_effect=httpx.ConnectTimeout("lookup took too long"))
    a, _ = _resolvers(respx_mock, _answer(addresses=(ADDRESS,)))
    respx_mock.get(AT_ADDRESS).mock(return_value=httpx.Response(200, json=READY))
    sched.dns_state["dns"] = "down"
    await s._cycle()

    assert a.called
    assert _statuses()["Public Site"] == "operational"
    assert _open_incidents() == set()
    await s.aclose()
    await sched.aclose()


@pytest.mark.asyncio
async def test_a_site_down_at_its_address_while_our_lookups_fail_is_still_an_outage(respx_mock, sched):
    """The control endpoints are asked by name, so while the router drops
    lookups they fail too. A public resolver that answered this cycle already
    shows the connection works: the outage is not hidden as "monitor offline"."""
    _healthy(respx_mock)
    await sched._cycle()                       # a healthy minute first

    respx_mock.get(f"{BASE}/readiness").mock(side_effect=httpx.ConnectTimeout("lookup took too long"))
    _resolvers(respx_mock, _answer(addresses=(ADDRESS,)))
    respx_mock.get(AT_ADDRESS).mock(side_effect=httpx.ConnectError("connection refused"))
    controls = [
        respx_mock.get(url).mock(side_effect=httpx.ConnectError("[Errno -3] Temporary failure in name resolution"))
        for url in CONTROLS
    ]
    sched.dns_state["dns"] = "down"
    await sched._cycle()

    st = _statuses()
    assert st["Public Site"] == "down"
    assert _open_incidents() == {"Public Site"}
    assert not any(c.called for c in controls)
    await sched.aclose()
