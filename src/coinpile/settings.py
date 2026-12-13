"""Each person's settings, in their own database (secrets Fernet-encrypted). Nothing falls back to the container's environment except two
non-secret defaults (CONNECTOR_URL, REFRESH_MINUTES): one person must never be handed another's (or the operator's) credentials."""
import os
import re

from coinpile import crypto

SOURCES = ("auto", "plaid", "csv", "live")
SHAREABLE = ("net_worth", "subscriptions", "bills", "bill_list", "alerts", "alert_list", "savings", "goals", "spending", "budgets", "paycheck", "week", "robinhood_main", "robinhood_agent", "holdings", "daily", "trading")
# key -> (kind, secret, env fallback)
SPEC = {
    "share": ("list", False, ""),
    "rh_main_source": ("choice", False, ""),
    "plaid_client_id": ("str", False, ""), "plaid_secret": ("str", True, ""), "plaid_env": ("str", False, ""),
    "caldav_url": ("str", False, ""), "caldav_user": ("str", False, ""),
    "caldav_password": ("str", True, ""),
    "rh_mcp_url": ("str", False, ""), "rh_mcp_token": ("str", True, ""),
    "rh_mcp_read_tools": ("str", False, ""),
    "rh_mcp_refresh": ("str", True, ""), "rh_mcp_expires": ("str", False, ""), "rh_mcp_client": ("str", False, ""), "rh_mcp_meta": ("str", False, ""),
    # the auto wallet's own Robinhood sign-in (trading.py): separate from the read-only one above, used only for the Agentic account
    "rh_trade_token": ("str", True, ""), "rh_trade_refresh": ("str", True, ""), "rh_trade_expires": ("str", False, ""), "rh_trade_client": ("str", False, ""), "rh_trade_meta": ("str", False, ""),
    "rh_mcp_tool_balances": ("str", False, ""),
    "rh_mcp_tool_positions": ("str", False, ""),
    "rh_mcp_tool_history": ("str", False, ""),
    # Coinpile: the Plaid connector this person's banks go through (optional), and bookkeeping for the Firefly III copy
    "connector_url": ("str", False, "CONNECTOR_URL"), "connector_name": ("str", False, ""), "connector_token": ("str", True, ""),
    "refresh_minutes": ("int", False, "REFRESH_MINUTES"),
    "wh_cursor": ("str", False, ""),
    "ff_webhook_secret": ("str", True, ""), "ff_hook_key": ("str", False, ""), "ff_last_hook": ("str", False, ""),
    "ff_send_goals": ("onoff", False, ""), "ff_send_piggies": ("onoff", False, ""), "ff_send_bills": ("onoff", False, ""), "ff_send_categories": ("onoff", False, ""), "ff_send_accounts": ("onoff", False, ""), "ff_send_budgets": ("onoff", False, ""), "ff_last_refresh": ("str", False, ""), "ff_last_full": ("str", False, ""), "ff_last_error": ("str", False, ""),
    "ai_categorize": ("onoff", False, ""), "ai_categorize_auto": ("onoff", False, ""),     # AI guesses for transactions no rule could place (costs model calls; off by default)
    "ai_categorize_since": ("str", False, ""),
    "model_calls": ("onoff", False, ""),          # the Model calls switch: off stops every model call for this person (chat, AI categories, trader)
    "nw_without_liabilities": ("onoff", False, ""),     # show net worth twice: with liabilities and without them
    "searx_insecure": ("onoff", False, ""),       # trust the SearXNG server's own (self-signed) certificate
    "currency": ("str", False, ""),            # the primary currency of the person's Firefly III (every total is in it), as last read
    # Plaid cost guard. Rates are YOURS to enter: Plaid shows them in its dashboard, not in any public price list.
    "plaid_rate_item_month": ("num", False, ""), "plaid_use_recurring": ("onoff", False, ""), "plaid_min_minutes": ("int", False, ""), "plaid_budget_month": ("num", False, ""), "plaid_daily_cap": ("int", False, ""), "agent_provider": ("int", False, ""), "searx_url": ("str", False, ""), "alert_missed": ("onoff", False, ""), "sync_minutes": ("int", False, ""), "alert_maturity_days": ("int", False, ""), "notify_url": ("str", True, ""), "notify_min_severity": ("sev", False, ""), "notify_url_cds": ("str", True, ""), "notify_min_severity_cds": ("sev", False, ""), "alert_untracked": ("onoff", False, ""),
}


# Out of the box Plaid is kept cheap: at most $5 a month and a modest daily call cap; each bank is asked on a schedule that suits what it holds (see plaidplan.py).
DEFAULTS = {"plaid_budget_month": "5", "plaid_min_minutes": "0", "plaid_daily_cap": "300", "refresh_minutes": "10", "ff_send_goals": "off", "ff_send_piggies": "off", "ff_send_bills": "off", "ff_send_categories": "off", "ff_send_accounts": "off", "ff_send_budgets": "off", "ai_categorize": "off", "ai_categorize_auto": "off", "nw_without_liabilities": "off"}
INTERNAL = {"ff_last_refresh", "ff_last_full", "ff_last_error", "currency"}


def set_value(db, key: str, value: str) -> None:
    """Bookkeeping values the app writes itself (not checked like a user's input)."""
    secret = SPEC[key][1]
    with db.tx() as c:
        c.execute("INSERT OR REPLACE INTO settings VALUES(?,?,?)", (key, crypto.encrypt(value) if secret and value else value, int(secret)))


def get(db, key: str) -> str:
    kind, secret, env = SPEC[key]
    row = db.one("SELECT value FROM settings WHERE key=?", (key,))
    if row is not None:
        return crypto.decrypt(row["value"]) if secret and row["value"] else (row["value"] or "")
    if key in DEFAULTS:
        return DEFAULTS[key]
    return os.environ.get(env, "") if env else ("auto" if key == "rh_main_source" else "on" if kind == "onoff" else ("info" if key.endswith("_cds") else "warning") if kind == "sev" else "")


def get_list(db, key: str) -> list[str]:
    return [x.strip() for x in get(db, key).split(",") if x.strip()]


def validate(key: str, value) -> str:
    if key not in SPEC:
        raise ValueError(f"unknown setting {key!r}")
    kind = SPEC[key][0]
    if kind == "list":
        items = value if isinstance(value, list) else [x for x in str(value).split(",") if x]
        bad = [i for i in items if i not in SHAREABLE]
        if bad:
            raise ValueError(f"share may only contain {', '.join(SHAREABLE)}")
        return ",".join(items)
    v = str(value).strip()
    if kind == "sev" and v not in ("", "info", "warning", "critical"):
        raise ValueError(f"{key} must be info, warning or critical")
    if kind == "onoff" and v not in ("on", "off"):
        raise ValueError(f"{key} must be on or off")
    if kind == "choice" and v not in SOURCES:
        raise ValueError(f"{key} must be one of {', '.join(SOURCES)}")
    if kind in ("num", "int") and v:
        try:
            n = float(v)
            assert 0 <= n < 1e12 and (kind == "num" or n == int(n))
        except (ValueError, AssertionError, OverflowError):
            raise ValueError(f"{key} must be a non-negative {'number' if kind == 'num' else 'whole number'}")
    if key == "plaid_env" and v not in ("", "sandbox", "production"):
        raise ValueError("plaid_env must be sandbox or production")
    if key == "plaid_client_id" and v and not re.fullmatch(r"[A-Za-z0-9]{8,64}", v):
        raise ValueError("that does not look like a Plaid Client ID (letters and digits only)")
    if key == "plaid_secret" and v and not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", v):
        raise ValueError("that does not look like a Plaid secret (letters and digits only)")
    if len(v) > 2000:
        raise ValueError(f"{key} too long")
    if ("_url" in key) and v and not v.startswith(("http://", "https://")):
        raise ValueError(f"{key} must start with http:// or https://")
    return v


def put(db, key: str, value) -> None:
    v = validate(key, value)
    secret = SPEC[key][1]
    with db.tx() as c:
        c.execute("INSERT OR REPLACE INTO settings VALUES(?,?,?)", (key, crypto.encrypt(v) if secret and v else v, int(secret)))


def view(db) -> dict:
    """What the UI sees: secrets are never returned, only whether they are set."""
    out = {}
    for k, (kind, secret, _) in SPEC.items():
        v = get(db, k)
        out[k] = {"set": bool(v)} if secret else (get_list(db, k) if kind == "list" else v)
    return out
