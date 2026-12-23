import json
from pathlib import Path

from litestar.testing import TestClient

from giveaway_quest import webstats
from giveaway_quest.app import app, stats


class Clock:
    def __init__(self, t: float = 1_800_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def make(clock=None, **kw):
    return webstats.Stats("t", "1", clock=clock or Clock(), **kw)


def test_ua_classes():
    assert webstats.ua_class("") == "empty"
    assert webstats.ua_class("Mozilla/5.0 (X11; Linux) Firefox/120") == "browser"
    assert webstats.ua_class("curl/8.5") == "tool"
    assert webstats.ua_class("python-httpx/0.28") == "tool"
    assert webstats.ua_class("Mozilla/5.0 (compatible; Googlebot/2.1)") == "bot"


def test_bot_name_is_one_word_and_never_from_a_browser():
    for ua, name in {
        "Mozilla/5.0 (compatible; AhrefsBot/7.0; +http://ahrefs.com/robot/)": "AhrefsBot",
        "Mozilla/5.0 (compatible; MJ12bot/v1.4.8; http://mj12bot.com/)": "MJ12bot",
        "python-requests/2.32": "python-requests",
        "curl/8.5": "curl",
        "Java/17.0.1": "Java",
        "Mozilla/5.0 (compatible; bot; me.bot@example.com; https://example.com/bot.html)": "",
        "x" * 60 + "bot/1.0": "",
        "Mozilla/5.0 (Linux; Android 9; CUBOT_X19) Chrome/120": "",
        "Mozilla/5.0 (X11; Linux) Firefox/120": "",
        "": "",
    }.items():
        assert webstats.bot_name(ua) == name, ua


def test_bot_name_is_reported_per_client():
    s = make()
    s.record("1.1.1.1", "/", 200, 5, "Mozilla/5.0 (compatible; AhrefsBot/7.0)")
    s.record("2.2.2.2", "/", 200, 5, "Mozilla/5.0 Firefox/120")
    s.record("2.2.2.2", "/", 200, 5, "curl/8.5")  # same address as a browser: left unnamed
    assert {c["ip"]: c.get("bot") for c in s.snapshot()["clients"]} == {
        "1.1.1.1": "AhrefsBot",
        "2.2.2.2": None,
    }


def test_counts_statuses_and_clients():
    s = make()
    s.record("1.1.1.1", "/g/{slug}", 200, 20, "Firefox")
    s.record("1.1.1.1", "/g/{slug}", 429, 1, "curl/8")
    s.record("2.2.2.2", "unmatched", 404, 1, "")
    snap = s.snapshot()
    (m,) = snap["minutes"]
    assert (m["req"], m["s2"], m["s4"], m["r429"], m["automated"]) == (3, 1, 2, 1, 2)
    top = {c["ip"]: c for c in snap["clients"]}
    assert top["1.1.1.1"]["req"] == 2 and top["1.1.1.1"]["s429"] == 1
    assert snap["uniques"]["count"] == 2


def test_user_agent_string_is_never_stored():
    s = make()
    s.record("1.1.1.1", "/", 200, 5, "SuperSecretAgent/9.9 (curl)")
    assert "SuperSecretAgent" not in json.dumps(s.snapshot())


def test_old_minutes_and_hours_are_pruned_and_uniques_reset_daily():
    clock = Clock()
    s = make(clock)
    s.record("1.1.1.1", "/", 200, 5, "x")
    clock.t += 3 * 86400
    s.record("2.2.2.2", "/", 200, 5, "x")
    snap = s.snapshot()
    assert len(snap["minutes"]) == 1 and len(snap["clients"]) == 1
    assert snap["uniques"]["count"] == 1


def test_route_cardinality_is_capped():
    s = make()
    for i in range(webstats.MAX_ROUTES + 20):
        s.record("1.1.1.1", f"/r{i}", 200, 1, "x")
    assert len(s.routes) == webstats.MAX_ROUTES + 1  # + "other"


def test_write_is_atomic_and_world_readable(tmp_path: Path):
    s = make()
    s.record("1.1.1.1", "/", 200, 5, "x")
    s.write(tmp_path)
    f = tmp_path / "stats.json"
    assert json.loads(f.read_text())["app"] == "t"
    assert f.stat().st_mode & 0o044 == 0o044 and not (tmp_path / "stats.json.tmp").exists()


def test_events_failure_does_not_break_snapshot():
    def boom():
        raise RuntimeError

    assert "events" not in make(events=boom).snapshot()


def test_middleware_records_route_template_and_unmatched():
    before = {r["route"]: r["req"] for r in stats.snapshot()["routes"]}
    with TestClient(app=app) as client:
        client.get("/robots.txt")
        client.get("/definitely/not/a/page", headers={"user-agent": "curl/8"})
    after = {r["route"]: r["req"] for r in stats.snapshot()["routes"]}
    assert after.get("/robots.txt", 0) == before.get("/robots.txt", 0) + 1
    assert after.get("unmatched", 0) == before.get("unmatched", 0) + 1


def test_terms_page_discloses_ip_retention(client):
    r = client.get("/terms")
    assert r.status_code == 200
    assert "14 days" in r.text and "IP address" in r.text
