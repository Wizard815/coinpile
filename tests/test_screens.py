"""The look-only view on a wall tablet: opened by FAITH's key, once, for a short time, and never more than looking."""
import pytest
from fastapi.testclient import TestClient

from coinpile import screens, web
from tests.test_coinpile import ALICE, TODAY, signed_in, world

KEY = "screen-key-0123456789abcdefghij"
FAITH = {"authorization": "Bearer " + KEY}


class Clock:
    t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def lab(tmp_path, monkeypatch):
    monkeypatch.setenv("COINPILE_SCREEN_KEY", KEY)
    monkeypatch.setenv("COINPILE_SCREEN_PEOPLE", "wizard=alice; robin=alice/ff:3; open-kid=alice; ghost=nobody")
    monkeypatch.setenv("COINPILE_AUTHENTIK_GATE_SECRET", "gate-secret-0123456789abcdef")
    clock = Clock()
    a = web.create_app(firefly_url="https://firefly.example.com", data_dir=str(tmp_path), firefly_transport=world().transport(), today=lambda: TODAY, screen_clock=clock)
    signed_in(a, ALICE)
    return a, clock


def ticket(a, person="wizard", **kw):
    r = TestClient(a).post("/screen/api/ticket", json={"person": person, **kw}, headers=FAITH)
    assert r.status_code == 200, r.text
    return r.json()


def opened(a, person="wizard", **kw):
    t, c = ticket(a, person, **kw), TestClient(a)
    assert c.post("/screen/open", json={"ticket": t["ticket"]}).status_code == 200
    return c, t["view"]


def test_a_ticket_needs_the_key_and_a_listed_person(lab):
    a, _ = lab
    c = TestClient(a)
    for h in ({}, {"authorization": "Bearer wrong"}):
        assert c.post("/screen/api/ticket", json={"person": "wizard"}, headers=h).status_code == 401
        assert c.post("/screen/api/status", json={"view": "x"}, headers=h).status_code == 401
        assert c.post("/screen/api/end", json={"view": "x"}, headers=h).status_code == 401
    assert c.post("/screen/api/ticket", json={"person": "sam"}, headers=FAITH).status_code == 404
    assert c.post("/screen/api/ticket", json={"person": "ghost"}, headers=FAITH).status_code == 409
    assert c.post("/screen/api/ticket", json={"person": "open-kid", "limited": True}, headers=FAITH).status_code == 403     # a kid never gets everything


def test_a_ticket_works_once_and_only_for_a_minute(lab):
    a, clock = lab
    t = ticket(a)["ticket"]
    assert TestClient(a).post("/screen/open", json={"ticket": t}, headers={"origin": "https://evil.example.com"}).status_code == 403
    assert TestClient(a).post("/screen/open", json={"ticket": t}).status_code == 200
    assert TestClient(a).post("/screen/open", json={"ticket": t}).status_code == 401
    late = ticket(a)["ticket"]
    clock.t += screens.TICKET_SECONDS
    assert TestClient(a).post("/screen/open", json={"ticket": late}).status_code == 401


def test_the_view_shows_money_but_opens_nothing_else(lab):
    a, _ = lab
    c, _ = opened(a)
    d = c.get("/screen/data").json()
    assert {x["name"] for x in d["accounts"]} >= {"Everyday Checking"} and len(d["accounts"]) == 4 and d["net_worth"] and d["transactions"] and d["goals"][0]["name"] == "Vacation"
    assert c.get("/screen/data").headers["cache-control"] == "no-store"
    assert c.get("/auth/me").json()["signed_in"] is False
    value = c.cookies.get(screens.COOKIE)
    for attempt in (c, TestClient(a, cookies={web.COOKIE: value})):              # not even its value put in the real sign-in's cookie
        for path in ("/api/accounts", "/api/settings", "/api/tokens", "/api/chats", "/api/banks", "/subscriptions.ics"):
            assert attempt.get(path).status_code == 401, path
        assert attempt.post("/api/tokens", json={"name": "x", "scopes": ["summary"]}).status_code == 401
        assert attempt.post("/api/refresh").status_code == 401
        assert attempt.post("/auth/logout/everywhere").status_code == 401


def test_a_kid_sees_only_the_listed_accounts(lab):
    a, _ = lab
    c, _ = opened(a, "robin", limited=True)
    d = c.get("/screen/data").json()
    assert d["limited"] is True and [x["name"] for x in d["accounts"]] == ["High Yield"]
    assert {t["account_name"] for t in d["transactions"]} == {"High Yield"}
    assert not {"net_worth", "bills", "goals", "categories"} & set(d)


def test_it_closes_when_quiet_at_the_limit_when_faith_says_and_when_they_leave(lab):
    a, clock = lab
    c, _ = opened(a)
    clock.t += screens.IDLE_SECONDS - 1
    c.get("/screen/data"), c.get("/screen/left")                                  # the page looking by itself is not a tap
    clock.t += 1
    assert c.get("/screen/data").status_code == 401 and c.post("/screen/tap").status_code == 401
    c, _ = opened(a)
    for _ in range(9):
        clock.t += 60
        assert c.post("/screen/tap").status_code == 200
    clock.t += 60
    assert c.post("/screen/tap").status_code == 401                               # ten minutes at most, tapping or not
    c, view = opened(a)
    f = TestClient(a)
    assert f.post("/screen/api/status", json={"view": view}, headers=FAITH).json()["open"] is True
    f.post("/screen/api/end", json={"view": view}, headers=FAITH)
    assert c.get("/screen/data").status_code == 401
    assert f.post("/screen/api/status", json={"view": view}, headers=FAITH).json()["open"] is False
    c, _ = opened(a)
    value = c.cookies.get(screens.COOKIE)
    assert c.post("/screen/close").status_code == 200
    assert TestClient(a, cookies={screens.COOKIE: value}).get("/screen/data").status_code == 401      # ended here, not only forgotten by the browser
    c, _ = opened(a)
    opened(a)
    assert c.get("/screen/data").status_code == 401                               # a new one closes the last


def test_a_wall_tablet_never_keeps_or_gets_a_full_sign_in(lab):
    a, _ = lab
    gate = {"x-authentik-gate": "gate-secret-0123456789abcdef", "x-authentik-email": "alice@example.com", "x-authentik-groups": "admin"}
    c = signed_in(a, ALICE)
    full = c.cookies.get(web.COOKIE)
    assert c.post("/screen/open", json={"ticket": ticket(a)["ticket"]}).status_code == 200
    assert TestClient(a, cookies={web.COOKIE: full}).get("/api/accounts").status_code == 401
    assert c.get("/auth/me", headers=gate).json()["signed_in"] is False
    c.post("/screen/close")
    assert c.get("/auth/me", headers=gate).json()["signed_in"] is False
    assert TestClient(a).get("/auth/me", headers=gate).json()["signed_in"] is True            # everyone else's browser is as before


def test_off_unless_set_and_a_wrong_setting_stops_the_start(tmp_path, monkeypatch):
    a = web.create_app(firefly_url="https://firefly.example.com", data_dir=str(tmp_path), firefly_transport=world().transport(), today=lambda: TODAY)
    assert TestClient(a).get("/screen").status_code == 404
    assert TestClient(a).post("/screen/api/ticket", json={"person": "wizard"}, headers={"authorization": "Bearer "}).status_code == 404
    assert screens.parse_people("a=x; b=y/ff:1, ff:2") == {"a": screens.Shown("x"), "b": screens.Shown("y", ("ff:1", "ff:2"))}
    for bad in ("a", "a=", "=x", "a=x/", "a=x/ ,", "a=x;a=y"):
        with pytest.raises(ValueError):
            screens.parse_people(bad)
    with pytest.raises(ValueError):
        screens.Screens("short", "a=x")
