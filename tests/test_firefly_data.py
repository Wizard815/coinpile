"""Correctness on real-world Firefly III data: several currencies, splits, transfers to cards and loans, missing fields and the subscription catcher."""


from datetime import date, timedelta

from coinpile import firefly, ledger
from coinpile.db import DB
from tests.fake_firefly import FakeFirefly, add_history
from tests.test_coinpile import ALICE, TODAY, app, signed_in, world

URL = "https://firefly.example.com"


def alone():
    return FakeFirefly({ALICE: {"id": "1", "email": "alice@example.com"}})


def read(ff, db=None, full=True):
    db = db or DB(":memory:")
    firefly.refresh(db, firefly.Firefly(URL, ALICE, ff.transport()), TODAY, full=full)
    return db


def split(ff, gid, legs, date_="2026-10-12"):
    """One Firefly III group with several journals. legs: (journal id, type, amount, description, source, destination, category)."""
    ff.data["1"]["groups"].append({"type": "transactions", "id": str(gid), "attributes": {"group_title": "Split", "transactions": [
        {"transaction_journal_id": str(j), "type": t, "amount": f"{a:.12f}", "description": d, "date": date_ + "T00:00:00+00:00", "source_id": str(s), "destination_id": str(dst),
         "source_name": "S", "destination_name": "D", "category_name": c, "currency_code": "USD", "notes": None} for j, t, a, d, s, dst, c in legs]}})


# ---------------------------------------------------------------- several currencies
def eur_world():
    ff = alone()
    ff.acct("1", 1, "Checking", balance="1000", primary_currency_code="USD", pc_current_balance="1000")
    ff.acct("1", 2, "Sparkasse - Girokonto", balance="1000", currency_code="EUR", primary_currency_code="USD", pc_current_balance="1080")
    ff.acct("1", 3, "Euro loan", type="liabilities", role=None, balance="-500", debt_amount="500", pc_debt_amount="540", currency_code="EUR", primary_currency_code="USD",
            liability_type="loan")
    ff.tx("1", 1, "withdrawal", 50, "REWE", 2, 90, "2026-10-03", "Groceries")
    ff.data["1"]["groups"][-1]["attributes"]["transactions"][0].update(currency_code="EUR", pc_amount="54.000000000000", primary_currency_code="USD")
    ff.tx("1", 2, "withdrawal", 20, "KROGER", 1, 91, "2026-10-04", "Groceries")
    ff.tx("1", 3, "transfer", 108, "To Germany", 1, 2, "2026-10-05")           # USD out, EUR in: Firefly III keeps the EUR side as the foreign amount
    ff.data["1"]["groups"][-1]["attributes"]["transactions"][0].update(foreign_currency_code="EUR", foreign_amount="100.000000000000", pc_amount="108.000000000000")
    ff.data["1"]["bills"].append({"type": "bills", "id": "1", "attributes": {"name": "Gym (Berlin)", "amount_avg": "30", "pc_amount_avg": "32.40", "repeat_freq": "monthly", "skip": 0,
                                                                             "date": "2026-01-15T00:00:00+00:00", "pay_dates": [], "active": True, "currency_code": "EUR", "primary_currency_code": "USD"}})
    add_history(ff, "1", 2, {"2026-10-01": "900", "2026-10-05": "1000"})
    ff.history_pc = {"2": {"2026-10-01": "972", "2026-10-05": "1080"}}
    return ff


def test_a_eur_account_and_a_usd_account_add_up_in_the_primary_currency():
    db = read(eur_world())
    a = {r["id"]: r for r in db.all("SELECT * FROM accounts")}
    assert (a["ff:2"]["balance"], a["ff:2"]["currency"], a["ff:2"]["native_balance"], a["ff:2"]["native_currency"]) == (1080, "USD", 1000, "EUR")
    assert (a["ff:1"]["balance"], a["ff:1"]["native_currency"]) == (1000, None)
    assert (a["ff:3"]["balance"], a["ff:3"]["native_balance"]) == (540, 500)
    assert ledger.net_worth(db) == 1000 + 1080 - 540
    t = {r["id"]: r for r in db.all("SELECT * FROM transactions")}
    assert (t["ff:1"]["amount"], t["ff:1"]["native_amount"], t["ff:1"]["native_currency"]) == (-54, -50, "EUR")
    assert (t["ff:3:out"]["amount"], t["ff:3:out"]["native_currency"]) == (-108, None)
    assert (t["ff:3:in"]["amount"], t["ff:3:in"]["native_amount"], t["ff:3:in"]["native_currency"]) == (108, 100, "EUR")   # the EUR side gets its EUR amount
    assert {r["category"]: r["spent"] for r in ledger.spending_by_category(db)} == {"Groceries": 74}
    s = db.one("SELECT * FROM subscriptions")
    assert (s["amount"], s["currency"], s["native_amount"], s["native_currency"]) == (32.4, "USD", 30, "EUR")


def test_a_eur_accounts_history_is_in_the_primary_currency():
    ff = eur_world()
    orig = ff.transport()

    import httpx

    def h(req):
        r = orig.handle_request(req)
        if req.url.path.endswith("/chart/account/overview") and req.url.params.get("accounts[]") == "2":
            body = r.read()
            import json
            sets = json.loads(body)
            sets[0]["currency_code"], sets[0]["pc_entries"] = "EUR", {k + "T00:00:00+00:00": v for k, v in ff.history_pc["2"].items()}
            return httpx.Response(200, json=sets)
        return r
    db = DB(":memory:")
    firefly.refresh(db, firefly.Firefly(URL, ALICE, httpx.MockTransport(h)), TODAY, full=True)
    pts = [r["balance"] for r in db.all("SELECT balance FROM snapshots WHERE account_id='ff:2' AND ts LIKE '%T23:59:59Z' ORDER BY ts")]
    assert pts == [972, 1080]


def test_the_primary_currency_is_shown(tmp_path):
    ff = eur_world()
    for a in ff.data["1"]["accounts"]:
        a["attributes"]["primary_currency_code"] = "EUR"
    ff.data["1"]["accounts"][0]["attributes"].update(currency_code="USD", pc_current_balance="925.93")
    c = signed_in(app(tmp_path, ff))
    assert c.get("/api/status").json()["currency"] == "EUR" and c.get("/api/overview").json()["currency"] == "EUR"
    acc = {a["id"]: a for a in c.get("/api/accounts").json()}
    assert (acc["ff:1"]["balance"], acc["ff:1"]["native_currency"], acc["ff:2"]["balance"], acc["ff:2"]["native_currency"]) == (925.93, "USD", 1000, None)


def test_an_account_left_out_of_net_worth_in_firefly_is_left_out_here():
    ff = alone()
    ff.acct("1", 1, "Checking", balance="1000")
    ff.acct("1", 2, "Kids' account", balance="400", include_net_worth=False)
    assert ledger.net_worth(read(ff)) == 1000


def test_an_account_not_counted_stays_listed_but_adds_nothing_to_net_worth_or_the_totals(tmp_path):
    ff = alone()
    ff.acct("1", 1, "Robinhood individual", balance="306.07")
    ff.acct("1", 2, "Robinhood IRA", balance="71.05")
    ff.acct("1", 3, "Robinhood (main)", balance="377.12", include_net_worth=False)          # the sum of the others, left out in Firefly III
    ff.acct("1", 4, "Robinhood sum, kept here", balance="377.12")                              # the same, left out in Coinpile instead
    c = signed_in(app(tmp_path, ff))
    assert c.put("/api/accounts/ff:4", json={"in_totals": False}).status_code == 200
    ov = c.get("/api/overview").json()
    assert ov["net_worth"] == 377.12 and ov["by_kind"]["cash"] == 377.12
    acc = {a["id"]: a for a in c.get("/api/accounts").json()}
    assert len(acc) == 4 and acc["ff:3"]["in_net_worth"] == 0 and acc["ff:4"]["in_totals"] == 0
    c.post("/api/refresh")                                                                     # reading Firefly III again keeps Coinpile's own choice
    assert {a["id"]: a for a in c.get("/api/accounts").json()}["ff:4"]["in_totals"] == 0
    assert c.put("/api/accounts/ff:4", json={"in_totals": True}).status_code == 200
    assert c.get("/api/overview").json()["net_worth"] == 754.24


# ---------------------------------------------------------------- splits, cards and loans
def card_world():
    ff = alone()
    ff.acct("1", 1, "Checking", balance="2000")
    ff.acct("1", 5, "Visa", role="ccAsset", balance="-300")
    ff.acct("1", 7, "Car loan", type="liabilities", role=None, balance="0", debt_amount="9000", liability_type="loan")
    ff.tx("1", 1, "withdrawal", 120, "AMAZON", 5, 90, "2026-10-02", "Shopping")              # bought on the card
    ff.tx("1", 2, "transfer", 120, "Visa payment", 1, 5, "2026-10-20", "Credit card")        # paid off from checking, with a category
    ff.tx("1", 3, "withdrawal", 350, "Car payment", 1, 7, "2026-10-21", "Car")               # paying the loan: Firefly III counts it as an expense
    ff.tx("1", 4, "withdrawal", 200, "Loan payment", 1, 7, "2026-10-22")                     # without a category
    return ff


def test_paying_a_card_or_a_loan_is_never_counted_twice():
    db = read(card_world())
    t = {r["id"]: r for r in db.all("SELECT * FROM transactions")}
    assert (t["ff:2:out"]["amount"], t["ff:2:in"]["amount"], t["ff:2:out"]["category"], t["ff:2:in"]["category"]) == (-120, 120, "Transfer", "Transfer")
    assert (t["ff:3:out"]["category"], t["ff:3:in"]["category"], t["ff:3:in"]["account_id"], t["ff:3:in"]["amount"]) == ("Car", "Transfer", "ff:7", 350)
    assert (t["ff:4:out"]["category"], t["ff:4:in"]["category"]) == ("Transfer", "Transfer")
    assert {r["category"]: r["spent"] for r in ledger.spending_by_category(db)} == {"Shopping": 120, "Car": 350}
    q = ledger.query_transactions(db)
    assert q["real_in"] == 0 and q["real_out"] == -470                     # nothing arriving on the card or the loan is income


def test_a_transfer_to_a_closed_account_is_not_spending():
    ff = card_world()
    ff.acct("1", 8, "Old savings", role="savingAsset", balance="0", active=False)
    ff.tx("1", 9, "transfer", 500, "To old savings", 1, 8, "2026-10-25", "Savings goal")
    ff.tx("1", 10, "transfer", 80, "From old savings", 8, 1, "2026-10-26")
    db = read(ff)
    t = {r["id"]: r for r in db.all("SELECT * FROM transactions")}
    assert (t["ff:9:out"]["amount"], t["ff:9:out"]["category"], t["ff:10:in"]["amount"], t["ff:10:in"]["category"]) == (-500, "Transfer", 80, "Transfer")   # a closed account is kept, so both sides are a transfer
    assert "Savings goal" not in {r["category"] for r in ledger.spending_by_category(db)}


def test_a_split_withdrawal_is_one_row_per_split_and_rereading_is_stable():
    ff = card_world()
    split(ff, 40, [(41, "withdrawal", 30, "Groceries part", 1, 90, "Groceries"), (42, "withdrawal", 20, "Household part", 1, 90, "Shopping"),
                   (43, "transfer", 10, "Pocket money", 1, 5, None)])
    db = read(ff)
    db = read(ff, db)
    rows = db.all("SELECT * FROM transactions WHERE ff_group='40' ORDER BY id")
    assert [(r["id"], r["amount"], r["category"]) for r in rows] == [("ff:41", -30, "Groceries"), ("ff:42", -20, "Shopping"), ("ff:43:in", 10, "Transfer"), ("ff:43:out", -10, "Transfer")]
    spent = {r["category"]: r["spent"] for r in ledger.spending_by_category(db, "2026-10-12", "2026-10-12")}
    assert spent == {"Groceries": 30, "Shopping": 20}
    del ff.data["1"]["groups"][-1]["attributes"]["transactions"][1:]                          # the other splits are removed in Firefly III
    read(ff, db, full=False)
    assert [r["id"] for r in db.all("SELECT id FROM transactions WHERE ff_group='40'")] == ["ff:41"]


def test_a_repeating_transfer_with_a_category_is_not_a_subscription():
    ff = card_world()
    ff.acct("1", 3, "Savings", role="savingAsset", balance="100")
    for i, d in enumerate(("2026-07-01", "2026-08-01", "2026-09-01", "2026-10-01")):
        ff.tx("1", 60 + i, "transfer", 300, "Monthly savings", 1, 3, d, "Savings")
        ff.tx("1", 70 + i, "transfer", 120, "Visa autopay", 1, 5, d, "Credit card")
    db = read(ff)
    assert not [s for s in ledger.suggestions(db, TODAY) if s["source"] == "detected"]


# ---------------------------------------------------------------- missing and odd Firefly III data
def test_missing_and_odd_firefly_data_never_breaks_a_page(tmp_path):
    ff = world()
    d = ff.data["1"]
    ff.acct("1", 20, None, balance=None)
    d["accounts"][-1]["attributes"].pop("currency_code")
    ff.acct("1", 22, "Mortgage", type="liabilities", role=None, balance=None, debt_amount=None, liability_type="mortgage")
    ff.tx("1", 60, "withdrawal", 5, "", 1, 95, "2026-10-20")
    d["groups"][-1]["attributes"]["transactions"][0].update(description=None, destination_name=None, amount=None, currency_code=None)
    d["bills"].append({"type": "bills", "id": "2", "attributes": {"name": "Old gym", "amount_min": "25", "amount_max": "25", "amount_avg": None, "repeat_freq": "weekly", "skip": None,
                                                                  "date": "2025-01-01T00:00:00+00:00", "end_date": "2025-06-01T00:00:00+00:00", "pay_dates": None, "active": True,
                                                                  "currency_code": None, "notes": None}})
    d["bills"].append({"type": "bills", "id": "3", "attributes": {"name": None, "date": None}})
    d["bills"].append({"type": "bills", "id": "4", "attributes": {"name": "No date", "date": None, "amount_avg": "9", "repeat_freq": None}})
    d["piggies"].append({"type": "piggy-banks", "id": "2", "attributes": {"name": "Empty", "target_amount": None, "current_amount": None, "active": True, "target_date": None, "accounts": None}})
    d["piggies"].append({"type": "piggy-banks", "id": "3", "attributes": {"name": None, "accounts": [{"name": "no id"}]}})
    c = signed_in(app(tmp_path, ff))
    r = c.post("/api/refresh?full=true")
    assert r.status_code == 200, r.text
    acc = {a["id"]: a for a in c.get("/api/accounts").json()}
    assert acc["ff:20"]["name"] == "Account 20" and acc["ff:20"]["balance"] == 0 and acc["ff:22"]["balance"] == 0
    subs = {s["name"]: s for s in c.get("/api/subscriptions").json()["items"]}
    assert subs["Old gym"]["next_due"] is None and subs["Old gym"]["monthly"] == 0                  # ended: costs nothing a month any more
    assert c.get("/api/overview").json()["subscriptions_monthly"] == 1500 + subs["No date"]["monthly"]
    for p in ("/api/overview", "/api/transactions", "/api/accounts/ff:20", "/api/piggy-banks", "/api/forecast", "/api/plan", "/api/goals", "/api/upcoming?days=400",
              "/api/alerts", "/api/suggestions", "/api/summary", "/api/history", "/api/projection", "/api/spending", "/subscriptions.ics"):
        assert c.get(p).status_code == 200, p


def test_an_ended_bill_is_not_due_and_costs_nothing_a_month():
    db = DB(":memory:")
    with db.tx() as c:
        c.execute("INSERT INTO subscriptions(name,amount,cycle,every,unit,next_date,end_date,active) VALUES('Old',20,'monthly',1,'month','2026-01-05','2026-06-05',1)")
    s = ledger.subscriptions(db, TODAY)[0]
    assert s["next_due"] is None and s["monthly"] == 0
    assert ledger.overview(db, 30, TODAY)["subscriptions_monthly"] == 0


# ---------------------------------------------------------------- the subscription catcher on Firefly III data
def catcher_world():
    ff = card_world()
    for i, (d, a) in enumerate((("2026-06-14", 54.10), ("2026-07-14", 61.75), ("2026-08-13", 58.20), ("2026-09-14", 49.80), ("2026-10-14", 57.00))):
        ff.tx("1", 100 + i, "withdrawal", a, "VERIZON WIRELESS", 1, 96, d, "Bills")
    for i, d in enumerate(("2026-07-03", "2026-08-03", "2026-09-03", "2026-10-03")):
        ff.tx("1", 110 + i, "withdrawal", 12.99, "SPOTIFY P1A2B3", 5, 97, d)
    return ff


def test_the_catcher_finds_a_monthly_charge_whose_amount_moves_a_little():
    db = read(catcher_world())
    found = {s["name"]: s for s in ledger.suggestions(db, TODAY) if s["source"] == "detected"}
    assert "Verizon Wireless" in found and found["Verizon Wireless"]["unit"] == "month" and found["Verizon Wireless"]["next_date"] == "2026-11-14"
    assert "Spotify P1A2B3" in found
    assert not any("Visa" in n or "Car" in n or "Loan" in n for n in found)


def test_a_firefly_bill_is_not_suggested_again_even_under_another_name(tmp_path):
    ff = catcher_world()
    ff.data["1"]["bills"].append({"type": "bills", "id": "9", "attributes": {"name": "Phone", "amount_avg": "55", "repeat_freq": "monthly", "skip": 0, "date": "2026-01-14T00:00:00+00:00",
                                                                             "pay_dates": ["2026-11-14T00:00:00+00:00"], "active": True, "currency_code": "USD"}})
    ff.data["1"]["bills"].append({"type": "bills", "id": "10", "attributes": {"name": "Spotify", "amount_avg": "12.99", "repeat_freq": "monthly", "skip": 0, "date": "2026-01-03T00:00:00+00:00",
                                                                              "pay_dates": [], "active": True, "currency_code": "USD"}})
    for g in ff.data["1"]["groups"]:
        s = g["attributes"]["transactions"][0]
        if s["description"] == "VERIZON WIRELESS":
            s.update(subscription_id="9", subscription_name="Phone", bill_id="9", bill_name="Phone")
    c = signed_in(app(tmp_path, ff))
    names = [s["name"] for s in c.get("/api/suggestions").json() if s.get("source") == "detected"]
    assert names == []
    scan = c.post("/api/subscriptions/scan", json={}).json()
    assert scan["found"] == []


# ---------------------------------------------------------------- net worth history
def test_net_worth_history_ends_at_todays_net_worth_after_an_account_is_removed(tmp_path):
    ff = world()
    add_history(ff, "1", 1, {"2026-01-02": "500", "2026-11-10": "1200.50"})
    add_history(ff, "1", 3, {"2026-01-02": "5000", "2026-11-10": "5000"})
    ff.acct("1", 9, "Kids' account", balance="400", include_net_worth=False)
    add_history(ff, "1", 9, {"2026-01-02": "400"})
    c = signed_in(app(tmp_path, ff))
    c.post("/api/refresh?full=true")
    h = c.get("/api/history").json()
    assert h[-1]["net_worth"] == c.get("/api/overview").json()["net_worth"]
    del ff.data["1"]["accounts"][1]                                                     # the savings account is removed in Firefly III
    c.post("/api/refresh?full=true")
    h = c.get("/api/history").json()
    assert h[-1]["net_worth"] == c.get("/api/overview").json()["net_worth"]
    assert {x["date"]: x["net_worth"] for x in h}["2026-01-02"] == 500


def test_a_firefly_income_category_counts_as_income():
    ff = card_world()
    for i, d in enumerate(("2026-07-01", "2026-08-01", "2026-09-01", "2026-10-01", "2026-11-01")):
        ff.tx("1", 200 + i, "deposit", 2500, "ACME PAYROLL", 90, 1, d, "Salary")
    ff.tx("1", 210, "withdrawal", 40, "Pharmacy", 1, 91, "2026-10-09", "Health stuff")
    db = read(ff)
    kinds = {r["name"]: r["kind"] for r in db.all("SELECT name, kind FROM categories")}
    assert kinds["Salary"] == "income" and kinds["Health stuff"] == "expense"
    f = ledger.spending_forecast(db, TODAY)
    assert f["income_avg"] == 2500 and f["income_source"] == "history"


def test_a_bill_paid_under_its_own_category_is_not_forecast_twice():
    ff = card_world()
    ff.data["1"]["bills"].append({"type": "bills", "id": "1", "attributes": {"name": "Rent", "amount_avg": "1500", "repeat_freq": "monthly", "skip": 0, "date": "2026-01-25T00:00:00+00:00",
                                                                             "pay_dates": ["2026-11-25T00:00:00+00:00"], "active": True, "currency_code": "USD"}})
    for i, d in enumerate(("2026-07-25", "2026-08-25", "2026-09-25", "2026-10-25")):
        ff.tx("1", 300 + i, "withdrawal", 1500, "Landlord", 1, 98, d, "Housing")
        ff.data["1"]["groups"][-1]["attributes"]["transactions"][0].update(bill_id="1", bill_name="Rent")
    db = read(ff)
    assert db.one("SELECT category FROM subscriptions WHERE name='Rent'")["category"] == "Housing"
    f = {c["category"]: c for c in ledger.spending_forecast(db, TODAY)["categories"]}
    assert f["Housing"]["forecast"] == 1500 and "Subscriptions" not in f


def test_a_loan_paid_past_zero_and_a_closed_account_as_firefly_iii_6_7_9_shows_them():
    ff = alone()
    ff.acct("1", 1, "Checking", balance="100")
    ff.acct("1", 7, "Car loan", type="liabilities", role=None, balance="-16250", debt_amount="16250", liability_type="loan", liability_direction="debit")
    ff.acct("1", 8, "Line of credit", type="liabilities", role=None, balance="3543", debt_amount="-3543", liability_type="loan", liability_direction="debit")
    ff.acct("1", 9, "Car loan (old asset)", balance="-23211.33", active=False)            # the account the connector switched off when the loan moved
    db = read(ff)
    acc = {a["name"]: a for a in db.all("SELECT * FROM accounts")}
    assert (acc["Car loan"]["kind"], acc["Car loan"]["balance"]) == ("liability", 16250.0)
    assert (acc["Line of credit"]["kind"], acc["Line of credit"]["balance"]) == ("liability", -3543.0)        # overpaid: not 3,543 more owed
    old = acc["Car loan (old asset) (closed)"]
    assert old["ff_closed"] == 1 and old["in_net_worth"] == 0
    titles = [a["title"] for a in ledger.alerts(db, TODAY)]
    assert not any("old asset" in t or "Car loan" in t for t in titles)                 # a switched-off account raises no "overdrawn"


def test_net_worth_can_also_be_shown_without_liabilities(tmp_path):
    ff = card_world()                        # checking 2000, a card owing 300, a car loan owing 9000
    c = signed_in(app(tmp_path, ff))
    ov = c.get("/api/overview").json()
    assert ov["net_worth"] == 2000 - 300 - 9000 and ov["net_worth_without_liabilities"] == 1700 and ov["net_worth_two"] is False
    assert c.put("/api/settings", json={"nw_without_liabilities": "on"}).json()["nw_without_liabilities"] == "on"
    assert c.get("/api/overview").json()["net_worth_two"] is True
    hist = c.get("/api/history").json()
    assert hist and hist[-1]["net_worth"] == -7300 and hist[-1]["without_liabilities"] == 1700


def test_budgets_are_suggested_from_the_typical_month_of_real_spending():
    from datetime import date
    from coinpile import plan
    ff = alone()
    ff.acct("1", 1, "Checking", balance="2000")
    n = 100
    for m, groceries, gas in (("2026-08", 410.20, 60), ("2026-09", 388.00, 0), ("2026-10", 455.10, 72.5)):
        n += 1; ff.tx("1", n, "withdrawal", groceries, "KROGER", 1, 90, m + "-05", "Groceries")
        n += 1; ff.tx("1", n, "withdrawal", 900, "TV", 1, 91, m + "-07", "Shopping") if m == "2026-09" else None
        if gas:
            n += 1; ff.tx("1", n, "withdrawal", gas, "SHELL", 1, 92, m + "-09", "Gas")
    db = read(ff)
    with db.tx() as c:
        c.execute("INSERT OR REPLACE INTO budgets VALUES(?,?)", ("Groceries", 300))
    r = plan.budget_suggestions(db, date(2026, 11, 20), 3)
    by = {i["category"]: i for i in r["items"]}
    assert r["months"] == ["2026-08", "2026-09", "2026-10"]
    assert by["Groceries"]["typical"] == 410.2 and by["Groceries"]["suggested"] == 420 and by["Groceries"]["current_budget"] == 300
    assert by["Gas"]["typical"] == 60 and by["Gas"]["suggested"] == 60          # a month with no gas counts as zero
    assert "Shopping" not in by                                                  # one big purchase is not a habit
    assert [m["spent"] for m in by["Gas"]["by_month"]] == [60, 0, 72.5]


def test_the_investments_chart_groups_by_day_week_or_month(tmp_path):
    from coinpile import investments
    db = DB(tmp_path / "x.db")
    with db.tx() as c:
        for ts, a, b in (("2026-10-30T10:00:00", "a", 100), ("2026-11-02T10:00:00", "a", 110), ("2026-11-02T11:00:00", "b", 50), ("2026-11-05T10:00:00", "a", 120)):
            c.execute("INSERT INTO snapshots(account_id, ts, balance) VALUES(?,?,?)", (a, ts, b))
    day = investments.history(db, ["a", "b"], "day", 30)
    assert day[0] == {"date": "2026-10-30", "value": 100} and day[-1] == {"date": "2026-11-05", "value": 170} and len(day) == 7   # empty days carry the last value
    assert investments.history(db, ["a", "b"], "week", 10) == [{"date": "2026-10-26", "value": 100}, {"date": "2026-11-02", "value": 170}]
    assert investments.history(db, ["a", "b"], "month", 12) == [{"date": "2026-10", "value": 100}, {"date": "2026-11", "value": 170}]
    assert investments.history(db, ["a", "b"], "day", 2) == day[-2:]


# ---------------------------------------------------------------- liabilities, as Firefly III names them
def test_a_mortgage_is_a_liability_named_by_its_firefly_type_and_an_old_loan_row_is_moved_over(tmp_path):
    ff = card_world()
    ff.acct("1", 8, "House", type="liabilities", role=None, balance="-200000", debt_amount="200000", liability_type="mortgage", liability_direction="debit")
    c = signed_in(app(tmp_path, ff))
    acc = {a["name"]: a for a in c.get("/api/accounts").json()}
    assert (acc["House"]["kind"], acc["House"]["subtype"], acc["House"]["balance"]) == ("liability", "mortgage", 200000.0)
    ov = c.get("/api/overview").json()
    assert ov["by_kind"]["liability"] == 209000 and ov["net_worth"] == 2000 - 300 - 209000 and ov["net_worth_without_liabilities"] == 1700
    # a database from before the rename: "loan" rows and the old setting name are moved over when it opens
    db = DB(str(tmp_path / "old.db"))
    with db.tx() as x:
        x.execute("INSERT INTO accounts(id,source,name,kind,balance) VALUES('own-1','manual','Old car','loan',5000)")
        x.execute("INSERT INTO settings(key,value) VALUES('nw_without_loans','on')")
    db.conn.close()
    db = DB(str(tmp_path / "old.db"))
    assert dict(db.one("SELECT kind, subtype FROM accounts WHERE id='own-1'")) == {"kind": "liability", "subtype": "loan"}
    assert db.one("SELECT value FROM settings WHERE key='nw_without_liabilities'")["value"] == "on"


def test_adding_a_liability_by_hand_takes_firefly_iiis_types_and_still_reads_loan(tmp_path):
    c = signed_in(app(tmp_path, card_world()))
    m = c.post("/api/accounts", json={"name": "House", "kind": "liability", "liability_type": "mortgage", "balance": 150000, "coinpile_only": True}).json()
    assert (m["kind"], m["subtype"]) == ("liability", "mortgage")
    old = c.post("/api/accounts", json={"name": "Truck", "kind": "loan", "balance": 8000, "coinpile_only": True}).json()
    assert (old["kind"], old["subtype"]) == ("liability", "loan")                          # the old name still works
    assert c.post("/api/accounts", json={"name": "X", "kind": "liability", "liability_type": "lease"}).status_code == 422
    assert c.get("/api/overview").json()["net_worth"] == 2000 - 300 - 9000 - 150000 - 8000


def test_a_liability_sent_to_firefly_iii_keeps_its_type(tmp_path):
    ff = card_world()
    c = signed_in(app(tmp_path, ff))
    c.put("/api/settings", json={"ff_send_accounts": "on"})
    assert c.post("/api/accounts", json={"name": "House", "kind": "liability", "liability_type": "mortgage", "balance": 1000}).status_code == 200
    body = next(b for m, p, b in ff.writes if m == "POST" and p == "/accounts")
    assert (body["type"], body["liability_type"], body["liability_direction"]) == ("liabilities", "mortgage", "debit")


# ---------------------------------------------------------------- more taken from Firefly III: rates, payment days, account types, budgets, rules
def test_firefly_iiis_interest_rate_payment_day_and_account_types_are_read(tmp_path):
    ff = card_world()
    ff.data["1"]["accounts"] = [a for a in ff.data["1"]["accounts"] if a["id"] not in ("5", "7")]
    ff.acct("1", 5, "Visa", role="ccAsset", balance="-300", credit_card_type="monthlyFull", monthly_payment_date=(TODAY + timedelta(days=2)).isoformat())
    ff.acct("1", 7, "Car loan", type="liabilities", role=None, balance="0", debt_amount="9000", liability_type="loan", interest="0.5", interest_period="monthly")
    ff.acct("1", 9, "Joint checking", role="sharedAsset", balance="100")
    c = signed_in(app(tmp_path, ff))
    acc = {a["name"]: a for a in c.get("/api/accounts").json()}
    assert acc["Car loan"]["ff_apr"] == 6.0 and acc["Car loan"]["ff_interest_period"] == "monthly"          # 0.5% a month is 6% a year
    assert acc["Visa"]["ff_due_date"] == (TODAY + timedelta(days=2)).isoformat() and acc["Joint checking"]["subtype"] == "shared"
    due = [a for a in c.get("/api/alerts").json() if a["kind"] == "card_due"]
    assert len(due) == 1 and due[0]["severity"] == "warning" and "300.00 owed" in due[0]["detail"]
    from coinpile import ledger
    assert ledger.next_due("2026-01-31", date(2026, 4, 5)).isoformat() == "2026-04-30" and ledger.next_due("2026-01-03", date(2026, 12, 5)).isoformat() == "2027-01-03"


def test_the_payoff_planner_takes_the_rate_and_balance_from_firefly_iii(tmp_path):
    ff = card_world()
    ff.data["1"]["accounts"] = [a for a in ff.data["1"]["accounts"] if a["id"] != "7"]
    ff.acct("1", 7, "Car loan", type="liabilities", role=None, balance="0", debt_amount="9000", liability_type="loan", interest="6", interest_period="yearly")
    import json
    from devtools.fake_llm import openai_server
    script, log = [[("loan_payoff", {"account_id": "ff:7", "payment": 300}), ("loan_payoff", {"account_id": "ff:1", "payment": 300})]], []
    a = __import__("coinpile.web", fromlist=["x"]).create_app(firefly_url="https://firefly.example.com", data_dir=str(tmp_path), firefly_transport=ff.transport(), llm_transport=openai_server(script, log), today=lambda: TODAY)
    c = signed_in(a)
    c.post("/api/agent/providers", json={"name": "Local", "kind": "openai", "base_url": "http://localhost:11434/v1", "model": "llama3", "tools": True})
    c.post("/api/agent/chat", json={"messages": [{"role": "user", "content": "pay off the car"}]})
    got = [json.loads(m["content"]) for m in log[1]["body"]["messages"] if m["role"] == "tool"]
    assert got[0]["months"] == 33 and "from Firefly III" in got[0]["source"]
    assert "error" in got[1]                                                              # checking has no rate


def test_budget_limits_and_account_terms_are_written_back_to_firefly_iii_only_when_switched_on(tmp_path):
    ff = card_world()
    ff.data["1"]["budgets"] = [{"type": "budgets", "id": "1", "attributes": {"name": "Groceries", "active": True, "spent": [{"sum": "-82.40"}]}}]
    c = signed_in(app(tmp_path, ff))
    m = TODAY.isoformat()[:7]
    assert c.put("/api/firefly/budgets", json={"name": "Groceries", "amount": 450, "month": m}).status_code == 409       # read only until switched on
    assert c.put("/api/accounts/ff:7", json={"apr": 5.5}).status_code == 409
    c.put("/api/settings", json={"ff_send_budgets": "on", "ff_send_accounts": "on"})
    assert c.put("/api/firefly/budgets", json={"name": "Groceries", "amount": 450, "month": m}).json()["budget_id"] == "1"
    assert c.get(f"/api/firefly/budgets?month={m}").json()["items"][0]["limit"] == 450
    assert c.put("/api/firefly/budgets", json={"name": "Gas\nx", "amount": 1}).status_code == 422
    assert c.put("/api/accounts/ff:7", json={"apr": 5.5}).status_code == 200
    assert c.put("/api/accounts/ff:5", json={"due_day": 31}).status_code == 200
    acc = {a["id"]: a for a in c.get("/api/accounts").json()}
    assert acc["ff:7"]["ff_apr"] == 5.5 and int(acc["ff:5"]["ff_due_date"][8:]) >= 28               # read back from Firefly III, which stays the source
    body = next(b for mt, p, b in reversed(ff.writes) if mt == "PUT" and p == "/accounts/7")
    assert (body["interest"], body["interest_period"]) == ("5.5000", "yearly")
    assert c.put("/api/accounts/ff:1", json={"apr": 3}).status_code == 422                            # only a liability has a rate


def test_firefly_iiis_rules_are_listed_next_to_coinpiles(tmp_path):
    ff = card_world()
    ff.data["1"]["rule_groups"] = [{"type": "rule_groups", "id": "3", "attributes": {"title": "Coinpile"}}]
    ff.data["1"]["rules"] = [{"title": "Kroger is Groceries", "rule_group_id": "3", "trigger": "store-journal", "active": True, "strict": True,
                             "triggers": [{"type": "description_contains", "value": "KROGER"}], "actions": [{"type": "set_category", "value": "Groceries"}]}]
    r = signed_in(app(tmp_path, ff)).get("/api/firefly/rules").json()
    assert r == [{"id": "1", "group": "Coinpile", "title": "Kroger is Groceries", "active": True, "when": "store-journal", "all": True,
                  "triggers": ["description_contains KROGER"], "actions": ["set_category Groceries"], "coinpile": True}]
