"""Server-side traffic stats for the site operator.

Nothing here runs in the browser or talks to a third party. A plain ASGI
middleware counts requests in memory; a background task writes a small JSON
file every few seconds into ``GQ_STATS_DIR`` (a bind-mounted drop directory the
host's read-only agent picks up for the operator's private dashboard).

What is recorded, and what is deliberately not:

* per-minute counts: requests, status classes, 429s, a coarse latency histogram,
  split by whether the client looks automated;
* per-route totals for the last hour, keyed by the route *template*
  (``/g/{slug}``), never the raw path, so scanners can't blow up cardinality;
* per-client counts for the current and previous hour, keyed by IP. They exist
  to spot extreme clients; the dashboard keeps them 14 days, then deletes them;
* distinct IPs per UTC day (a number, the set itself is never written);
* the User-Agent is only matched against a few patterns to get a class
  (browser / bot / tool / empty) and, for bots and tools only, the one word that
  names them ("AhrefsBot"), then dropped. The string itself is never stored, nothing
  is kept from a browser's, and it is never mixed into an identifier. No cookies, no
  fingerprinting, no request bodies.

Automation is allowed on this site; the point is to notice extremes, not to block.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from litestar.types import ASGIApp, Message, Receive, Scope, Send

log = logging.getLogger("webstats")

SCHEMA = 1
WRITE_EVERY_SECONDS = 15
KEEP_MINUTES = 70
MAX_ROUTES = 60
MAX_CLIENTS_PER_HOUR = 5000
MAX_UNIQUES = 200_000
TOP_CLIENTS = 25
# Upper bounds (ms) of the latency histogram buckets; one more bucket catches the rest.
LATENCY_BOUNDS_MS = (50, 100, 250, 500, 1000, 2500, 5000)

_TOOL = re.compile(
    r"curl|wget|python|httpx|aiohttp|requests|urllib|go-http|java/|okhttp|libwww|scrapy|"
    r"node-fetch|axios|undici|reqwest|php|ruby|perl|headless|phantom|puppeteer|playwright",
    re.I,
)
_BOT = re.compile(r"bot|crawl|spider|slurp|fetch|archive|monitor|check|preview|scan", re.I)


# One whole word of a bot's or tool's User-Agent that says what it is. Words that are part of a
# URL, domain or email are skipped, as are overlong ones.
_NAME = re.compile(r"(?<![\w.@/:+-])[A-Za-z][\w-]{1,39}(?![\w.@:-])", re.ASCII)
_GENERIC = {"bot", "robot", "crawler", "spider", "crawl", "fetch", "fetcher", "monitor", "preview"}


def bot_name(user_agent: str) -> str:
    """The name a bot or tool gives itself ("AhrefsBot", "curl"), or "". Self-reported, so it can
    be faked. Always "" for browsers."""
    if ua_class(user_agent) not in ("bot", "tool"):
        return ""
    for word in _NAME.findall(user_agent):
        # CUBOT is a phone brand: that would be a person's device, not a bot.
        if word.lower() in _GENERIC or word.lower().startswith("cubot"):
            continue
        if _BOT.search(word) or _TOOL.search(word) or word.lower() == "java":
            return word
    return ""


def ua_class(user_agent: str) -> str:
    """browser | bot | tool | empty."""
    if not user_agent.strip():
        return "empty"
    if _BOT.search(user_agent):
        return "bot"
    if _TOOL.search(user_agent):
        return "tool"
    return "browser"


def _bucket(ms: float) -> int:
    for i, bound in enumerate(LATENCY_BOUNDS_MS):
        if ms <= bound:
            return i
    return len(LATENCY_BOUNDS_MS)


def _new_minute() -> dict[str, Any]:
    return {
        "req": 0, "s2": 0, "s3": 0, "s4": 0, "s5": 0, "r429": 0, "automated": 0,
        "lat": [0] * (len(LATENCY_BOUNDS_MS) + 1),
    }  # fmt: skip


class Stats:
    def __init__(
        self,
        app: str,
        version: str,
        events: Callable[[], dict[str, Any]] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.app, self.version, self.events, self.clock = app, version, events, clock
        self.started = clock()
        self.minutes: dict[int, dict[str, Any]] = {}
        self.routes: dict[str, dict[str, Any]] = {}  # route -> counts, hour-decayed below
        self.route_hour = 0
        self.clients: dict[int, dict[str, dict[str, Any]]] = {}  # hour -> ip -> counts
        self.day = ""
        self.uniques: set[str] = set()

    # -- recording ---------------------------------------------------------------
    def record(self, ip: str, route: str, status: int, ms: float, user_agent: str) -> None:
        now = self.clock()
        minute, hour = int(now // 60) * 60, int(now // 3600) * 3600
        klass = ua_class(user_agent)
        automated = klass != "browser"

        m = self.minutes.setdefault(minute, _new_minute())
        m["req"] += 1
        m[f"s{status // 100}"] = m.get(f"s{status // 100}", 0) + 1
        m["r429"] += status == 429
        m["automated"] += automated
        m["lat"][_bucket(ms)] += 1
        for old in [t for t in self.minutes if t < minute - KEEP_MINUTES * 60]:
            del self.minutes[old]

        if hour != self.route_hour:
            self.routes, self.route_hour = {}, hour
        if route not in self.routes and len(self.routes) >= MAX_ROUTES:
            route = "other"
        r = self.routes.setdefault(route, {"req": 0, "s4": 0, "s5": 0, "lat_ms": 0.0})
        r["req"] += 1
        r["s4"] += status // 100 == 4
        r["s5"] += status // 100 == 5
        r["lat_ms"] += ms

        per_hour = self.clients.setdefault(hour, {})
        c = per_hour.get(ip)
        if c is None and len(per_hour) < MAX_CLIENTS_PER_HOUR:
            c = per_hour[ip] = {"req": 0, "s4": 0, "s429": 0, "s5": 0, "class": klass}
        if c is not None:
            c["req"] += 1
            c["s4"] += status // 100 == 4
            c["s429"] += status == 429
            c["s5"] += status // 100 == 5
            if automated and c["class"] == klass and (name := bot_name(user_agent)):
                c["bot"] = name
        for old in [h for h in self.clients if h < hour - 3600]:
            del self.clients[old]

        day = time.strftime("%Y-%m-%d", time.gmtime(now))
        if day != self.day:
            self.day, self.uniques = day, set()
        if len(self.uniques) < MAX_UNIQUES:
            self.uniques.add(ip)

    # -- output ------------------------------------------------------------------
    def snapshot(self) -> dict[str, Any]:
        now = self.clock()
        clients = [
            {"hour": hour, "ip": ip, **c}
            for hour, per_hour in self.clients.items()
            for ip, c in sorted(per_hour.items(), key=lambda kv: -kv[1]["req"])[:TOP_CLIENTS]
        ]
        routes = [
            {"route": r, "req": v["req"], "s4": v["s4"], "s5": v["s5"],
             "avg_ms": round(v["lat_ms"] / v["req"], 1)}
            for r, v in sorted(self.routes.items(), key=lambda kv: -kv[1]["req"])[:30]
        ]  # fmt: skip
        out: dict[str, Any] = {
            "schema": SCHEMA,
            "app": self.app,
            "version": self.version,
            "ts": round(now),
            "started": round(self.started),
            "latency_bounds_ms": list(LATENCY_BOUNDS_MS),
            "minutes": [{"t": t, **m} for t, m in sorted(self.minutes.items())],
            "routes": routes,
            "clients": clients,
            "uniques": {"day": self.day, "count": len(self.uniques)},
        }
        if self.events:
            try:
                out["events"] = self.events()
            except Exception:  # noqa: BLE001 - stats must never take the app down
                log.exception("stats events failed")
        return out

    def write(self, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        tmp = directory / "stats.json.tmp"
        tmp.write_text(json.dumps(self.snapshot(), separators=(",", ":")))
        os.chmod(tmp, 0o644)  # the host's agent runs as a different user
        os.replace(tmp, directory / "stats.json")


def route_template(scope: Scope) -> str:
    """The matched route's path template (``/g/{slug}``), or ``unmatched`` (404s, scanners)."""
    return scope.get("path_template") or "unmatched"


def install(app: Any, stats: Stats) -> None:
    """Wrap a Litestar app's top-level ASGI handler.

    Not ``middleware=[...]``: Litestar applies app-level middleware per matched route
    handler, so 404s -- the scanner traffic this exists to see -- would bypass it.
    """
    app.asgi_handler = _middleware(stats)(app.asgi_handler)


def _middleware(stats: Stats) -> Callable[[ASGIApp], ASGIApp]:
    def factory(app: ASGIApp) -> ASGIApp:
        async def wrapped(scope: Scope, receive: Receive, send: Send) -> None:
            if scope["type"] != "http":
                await app(scope, receive, send)
                return
            status = 500
            t0 = time.perf_counter()

            async def send_wrapper(message: Message) -> None:
                nonlocal status
                if message["type"] == "http.response.start":
                    status = message["status"]
                await send(message)

            try:
                await app(scope, receive, send_wrapper)
            finally:
                client = scope.get("client")
                headers = dict(scope.get("headers") or [])
                stats.record(
                    ip=client[0] if client else "unknown",
                    route="static"
                    if scope.get("path", "").startswith("/static/")
                    else route_template(scope),
                    status=status,
                    ms=(time.perf_counter() - t0) * 1000,
                    user_agent=headers.get(b"user-agent", b"").decode("latin-1")[:300],
                )

        return wrapped

    return factory


async def writer(stats: Stats, directory: Path) -> None:
    """Background task: dump the snapshot to disk every WRITE_EVERY_SECONDS."""
    while True:
        try:
            await asyncio.to_thread(stats.write, directory)
        except Exception:  # noqa: BLE001
            log.exception("writing stats failed")
        await asyncio.sleep(WRITE_EVERY_SECONDS)
