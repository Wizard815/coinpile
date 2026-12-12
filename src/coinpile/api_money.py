"""HTTP routes for accounts, transactions, categories, subscriptions, savings, planner and overview.
Thin wrappers: the logic lives in ledger.py / recur.py so the agent uses exactly the same code."""
import uuid
from datetime import date, timedelta
from types import SimpleNamespace

from fastapi import HTTPException, Request
from coinpile.strict import BaseModel

import httpx

from coinpile import aicat, plaidplan, feed, ledger, recur, settings as cfg, sync


SAVINGS_KINDS = ("savings", "cd", "money_market", "bond", "hsa", "529", "cash", "other")


class Sub(BaseModel):
    name: str
    amount: float
    next_date: str
    cycle: str | None = None            # preset: weekly, monthly, quarterly, yearly ...
    every: int | None = None            # or custom: every N units
    unit: str | None = None
    currency: str = "USD"
    category: str = "Subscriptions"
    url: str = ""
    notes: str = ""
    active: bool = True
    account_id: str | None = None       # bound account: a Plaid one or one you made by hand
    payment_method: str = ""            # free text when there is no account to bind (cash, a friend's card)
    payer: str = "me"                   # me | other
    payer_name: str = ""
    notify_days: int = 3
    end_date: str | None = None
    times_left: int | None = None       # "this many more payments, then it is done" (pay in 4, a loan): sets end_date from next_date
    plan_total: int | None = None       # optional: how many payments the whole plan has (4 for pay in 4), to show "payment 2 of 4"


class AccountIn(BaseModel):
    name: str | None = None
    institution: str | None = None
    kind: str | None = None                # cash | credit | investment | liability ("loan" is read as liability)
    liability_type: str | None = None      # a liability: loan, debt or mortgage, as Firefly III names them (default loan)
    balance: float | None = None
    min_balance: float | None = None
    savings_mode: str | None = None        # auto | yes | no: does this account count as savings?
    savings_kind: str | None = None        # what it is as savings: savings, cd, money_market, bond, hsa, 529, cash, other ("" clears); setting it counts the account as savings
    apy: float | None = None               # Coinpile-only details Firefly III has no place for (-1 / "" clear them)
    opened: str | None = None
    maturity: str | None = None
    term_months: int | None = None
    nickname: str | None = None            # your own label for any account ("" clears it)
    category: str | None = None            # what the account is for ("" clears it): Checking, Bills, Savings, Emergency fund...
    pinned: bool | None = None             # show its balance on the Overview
    in_totals: bool | None = None          # false: keep showing it, but leave it out of net worth and the totals (e.g. an account that is the sum of others)
    apr: float | None = None              # a liability's yearly interest rate (-1 clears); Firefly III's own when it has one
    due_day: int | None = None             # a card's payment day of the month, 1-31 (0 clears)
    joint_with: str | None = None          # "" clears; the other person who also links this account
    my_share: float | None = None          # percent of its balance that is mine (joint accounts); -1 clears
    coinpile_only: bool = False            # with "send accounts to Firefly III" on: keep this new one in Coinpile anyway


class TxIn(BaseModel):
    account_id: str
    date: str
    name: str
    amount: float
    category: str | None = None


class SavingsIn(BaseModel):
    name: str
    kind: str = "savings"
    institution: str = ""
    balance: float = 0
    apy: float = 0
    opened: str | None = None
    maturity: str | None = None
    term_months: int | None = None
    account_id: str | None = None
    goal: float | None = None
    notes: str = ""
    active: bool = True


class NoteIn(BaseModel):
    title: str
    body: str = ""
    pinned: bool = False
    tags: str = ""                      # comma separated, e.g. "taxes, house"
    piggy_id: str | None = None         # the Firefly III piggy bank (goal) this note is about


KINDS = {"cash", "credit", "investment", "liability"}
LIABILITY_TYPES = {"loan", "debt", "mortgage"}           # Firefly III's liability types


def kind_of(a) -> str:
    """The account kind asked for. "loan" was Coinpile's old name for a liability, so an older client or a model saying it still works."""
    k = (a.kind or "cash").strip().lower()
    return "liability" if k in ("loan", "liabilities", "debt", "mortgage") else k


def liability_type_of(a) -> str:
    t = (a.liability_type or (a.kind if (a.kind or "").lower() in LIABILITY_TYPES else "") or "loan").strip().lower()
    if t not in LIABILITY_TYPES:
        raise HTTPException(422, f"liability_type must be one of {sorted(LIABILITY_TYPES)}")
    return t
SAVINGS_KINDS = {"savings", "cd", "money_market", "bond", "hsa", "529", "cash", "other"}


def make_ctx(store, auth, today, **kw):
    return SimpleNamespace(store=store, auth=auth, today=today, **kw)


def register(app, ctx):
    store, auth = ctx.store, ctx.auth

    def bad(msg, code=422):
        raise HTTPException(code, msg)

    W = getattr(ctx, "writer", None)             # Coinpile: the parts the person chose to send into Firefly III (ffwrite.py); None or switched off = Firefly III is only read

    def sends(part: str) -> bool:
        return bool(W) and W.on(part)

    def in_firefly(fn, *a):
        from coinpile import firefly
        try:
            return fn(*a)
        except firefly.FireflyError as e:
            bad(str(e), 502)

    def date_ok(v, field):
        try:
            ok = isinstance(v, str) and len(v) == 10 and date.fromisoformat(v).isoformat() == v and 1900 <= int(v[:4]) <= 2200
        except (TypeError, ValueError):
            ok = False
        if not ok:
            bad(f"{field} must be a date written YYYY-MM-DD")

    # ------------------------------------------------------------ overview
    @app.get("/api/overview")
    def overview(request: Request, days: int = 30):
        auth(request)
        return ledger.overview(store, days, ctx.today())

    @app.get("/api/forecast")
    def forecast(request: Request, months: int = 6):
        auth(request)
        return ledger.spending_forecast(store, ctx.today(), months)

    @app.get("/api/upcoming")
    def upcoming(request: Request, days: int = 30):
        auth(request)
        return ledger.upcoming(store, days, ctx.today())

    @app.get("/api/alerts")
    def alerts(request: Request):
        auth(request)
        return ledger.alerts(store, ctx.today())

    class AlertKey(BaseModel):
        key: str

    @app.post("/api/alerts/dismiss")
    def alert_dismiss(request: Request, b: AlertKey):
        """Mark an alert handled (for example a matured CD you have rolled over). It stays quiet; a new situation gets a new key."""
        auth(request)
        if not any(a["key"] == b.key for a in ledger.alerts(store, ctx.today())):
            bad("that alert is not active", 404)
        with store.tx() as c:
            c.execute("INSERT OR IGNORE INTO dismissed VALUES(?)", (f"alert:{b.key}",))
        return {"dismissed": b.key}

    @app.get("/api/projection")
    def projection(request: Request, days: int = 30, account_id: str | None = None, income: bool = True):
        auth(request)
        return ledger.project_balance(store, days, ctx.today(), [account_id] if account_id else None, income)

    @app.get("/api/history")
    def history(request: Request):
        """Daily net worth built from balance snapshots (last known balance carried forward)."""
        auth(request)
        return ledger.net_worth_history(store)

    @app.get("/api/events")
    def events(request: Request, limit: int = 50):
        auth(request)
        return store.all("SELECT * FROM events ORDER BY ts DESC LIMIT ?", (max(1, min(limit, 500)),))

    # ------------------------------------------------------------ accounts
    @app.get("/api/accounts")
    def accounts(request: Request):
        auth(request)
        return store.all("SELECT a.*, COALESCE(a.category, i.category) AS category_effective FROM accounts a LEFT JOIN plaid_items i ON i.item_id=a.item_id ORDER BY a.kind, a.institution, a.name")

    @app.get("/api/account-categories")
    def account_categories(request: Request):
        """The suggested categories plus any of your own already in use."""
        auth(request)
        used = [r["c"] for r in store.all("SELECT category c FROM accounts WHERE category IS NOT NULL UNION SELECT category FROM plaid_items WHERE category IS NOT NULL")]
        return plaidplan.CATEGORIES + sorted(c for c in used if c not in plaidplan.CATEGORIES)

    @app.post("/api/accounts")
    def account_add(request: Request, a: AccountIn):
        """An account you track by hand (cash, a friend's card, anything Plaid cannot reach)."""
        auth(request)
        if not a.name:
            bad("name required")
        kind = kind_of(a)
        if kind not in KINDS:
            bad(f"kind must be one of {sorted(KINDS)}")
        sub = liability_type_of(a) if kind == "liability" else None
        if sends("accounts") and not a.coinpile_only:
            aid = in_firefly(W.add_account, a.name, a.institution, kind, a.balance, sub)
            if a.min_balance is not None:
                with store.tx() as c:
                    c.execute("UPDATE accounts SET min_balance=? WHERE id=?", (a.min_balance, aid))
            return store.one("SELECT * FROM accounts WHERE id=?", (aid,))
        aid = f"own-{uuid.uuid4().hex[:8]}"
        with store.tx() as c:
            c.execute("INSERT INTO accounts(id,source,institution,name,kind,subtype,balance,min_balance,updated) VALUES(?,?,?,?,?,?,?,?,?)",
                      (aid, "manual", a.institution or "Manual", a.name, kind, sub, a.balance, a.min_balance, sync.now()))
        sync.record_balance(store, aid, a.name, a.balance, kind)
        return store.one("SELECT * FROM accounts WHERE id=?", (aid,))

    @app.get("/api/accounts/{aid}")
    def account_detail(request: Request, aid: str):
        auth(request)
        a = store.one("SELECT * FROM accounts WHERE id=?", (aid,))
        if not a:
            bad("account not found", 404)
        today = ctx.today()
        recent = ledger.query_transactions(store, account_id=aid, start=(today - timedelta(days=30)).isoformat())
        return {"account": a, "last_30_days": {"in": recent["sum_in"], "out": recent["sum_out"], "count": recent["total"]},
                "subscriptions": [s for s in ledger.subscriptions(store, today) if s["account_id"] == aid],
                "savings": [ledger.savings_view(store, s, today) for s in store.all("SELECT * FROM savings WHERE account_id=?", (aid,))],
                "history": [{"ts": r["ts"], "balance": r["balance"]} for r in store.all("SELECT ts,balance FROM snapshots WHERE account_id=? ORDER BY ts", (aid,))],
                "alerts": [x for x in ledger.alerts(store, today) if x.get("account_id") == aid]}

    @app.put("/api/accounts/{aid}")
    def account_update(request: Request, aid: str, a: AccountIn):
        auth(request)
        row = store.one("SELECT * FROM accounts WHERE id=?", (aid,))
        if not row:
            bad("account not found", 404)
        manual = row["source"] == "manual"
        if not manual and (a.balance is not None or a.kind):
            bad("the balance and type of an account from Firefly III are changed in Firefly III; only accounts you added here can be edited", 409)
        if a.savings_mode not in (None, "auto", "yes", "no"):
            bad("savings_mode must be auto, yes or no")
        if a.savings_kind not in (None, "", *SAVINGS_KINDS):
            bad(f"savings_kind must be one of {', '.join(SAVINGS_KINDS)}")
        for f in ("opened", "maturity"):
            if getattr(a, f):
                date_ok(getattr(a, f), f)
        if a.apy is not None and a.apy > 100:
            bad("apy is a yearly percentage, 0-100")
        if a.apr is not None and (row["kind"] != "liability" or a.apr > 100):
            bad("apr is a liability's yearly percentage, 0-100")
        if a.due_day is not None and (row["kind"] != "credit" or not 0 <= a.due_day <= 31):
            bad("due_day is a card's payment day, 1-31 (0 clears)")
        due = None
        if a.due_day:
            t = ctx.today()
            due = ledger.on_day(t.year, t.month, a.due_day).isoformat()        # this month's payment day (Firefly III keeps a date and uses its day)
        if (a.apr is not None or a.due_day is not None) and row["source"] == "firefly":
            if not sends("accounts"):
                bad("this account's interest rate and payment day come from Firefly III: change them there, or switch on Settings, Send to Firefly III, Accounts", 409)
            in_firefly(W.set_account_terms, aid, row, a.apr if a.apr is not None and a.apr >= 0 else None, due)
        elif a.apr is not None or a.due_day is not None:
            with store.tx() as c:
                if a.apr is not None:
                    c.execute("UPDATE accounts SET ff_apr=? WHERE id=?", (a.apr if a.apr >= 0 else None, aid))
                if a.due_day is not None:
                    c.execute("UPDATE accounts SET ff_due_date=? WHERE id=?", (due, aid))
        with store.tx() as c:
            if a.savings_mode:
                c.execute("UPDATE accounts SET savings_pool=? WHERE id=?", ({"auto": None, "yes": 1, "no": 0}[a.savings_mode], aid))
            if a.savings_kind is not None:
                c.execute("UPDATE accounts SET sv_kind=? WHERE id=?", (a.savings_kind or None, aid))
                if a.savings_kind and a.savings_mode is None:
                    c.execute("UPDATE accounts SET savings_pool=1 WHERE id=?", (aid,))         # naming what it is counts it as savings
            if a.apy is not None:
                c.execute("UPDATE accounts SET apy=? WHERE id=?", (a.apy if a.apy >= 0 else None, aid))
            for f in ("opened", "maturity"):
                if getattr(a, f) is not None:
                    c.execute(f"UPDATE accounts SET {f}=? WHERE id=?", (getattr(a, f) or None, aid))
            if a.term_months is not None:
                c.execute("UPDATE accounts SET term_months=? WHERE id=?", (a.term_months if a.term_months > 0 else None, aid))
            if a.min_balance is not None:
                c.execute("UPDATE accounts SET min_balance=? WHERE id=?", (a.min_balance if a.min_balance >= 0 else None, aid))
            if a.in_totals is not None:
                c.execute("UPDATE accounts SET in_totals=? WHERE id=?", (int(a.in_totals), aid))
            if a.nickname is not None:
                c.execute("UPDATE accounts SET nickname=? WHERE id=?", (a.nickname.strip()[:60] or None, aid))
            if a.joint_with is not None or a.my_share is not None:
                tied = store.one("SELECT peer FROM joint_accounts WHERE account_id=? AND state='active'", (aid,))
                if tied:                                     # the split was agreed with them: one side cannot change it alone
                    bad(f"this account is tied as joint with {tied['peer']}: end that under Settings, Sharing to change the split", 409)
                if row["kind"] not in ("cash", "credit", "liability"):
                    bad("only a bank account, card or liability can be joint")
            if a.joint_with is not None:
                c.execute("UPDATE accounts SET joint_with=? WHERE id=?", (a.joint_with.strip().lower()[:32] or None, aid))
            if a.my_share is not None:
                if a.my_share > 100:
                    bad("my_share is a percentage from 0 to 100")
                c.execute("UPDATE accounts SET my_share=? WHERE id=?", (a.my_share if a.my_share >= 0 else None, aid))
            if a.category is not None:
                cat = a.category.strip()
                if len(cat) > 40 or any(ord(ch) < 32 for ch in cat):
                    bad("a category is up to 40 characters")
                c.execute("UPDATE accounts SET category=? WHERE id=?", (cat or None, aid))
            if a.pinned is not None:
                c.execute("UPDATE accounts SET pinned=? WHERE id=?", (1 if a.pinned else 0, aid))
            if manual:
                if a.name:
                    c.execute("UPDATE accounts SET name=? WHERE id=?", (a.name, aid))
                if a.institution:
                    c.execute("UPDATE accounts SET institution=? WHERE id=?", (a.institution, aid))
                if a.kind:
                    kind = kind_of(a)
                    if kind not in KINDS:
                        bad(f"kind must be one of {sorted(KINDS)}")
                    c.execute("UPDATE accounts SET kind=?, subtype=? WHERE id=?", (kind, liability_type_of(a) if kind == "liability" else None, aid))
                if a.balance is not None:
                    c.execute("UPDATE accounts SET balance=?, updated=? WHERE id=?", (a.balance, sync.now(), aid))
        if manual and a.balance is not None:
            sync.record_balance(store, aid, row["name"], a.balance, row["kind"])
        return store.one("SELECT * FROM accounts WHERE id=?", (aid,))

    @app.delete("/api/accounts/{aid}")
    def account_delete(request: Request, aid: str):
        auth(request)
        row = store.one("SELECT source FROM accounts WHERE id=?", (aid,))
        if not row:
            bad("account not found", 404)
        if row["source"] != "manual":
            bad("an account from Firefly III is removed in Firefly III", 409)
        with store.tx() as c:
            c.execute("UPDATE subscriptions SET account_id=NULL WHERE account_id=?", (aid,))
            c.execute("UPDATE savings SET account_id=NULL WHERE account_id=?", (aid,))
            for t in ("transactions", "snapshots", "holdings"):
                c.execute(f"DELETE FROM {t} WHERE account_id=?", (aid,))
            c.execute("DELETE FROM accounts WHERE id=?", (aid,))
        changed = getattr(ctx, "shared_changed", None)
        if changed:
            changed()                                       # anyone it was shared or joint with is told it is gone
        return {"deleted": aid}

    # ------------------------------------------------------------ transactions + categories
    @app.get("/api/transactions")
    def transactions(request: Request, q: str | None = None, account_id: str | None = None, category: str | None = None,
                     min_amount: float | None = None, max_amount: float | None = None, start: str | None = None, end: str | None = None,
                     direction: str | None = None, limit: int = 100, offset: int = 0, sort: str = "date_desc"):
        auth(request)
        for v, f in ((start, "start"), (end, "end")):
            if v:
                date_ok(v, f)
        if direction not in (None, "in", "out"):
            bad("direction must be in or out")
        return ledger.query_transactions(store, q, account_id, category, min_amount, max_amount, start, end, direction, limit, offset, sort)

    @app.post("/api/transactions")
    def tx_add(request: Request, t: TxIn):
        auth(request)
        date_ok(t.date, "date")
        if not store.one("SELECT 1 FROM accounts WHERE id=?", (t.account_id,)):
            bad("account not found", 404)
        if t.account_id.startswith("ff:"):
            if not sends("accounts"):
                bad("this account comes from Firefly III: add the transaction there, or switch on sending to Firefly III in Settings, Firefly III", 409)
            d = in_firefly(W.add_transaction, t.account_id, t.date, t.name, t.amount, t.category)
            W.after()
            jid = d["data"]["attributes"]["transactions"][0]["transaction_journal_id"]
            return store.one("SELECT * FROM transactions WHERE id=?", (f"ff:{jid}",)) or {"id": f"ff:{jid}", "in_firefly": True}
        cat = t.category or ledger.categorize(store, t.name, t.amount)
        if not store.one("SELECT 1 FROM categories WHERE name=?", (cat,)):
            bad(f"unknown category {cat!r}")
        tid = f"manual:{uuid.uuid4().hex[:12]}"
        with store.tx() as c:
            c.execute("INSERT INTO transactions(id,account_id,date,name,amount,source,category,category_locked) VALUES(?,?,?,?,?,?,?,?)",
                      (tid, t.account_id, t.date, t.name, t.amount, "manual", cat, int(bool(t.category))))
            c.execute("INSERT OR IGNORE INTO events VALUES(?,?,?,?,?,?,?)", (f"tx:{tid}", f"{t.date}T00:00:00+00:00", "transaction",
                      f"{t.name} {sync.money(t.amount)}", t.amount, t.account_id, "manual entry"))
        return store.one("SELECT * FROM transactions WHERE id=?", (tid,))

    class CatSet(BaseModel):
        category: str
        make_rule: bool = False

    @app.put("/api/transactions/{tid}/category")
    def tx_category(request: Request, tid: str, body: CatSet):
        auth(request)
        if tid.startswith("ff:"):
            if not sends("categories"):
                bad("this transaction comes from Firefly III: change its category there, or switch on sending categories in Settings, Firefly III", 409)
            try:
                return in_firefly(W.set_category, tid, body.category.strip()[:60], body.make_rule)
            except KeyError:
                bad("transaction not found", 404)
        try:
            return ledger.set_category(store, tid, body.category, body.make_rule)
        except KeyError:
            bad("transaction not found", 404)
        except ValueError as e:
            bad(str(e))

    # ------------------------------------------------------------ categorize: what is still uncategorized, by merchant
    class CatApply(BaseModel):
        key: str
        category: str
        always: bool = False

    @app.get("/api/categorize")
    def categorize_list(request: Request, limit: int = 200):
        auth(request)
        from coinpile import categorize
        out = categorize.queue(store, max(1, min(int(limit), 1000)))
        out["sends_to_firefly"] = sends("categories")
        out["ai"] = {"on": cfg.get(store, "ai_categorize") == "on", "model": bool(aicat.provider(store))}
        return out

    @app.post("/api/categorize/apply")
    def categorize_apply(request: Request, body: CatApply):
        """One merchant: every payment of it still uncategorized gets this category, in Firefly III when sending categories is on."""
        auth(request)
        from coinpile import categorize
        try:
            out = in_firefly(categorize.apply, store, W if sends("categories") else None, body.key, body.category, body.always)
        except KeyError:
            bad("nothing left to categorize for that merchant (already done?)", 404)
        except ValueError as e:
            bad(str(e))
        return out

    @app.post("/api/categorize/ai")
    def categorize_ai(request: Request):
        """Ask the AI for suggestions on everything uncategorized. They show in the list for you to confirm; nothing goes to Firefly III."""
        auth(request)
        if cfg.get(store, "ai_categorize") != "on":
            bad("switch on AI categories first (Settings, Categories)", 409)
        from coinpile import categorize
        from coinpile.agent import ModelError
        categorize.auto(store)                          # rules and keywords first, so the model is only asked about the rest
        try:
            return aicat.run(store, getattr(ctx, "llm_transport", None))
        except (httpx.HTTPError, httpx.InvalidURL, ModelError) as e:
            bad(f"the model could not be asked ({type(e).__name__})", 502)

    @app.get("/api/spending")
    def spending(request: Request, start: str | None = None, end: str | None = None):
        auth(request)
        return ledger.spending_by_category(store, start, end)

    @app.get("/api/categories")
    def categories(request: Request):
        auth(request)
        return store.all("SELECT * FROM categories ORDER BY kind, name")

    class CatIn(BaseModel):
        name: str
        kind: str = "expense"

    @app.post("/api/categories")
    def category_add(request: Request, c: CatIn):
        auth(request)
        name = c.name.strip()
        if not name or len(name) > 30:
            bad("name must be 1-30 characters")
        if c.kind not in ("expense", "income", "transfer"):
            bad("kind must be expense, income or transfer")
        with store.tx() as cn:
            cn.execute("INSERT OR IGNORE INTO categories(name,kind,builtin) VALUES(?,?,0)", (name, c.kind))
        return store.all("SELECT * FROM categories ORDER BY kind, name")

    class CatKind(BaseModel):
        kind: str

    @app.put("/api/categories/{name}")
    def category_kind(request: Request, name: str, b: CatKind):
        """Tag a category as spending, income, or 'not counted' (transfer). Works on built-in ones too."""
        auth(request)
        if b.kind not in ("expense", "income", "transfer"):
            bad("kind must be expense, income or transfer")
        with store.tx() as c:
            cur = c.execute("UPDATE categories SET kind=? WHERE name=?", (b.kind, name))
        if not cur.rowcount:
            bad("not found", 404)
        return store.all("SELECT * FROM categories ORDER BY kind, name")

    @app.delete("/api/categories/{name}")
    def category_delete(request: Request, name: str):
        auth(request)
        row = store.one("SELECT builtin FROM categories WHERE name=?", (name,))
        if not row:
            bad("not found", 404)
        if row["builtin"]:
            bad("built-in categories cannot be deleted", 409)
        with store.tx() as c:
            c.execute("UPDATE transactions SET category='Misc' WHERE category=?", (name,))
            c.execute("UPDATE subscriptions SET category='Subscriptions' WHERE category=?", (name,))
            c.execute("DELETE FROM category_rules WHERE category=?", (name,))
            c.execute("DELETE FROM budgets WHERE category=?", (name,))
            c.execute("DELETE FROM categories WHERE name=?", (name,))
        return {"deleted": name}

    @app.get("/api/category-rules")
    def rules(request: Request):
        auth(request)
        return store.all("SELECT * FROM category_rules ORDER BY category, pattern")

    @app.delete("/api/category-rules/{rid}")
    def rule_delete(request: Request, rid: int):
        auth(request)
        with store.tx() as c:
            c.execute("DELETE FROM category_rules WHERE id=?", (rid,))
        return {"deleted": rid}

    @app.post("/api/categories/recategorize")
    def recategorize(request: Request):
        """Rules again over everything not set by hand; then, when AI categories are switched on, one AI pass over what is still on Income/Misc."""
        auth(request)
        out = {"changed": ledger.recategorize(store)}
        if cfg.get(store, "ai_categorize") == "on":
            from coinpile.agent import ModelError
            try:
                out["ai"] = aicat.run(store, getattr(ctx, "llm_transport", None))
            except (httpx.HTTPError, httpx.InvalidURL, ModelError) as e:
                out["ai"] = {"error": f"the model could not be asked ({type(e).__name__}); the rules still ran"}
        return out

    # ------------------------------------------------------------ subscriptions
    def check_sub(s: Sub, before_currency: str | None = None) -> tuple[int, str]:
        try:
            every, unit = recur.resolve(s.every, s.unit, s.cycle)
        except ValueError as e:
            bad(str(e))
        date_ok(s.next_date, "next_date")
        from coinpile import settings as cfg
        main = cfg.get(store, "currency") or "USD"             # everything is added up in one currency
        s.currency = (s.currency or main).upper()
        if s.currency == "USD" and main != "USD":
            s.currency = main                                # the form's default, not a choice
        if s.currency != main and not (before_currency and s.currency == before_currency):
            bad(f"amounts are added up in {main}: enter this one in {main}")
        if s.times_left is not None:
            if not 1 <= s.times_left <= 1000:
                bad("times_left must be 1-1000")
            s.end_date = recur.shift(date.fromisoformat(s.next_date), every, unit, s.times_left - 1).isoformat()     # the last of them
        if s.plan_total is not None and not 1 <= s.plan_total <= 1000:
            bad("plan_total must be 1-1000")
        if s.end_date:
            date_ok(s.end_date, "end_date")
            if s.end_date < s.next_date:
                bad("the end date is before the next payment")
        if s.amount < 0:
            bad("amount must be >= 0")
        if not s.name.strip():
            bad("name required")
        if s.payer not in ("me", "other"):
            bad("payer must be me or other")
        if s.payer == "other" and not s.payer_name.strip():
            bad("payer_name is required when someone else pays")
        if s.account_id and not store.one("SELECT 1 FROM accounts WHERE id=?", (s.account_id,)):
            bad("account_id does not exist", 404)
        if not store.one("SELECT 1 FROM categories WHERE name=?", (s.category,)):
            bad(f"unknown category {s.category!r}")
        if not 0 <= s.notify_days <= 60:
            bad("notify_days must be 0-60")
        return every, unit

    def sub_row(s: Sub, every, unit):
        return (s.name.strip(), s.amount, s.currency, recur.label(every, unit), every, unit, s.next_date, s.category, s.url, s.notes, int(s.active),
                s.account_id or None, s.payment_method, s.payer, s.payer_name.strip() if s.payer == "other" else "", s.notify_days, s.end_date or None, s.plan_total)

    COLS = "name,amount,currency,cycle,every,unit,next_date,category,url,notes,active,account_id,payment_method,payer,payer_name,notify_days,end_date,plan_total"
    PH = ",".join("?" * len(COLS.split(",")))

    @app.get("/api/subscriptions")
    def subs_list(request: Request):
        auth(request)
        rows = ledger.subscriptions(store, ctx.today())
        mo = round(sum(r["monthly"] for r in rows), 2)
        return {"items": rows, "monthly_total": mo, "yearly_total": round(12 * mo, 2),
                "by_category": {c: round(sum(r["monthly"] for r in rows if r["category"] == c), 2) for c in sorted({r["category"] for r in rows if r["monthly"]})}}

    def create_sub(d: dict) -> dict:
        """One code path for the form and for the agent: same validation, same insert."""
        try:
            s = Sub(**d)
        except Exception as e:
            raise HTTPException(422, str(e)[:200])
        every, unit = check_sub(s)
        with store.tx() as c:
            cur = c.execute(f"INSERT INTO subscriptions({COLS},created) VALUES({PH},?)", sub_row(s, every, unit) + (sync.now(),))
        to_bill(cur.lastrowid)
        return ledger.subscription(store, cur.lastrowid, ctx.today())

    def to_bill(sid: int) -> None:
        """With "send subscriptions" on, the new subscription becomes a Firefly III bill. If Firefly III cannot take it, it stays a Coinpile subscription and says why."""
        if not sends("bills"):
            return
        from coinpile import firefly
        try:
            W.sub_created(sid)
        except firefly.FireflyError as e:
            with store.tx() as c:
                c.execute("UPDATE subscriptions SET notes=trim(coalesce(notes,'') || ' ' || ?) WHERE id=?", (f"(not in Firefly III: {e})", sid))

    def create_sub_from_agent(d: dict) -> dict:
        """The agent's add_subscription: a Coinpile subscription only. Sending it to Firefly III stays a person's click (edit it once, or add it yourself)."""
        try:
            s = Sub(**d)
        except Exception as e:
            raise HTTPException(422, str(e)[:200])
        every, unit = check_sub(s)
        with store.tx() as c:
            cur = c.execute(f"INSERT INTO subscriptions({COLS},created) VALUES({PH},?)", sub_row(s, every, unit) + (sync.now(),))
        return ledger.subscription(store, cur.lastrowid, ctx.today())

    ctx.create_sub = create_sub_from_agent

    @app.post("/api/subscriptions")
    def subs_add(request: Request, s: Sub):
        auth(request)
        return create_sub(s.model_dump())

    def firefly_owned(sid: int) -> str | None:
        """Why Coinpile may not change this subscription's Firefly III side: a bill while sending bills is off, or a recurring transaction (never written)."""
        src = (store.one("SELECT source FROM subscriptions WHERE id=?", (sid,)) or {}).get("source")
        if src == "firefly" and not sends("bills"):
            return "this is a bill in Firefly III: change it there (or switch on sending subscriptions in Settings, Firefly III)"
        if src == "ff-recurring":
            return "this is a recurring transaction in Firefly III: change it there"
        return None

    def from_firefly(sid: int) -> None:
        why = firefly_owned(sid)
        if why:
            bad(why, 409)

    # What Firefly III has no place for: kept in Coinpile on any subscription, Firefly III's included, and never sent anywhere.
    LOCAL = ("account_id", "payment_method", "payer", "payer_name", "notify_days", "plan_total", "category")
    FROM_FF = ("name", "amount", "every", "unit", "end_date", "active", "notes")

    @app.put("/api/subscriptions/{sid}")
    def subs_update(request: Request, sid: int, s: Sub):
        auth(request)
        before = store.one("SELECT * FROM subscriptions WHERE id=?", (sid,))
        why = firefly_owned(sid) if before else None
        if why:
            every, unit = check_sub(s, before["currency"])
            new = dict(zip(COLS.split(","), sub_row(s, every, unit)))
            changed = [k for k in FROM_FF if (new[k] or None) != (before[k] or None) and not (k == "amount" and abs((new[k] or 0) - (before[k] or 0)) < 0.005)]
            if changed:
                bad(f"{why} ({', '.join(changed)}). Your own details (paid from, who pays, reminder, category, plan size) are saved here", 409)
            with store.tx() as c:
                c.execute(f"UPDATE subscriptions SET {','.join(k + '=?' for k in LOCAL)} WHERE id=?", tuple(new[k] for k in LOCAL) + (sid,))
            return ledger.subscription(store, sid, ctx.today())
        every, unit = check_sub(s, (before or {}).get("currency"))
        sets = ",".join(f"{c}=?" for c in COLS.split(","))
        with store.tx() as c:
            cur = c.execute(f"UPDATE subscriptions SET {sets} WHERE id=?", sub_row(s, every, unit) + (sid,))
        if not cur.rowcount:
            bad("not found", 404)
        if sends("bills"):
            from coinpile import firefly
            try:
                W.sub_updated(sid, before)
            except firefly.FireflyError as e:
                with store.tx() as c:                       # Firefly III refused: put Coinpile back the way it was, so the two never disagree
                    c.execute(f"UPDATE subscriptions SET {sets} WHERE id=?", tuple(before[k] for k in COLS.split(",")) + (sid,))
                bad(str(e), 502)
        return ledger.subscription(store, sid, ctx.today())

    @app.delete("/api/subscriptions/{sid}")
    def subs_delete(request: Request, sid: int):
        auth(request)
        from_firefly(sid)
        if sends("bills"):
            in_firefly(W.sub_deleted, store.one("SELECT * FROM subscriptions WHERE id=?", (sid,)))
        with store.tx() as c:
            c.execute("DELETE FROM subscriptions WHERE id=?", (sid,))
        return {"deleted": sid}

    @app.get("/api/suggestions")
    def suggestions(request: Request):
        auth(request)
        return ledger.suggestions(store, ctx.today())

    class Accept(BaseModel):
        key: str
        name: str
        amount: float | None = None
        every: int | None = None
        unit: str | None = None
        account_id: str | None = None
        payer: str = "me"
        payer_name: str = ""
        next_date: str | None = None
        category: str = "Subscriptions"

    class ScanIn(BaseModel):
        account_id: str | None = None
        thorough: bool = True
        include_dismissed: bool = False

    @app.post("/api/subscriptions/scan")
    def subscriptions_scan(request: Request, b: ScanIn):
        """Look through the transactions you have (bank feed and imported CSVs) for repeating payments that are not subscriptions yet."""
        auth(request)
        if b.account_id and not store.one("SELECT 1 FROM accounts WHERE id=?", (b.account_id,)):
            bad("account not found", 404)
        return ledger.scan_subscriptions(store, ctx.today(), b.account_id, b.thorough, b.include_dismissed)

    @app.post("/api/suggestions/accept")
    def suggestion_accept(request: Request, a: Accept):
        auth(request)
        sug = next((x for x in ledger.suggestions(store, ctx.today()) if x["key"] == a.key), None) or next((x for x in ledger.scan_subscriptions(store, ctx.today(), None, True, True)["found"] if x["key"] == a.key), None)
        if not sug:
            bad("suggestion not found (already added or dismissed?)", 404)
        s = Sub(name=a.name, amount=a.amount if a.amount is not None else sug["amount"], next_date=a.next_date or sug["next_date"], every=a.every or sug["every"],
                unit=a.unit or sug["unit"], account_id=a.account_id or sug.get("account_id"), payer=a.payer, payer_name=a.payer_name, category=a.category)
        every, unit = check_sub(s)
        with store.tx() as c:
            cur = c.execute(f"INSERT INTO subscriptions({COLS},created) VALUES({PH},?)", sub_row(s, every, unit) + (sync.now(),))
            if sug.get("proposal_id"):
                c.execute("UPDATE proposals SET status='accepted' WHERE id=?", (sug["proposal_id"],))
            else:
                c.execute("UPDATE subscriptions SET match_key=? WHERE id=?", (sug["key"], cur.lastrowid))
        to_bill(cur.lastrowid)
        return ledger.subscription(store, cur.lastrowid, ctx.today())

    class Dismiss(BaseModel):
        key: str

    @app.post("/api/suggestions/dismiss")
    def suggestion_dismiss(request: Request, b: Dismiss):
        auth(request)
        with store.tx() as c:
            if b.key.startswith("proposal:"):
                if not b.key.split(":", 1)[1].isdigit() or len(b.key) > 30:
                    bad("suggestion not found", 404)
                c.execute("UPDATE proposals SET status='dismissed' WHERE id=?", (int(b.key.split(":")[1]),))
            else:
                c.execute("INSERT OR IGNORE INTO dismissed VALUES(?)", (b.key,))
        return {"dismissed": b.key}

    # ------------------------------------------------------------ savings
    def check_savings(s: SavingsIn):
        if not s.name.strip():
            bad("name required")
        if s.kind not in SAVINGS_KINDS:
            bad(f"kind must be one of {sorted(SAVINGS_KINDS)}")
        if s.balance < 0 or s.apy < 0 or s.apy > 100:
            bad("balance must be >= 0 and apy between 0 and 100")
        for v, f in ((s.opened, "opened"), (s.maturity, "maturity")):
            if v:
                date_ok(v, f)
        if s.opened and s.maturity and s.maturity < s.opened:
            bad("maturity is before opened")
        if s.account_id and not store.one("SELECT 1 FROM accounts WHERE id=?", (s.account_id,)):
            bad("account_id does not exist", 404)

    SC = "name,kind,institution,balance,apy,opened,maturity,term_months,account_id,goal,notes,active"

    def sv(s: SavingsIn):
        return (s.name.strip(), s.kind, s.institution, s.balance, s.apy, s.opened, s.maturity, s.term_months, s.account_id or None, s.goal, s.notes, int(s.active))

    @app.get("/api/savings")
    def savings(request: Request):
        auth(request)
        return ledger.savings_summary(store, ctx.today())

    @app.post("/api/savings")
    def savings_add(request: Request, s: SavingsIn):
        auth(request)
        check_savings(s)
        with store.tx() as c:
            cur = c.execute(f"INSERT INTO savings({SC}) VALUES({','.join('?' * 12)})", sv(s))
        return ledger.savings_view(store, store.one("SELECT * FROM savings WHERE id=?", (cur.lastrowid,)), ctx.today())

    @app.put("/api/savings/{sid}")
    def savings_update(request: Request, sid: int, s: SavingsIn):
        auth(request)
        check_savings(s)
        with store.tx() as c:
            cur = c.execute(f"UPDATE savings SET {','.join(f'{k}=?' for k in SC.split(','))} WHERE id=?", sv(s) + (sid,))
        if not cur.rowcount:
            bad("not found", 404)
        return ledger.savings_view(store, store.one("SELECT * FROM savings WHERE id=?", (sid,)), ctx.today())

    @app.delete("/api/savings/{sid}")
    def savings_delete(request: Request, sid: int):
        auth(request)
        with store.tx() as c:
            c.execute("DELETE FROM savings WHERE id=?", (sid,))
        return {"deleted": sid}

    # ------------------------------------------------------------ planner: notes + budgets
    def piggy(pid: str | None) -> str | None:
        if not pid:
            return None
        if not store.one("SELECT 1 FROM ff_piggy WHERE id=?", (str(pid),)):
            bad("no such piggy bank", 404)
        return str(pid)

    def tags(s: str) -> str:
        """Tidy tags: lowercase, trimmed, no duplicates, at most 12 of 30 characters."""
        out = []
        for t in (s or "").split(","):
            t = t.strip().lower()[:30]
            if t and t not in out:
                out.append(t)
        return ",".join(out[:12])

    @app.get("/api/notes")
    def notes(request: Request):
        auth(request)
        return store.all("SELECT * FROM notes ORDER BY pinned DESC, updated DESC")

    @app.post("/api/notes")
    def note_add(request: Request, n: NoteIn):
        auth(request)
        if not n.title.strip():
            bad("title required")
        ts = sync.now()
        with store.tx() as c:
            cur = c.execute("INSERT INTO notes(title,body,author,pinned,tags,piggy_id,created,updated) VALUES(?,?,?,?,?,?,?,?)", (n.title.strip(), n.body, "me", int(n.pinned), tags(n.tags), piggy(n.piggy_id), ts, ts))
        return store.one("SELECT * FROM notes WHERE id=?", (cur.lastrowid,))

    @app.put("/api/notes/{nid}")
    def note_update(request: Request, nid: int, n: NoteIn):
        auth(request)
        if not n.title.strip():
            bad("title required")
        with store.tx() as c:
            cur = c.execute("UPDATE notes SET title=?, body=?, pinned=?, tags=?, piggy_id=?, updated=? WHERE id=?", (n.title.strip(), n.body, int(n.pinned), tags(n.tags), piggy(n.piggy_id), sync.now(), nid))
        if not cur.rowcount:
            bad("not found", 404)
        return store.one("SELECT * FROM notes WHERE id=?", (nid,))

    @app.delete("/api/notes/{nid}")
    def note_delete(request: Request, nid: int):
        auth(request)
        with store.tx() as c:
            c.execute("DELETE FROM notes WHERE id=?", (nid,))
        return {"deleted": nid}

    class BudgetIn(BaseModel):
        category: str
        monthly_amount: float

    @app.get("/api/budgets")
    def budgets(request: Request, month: str | None = None):
        auth(request)
        today = ctx.today()
        month = month or today.strftime("%Y-%m")
        try:
            assert len(month) == 7 and 1900 <= date.fromisoformat(month + "-01").year <= 2200
        except (ValueError, AssertionError):
            bad("month must be YYYY-MM")
        return {"month": month, "items": ledger.budget_status(store, month, today)}

    @app.get("/api/budgets/suggest")
    def budget_suggest(request: Request, months: int = 3):
        """Budgets suggested from your own spending (groceries, gas...). Nothing is set until you choose them."""
        auth(request)
        from coinpile import plan
        return plan.budget_suggestions(store, ctx.today(), months)

    @app.put("/api/budgets")
    def budget_set(request: Request, b: BudgetIn):
        auth(request)
        if not store.one("SELECT 1 FROM categories WHERE name=?", (b.category,)):
            bad("unknown category")
        if b.monthly_amount < 0:
            bad("monthly_amount must be >= 0")
        with store.tx() as c:
            c.execute("INSERT OR REPLACE INTO budgets VALUES(?,?)", (b.category, b.monthly_amount))
        return {"category": b.category, "monthly_amount": b.monthly_amount}

    @app.delete("/api/budgets/{category}")
    def budget_delete(request: Request, category: str):
        auth(request)
        with store.tx() as c:
            c.execute("DELETE FROM budgets WHERE category=?", (category,))
        return {"deleted": category}
