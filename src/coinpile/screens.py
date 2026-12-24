"""A short, look-only view of someone's money on a shared wall tablet.

FAITH checks who is standing there (signed in on that tablet, and their face seen just now), then asks for a ticket with a shared
key. The ticket opens the view once, within a minute. The view is not a sign-in: it has its own cookie that works on /screen only, so
no other part of Coinpile ever accepts it, and /screen has nothing that changes anything. It ends by itself, and FAITH can end it.

Who may be shown, and which accounts, is decided here (COINPILE_SCREEN_PEOPLE), not by FAITH. Everything is kept in memory: a restart
closes every view."""
import secrets
import threading
import time
from dataclasses import dataclass

from coinpile import ledger, plan
from coinpile.security import sha256

TICKET_SECONDS = 60
IDLE_SECONDS = 120
MAX_SECONDS = 600
MIN_KEY = 24
COOKIE = "coinpile_screen"
WALL_COOKIE = "coinpile_wall"          # marks a browser as a wall tablet: the Authentik gate never signs it in fully


@dataclass(frozen=True)
class Shown:
    handle: str                         # whose Coinpile
    accounts: tuple[str, ...] = ()      # only these accounts (a kid's card); empty = everything


@dataclass
class View:
    id: str
    person: str
    shown: Shown
    started: float
    last: float
    ticket: str | None = None           # hashes only
    cookie: str | None = None


def parse_people(text: str) -> dict[str, Shown]:
    """'wizard=alex; robin=alex/ff:12,ff:13': a FAITH person id, the Coinpile handle, and optionally the only accounts to show."""
    out = {}
    for part in (p.strip() for p in (text or "").split(";")):
        if not part:
            continue
        person, eq, rest = part.partition("=")
        handle, slash, accts = rest.partition("/")
        person, handle, accounts = person.strip(), handle.strip(), tuple(a.strip() for a in accts.split(",") if a.strip())
        if not (eq and person and handle) or person in out or (slash and not accounts):
            # a "/" with nothing after it must never turn into "show everything"
            raise ValueError(f"COINPILE_SCREEN_PEOPLE: '{part}' should look like person=handle or person=handle/account,account (each person once)")
        out[person] = Shown(handle, accounts)
    return out


class Screens:
    def __init__(self, key: str = "", people: str = "", clock=time.monotonic):
        if key and len(key) < MIN_KEY:
            raise ValueError(f"COINPILE_SCREEN_KEY needs at least {MIN_KEY} characters (openssl rand -hex 32)")
        self.key_hash, self.people, self.clock = sha256(key) if key else "", parse_people(people), clock
        self.lock, self.views = threading.Lock(), {}

    @property
    def on(self) -> bool:
        return bool(self.key_hash and self.people)

    def _live(self) -> list[View]:
        now = self.clock()
        self.views = {k: v for k, v in self.views.items()
                      if (now - v.started < TICKET_SECONDS if v.ticket else now - v.last < IDLE_SECONDS and now - v.started < MAX_SECONDS)}
        return list(self.views.values())

    def ticket(self, person: str, shown: Shown) -> tuple[str, str]:
        """A new one-use ticket. Whatever that person had open before is closed."""
        t, now = secrets.token_urlsafe(32), self.clock()
        with self.lock:
            for v in self._live():
                if v.person == person:
                    del self.views[v.id]
            v = View(secrets.token_urlsafe(12), person, shown, now, now, ticket=sha256(t))
            self.views[v.id] = v
        return t, v.id

    def redeem(self, ticket: str) -> tuple[str, View] | None:
        h, c = sha256(ticket or ""), secrets.token_urlsafe(32)
        with self.lock:
            v = next((v for v in self._live() if v.ticket == h), None)
            if not v:
                return None
            v.ticket, v.cookie, v.started, v.last = None, sha256(c), self.clock(), self.clock()
        return c, v

    def view(self, cookie: str | None, touch: bool = False) -> View | None:
        h = sha256(cookie or "")
        with self.lock:
            v = next((v for v in self._live() if v.cookie and v.cookie == h), None)
            if v and touch:
                v.last = self.clock()
            return v

    def left(self, v: View) -> int:
        now = self.clock()
        return max(0, int(min(IDLE_SECONDS - (now - v.last), MAX_SECONDS - (now - v.started))))

    def status(self, view_id: str) -> dict:
        with self.lock:
            v = next((v for v in self._live() if v.id == view_id), None)
            return {"open": bool(v), "waiting": bool(v and v.ticket), "idle_seconds": int(self.clock() - v.last) if v else None}

    def end(self, view_id: str) -> None:
        with self.lock:
            self.views.pop(view_id, None)


def _account(a: dict) -> dict:
    return {"name": a["name"], "institution": a["institution"], "kind": a["kind"], "balance": a["balance"], "currency": a["currency"], "updated": a["updated"]}


def _tx(t: dict) -> dict:
    return {k: t[k] for k in ("date", "name", "amount", "category", "account_name", "currency")}


def data(db, shown: Shown, today) -> dict:
    """What the page shows. With accounts set, only those accounts and their transactions: no totals, bills, goals or anything else."""
    month = today.strftime("%Y-%m-01")
    cur = ledger.main_currency(db) or "USD"
    if shown.accounts:
        accounts, txs, spent = [], [], 0.0
        for aid in shown.accounts:
            a = db.one("SELECT * FROM accounts WHERE id=?", (aid,))
            if a:
                accounts.append(_account(a))
                txs += ledger.query_transactions(db, account_id=aid, limit=40)["items"]
                spent -= ledger.query_transactions(db, account_id=aid, start=month, limit=1)["real_out"]
        txs.sort(key=lambda t: t["date"], reverse=True)
        return {"currency": cur, "limited": True, "accounts": accounts, "transactions": [_tx(t) for t in txs[:40]], "spent": round(spent, 2)}
    goals = [{"name": p["name"], "saved": p["current"], "target": p["target"], "by": p.get("target_date")} for p in plan._piggies(db)]
    goals += [{"name": g["name"], "saved": g["allocated"], "target": g["target"], "by": g.get("deadline")} for g in plan.goals_view(db, today, own_only=True)["items"] if g["status"] == "active"]
    return {"currency": cur, "limited": False, "net_worth": ledger.net_worth(db),
            "spent": round(sum(c["spent"] for c in ledger.spending_by_category(db, start=month)), 2),
            "categories": [{"name": c["category"], "spent": c["spent"]} for c in ledger.spending_by_category(db, start=month)[:8]],
            "accounts": [_account(a) for a in db.all("SELECT * FROM accounts ORDER BY kind, institution, name")],
            "bills": [{"date": i["date"], "name": i["name"], "amount": i["amount"]} for i in ledger.upcoming(db, 14, today)["items"] if i["payer"] == "me"][:20],
            "goals": goals, "transactions": [_tx(t) for t in ledger.query_transactions(db, limit=40)["items"]]}
