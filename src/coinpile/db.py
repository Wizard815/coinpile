"""One person's SQLite store (a local copy of their Firefly III plus what Coinpile keeps itself). Signed amounts: positive = money IN, negative = money OUT."""
import os
import sqlite3
import threading
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS plaid_items(item_id TEXT PRIMARY KEY, institution TEXT, token_enc TEXT NOT NULL, cursor TEXT);
CREATE TABLE IF NOT EXISTS accounts(
  id TEXT PRIMARY KEY, item_id TEXT, source TEXT NOT NULL, institution TEXT, name TEXT, kind TEXT,  -- kind: cash|credit|investment|liability (Firefly III's name; subtype holds its loan/debt/mortgage)
  balance REAL, currency TEXT DEFAULT 'USD', updated TEXT);
CREATE TABLE IF NOT EXISTS transactions(
  id TEXT PRIMARY KEY, account_id TEXT, date TEXT, name TEXT, amount REAL, currency TEXT DEFAULT 'USD',
  category TEXT, pending INTEGER DEFAULT 0, source TEXT);
CREATE INDEX IF NOT EXISTS tx_date ON transactions(date DESC);
CREATE TABLE IF NOT EXISTS subscriptions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, amount REAL NOT NULL, currency TEXT DEFAULT 'USD',
  cycle TEXT NOT NULL, next_date TEXT NOT NULL, category TEXT DEFAULT '', url TEXT DEFAULT '', notes TEXT DEFAULT '',
  source TEXT DEFAULT 'manual', plaid_stream_id TEXT UNIQUE, active INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS holdings(account_id TEXT, symbol TEXT, name TEXT, quantity REAL, price REAL, value REAL, PRIMARY KEY(account_id, symbol));
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT, secret INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS plaid_usage(day TEXT, endpoint TEXT, calls INTEGER DEFAULT 0, PRIMARY KEY(day, endpoint));
CREATE TABLE IF NOT EXISTS categories(name TEXT PRIMARY KEY, kind TEXT DEFAULT 'expense', builtin INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS category_rules(id INTEGER PRIMARY KEY AUTOINCREMENT, pattern TEXT NOT NULL UNIQUE, category TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS cat_memory(mkey TEXT PRIMARY KEY, category TEXT NOT NULL, created TEXT);
CREATE TABLE IF NOT EXISTS budgets(category TEXT PRIMARY KEY, monthly_amount REAL NOT NULL);
CREATE TABLE IF NOT EXISTS savings(
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, kind TEXT DEFAULT 'savings', institution TEXT DEFAULT '', balance REAL DEFAULT 0,
  apy REAL DEFAULT 0, opened TEXT, maturity TEXT, term_months INTEGER, account_id TEXT, goal REAL, notes TEXT DEFAULT '', active INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS notes(id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, body TEXT DEFAULT '', author TEXT DEFAULT 'me', pinned INTEGER DEFAULT 0, created TEXT, updated TEXT);
CREATE TABLE IF NOT EXISTS providers(
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, kind TEXT NOT NULL, base_url TEXT NOT NULL, model TEXT NOT NULL,
  key_enc TEXT DEFAULT '', tools INTEGER DEFAULT 1, allow_cloud INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS proposals(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, amount REAL, every INTEGER, unit TEXT, account_id TEXT, reason TEXT, status TEXT DEFAULT 'pending');
CREATE TABLE IF NOT EXISTS dismissed(key TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS chats(id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, provider_id INTEGER, summary TEXT DEFAULT '', created TEXT, updated TEXT);
CREATE TABLE IF NOT EXISTS joint_accounts(id INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT UNIQUE, peer TEXT NOT NULL, peer_account TEXT, peer_name TEXT, peer_mask TEXT, my_share REAL NOT NULL DEFAULT 50, state TEXT NOT NULL, peer_stats TEXT, sent_sig TEXT, created TEXT);
CREATE TABLE IF NOT EXISTS agent_actions(id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER, tool TEXT NOT NULL, args TEXT NOT NULL, summary TEXT NOT NULL, target TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'asked', result TEXT, created TEXT, decided TEXT);
CREATE TABLE IF NOT EXISTS chat_messages(id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL, trace TEXT DEFAULT '', compacted INTEGER DEFAULT 0, created TEXT);
CREATE INDEX IF NOT EXISTS cm_chat ON chat_messages(chat_id, id);
CREATE TABLE IF NOT EXISTS goals(
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, target REAL NOT NULL, deadline TEXT, priority INTEGER DEFAULT 2, monthly REAL DEFAULT 0,
  note TEXT DEFAULT '', status TEXT DEFAULT 'active', created TEXT, closed TEXT);
CREATE TABLE IF NOT EXISTS links(peer TEXT PRIMARY KEY, status TEXT NOT NULL, created TEXT);   -- status: invited (I asked) | pending (they asked) | active
CREATE TABLE IF NOT EXISTS goal_partners(goal_id INTEGER NOT NULL, peer TEXT NOT NULL, amount REAL NOT NULL DEFAULT 0, PRIMARY KEY(goal_id, peer));
CREATE TABLE IF NOT EXISTS goal_notes(id TEXT PRIMARY KEY, goal_id INTEGER NOT NULL, author TEXT NOT NULL, ts TEXT NOT NULL, text TEXT NOT NULL, deleted INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS outbox(peer TEXT NOT NULL, kind TEXT NOT NULL, ref TEXT NOT NULL DEFAULT '', payload TEXT NOT NULL, PRIMARY KEY(peer, kind, ref));
CREATE TABLE IF NOT EXISTS link_shares(peer TEXT NOT NULL, kind TEXT NOT NULL, ref TEXT NOT NULL, sent_sig TEXT, PRIMARY KEY(peer, kind, ref));   -- what I have chosen to let a linked person see
CREATE TABLE IF NOT EXISTS shared_in(peer TEXT NOT NULL, kind TEXT NOT NULL, ref TEXT NOT NULL, name TEXT, institution TEXT, acct_kind TEXT, balance REAL, updated TEXT, PRIMARY KEY(peer, kind, ref));   -- what linked people let me see
CREATE TABLE IF NOT EXISTS allocations(id INTEGER PRIMARY KEY AUTOINCREMENT, goal_id INTEGER NOT NULL, place TEXT NOT NULL DEFAULT '', amount REAL NOT NULL, UNIQUE(goal_id, place));
CREATE TABLE IF NOT EXISTS incomes(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, amount REAL NOT NULL, every INTEGER DEFAULT 1, unit TEXT DEFAULT 'month', next_date TEXT NOT NULL, account_id TEXT, active INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS chat_links(chat_id INTEGER NOT NULL, kind TEXT NOT NULL, ref_id INTEGER NOT NULL, PRIMARY KEY(chat_id, kind, ref_id));
CREATE TABLE IF NOT EXISTS api_tokens(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE, scopes TEXT NOT NULL, created TEXT, last_used TEXT, revoked INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS notified(key TEXT PRIMARY KEY, severity TEXT, sent TEXT);
CREATE TABLE IF NOT EXISTS snapshots(ts TEXT, account_id TEXT, balance REAL);
CREATE TABLE IF NOT EXISTS events(  -- the money-movement log that feeds the Atom/RSS feed
  id TEXT PRIMARY KEY, ts TEXT NOT NULL, kind TEXT NOT NULL, title TEXT NOT NULL, amount REAL, account_id TEXT, detail TEXT);
CREATE INDEX IF NOT EXISTS ev_ts ON events(ts DESC);
CREATE TABLE IF NOT EXISTS ff_piggy(id TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ff_pending(key TEXT PRIMARY KEY, ext TEXT NOT NULL, ts REAL NOT NULL);   -- a change sent to Firefly III whose answer never came
CREATE TABLE IF NOT EXISTS ff_goal_piggy(goal_id INTEGER PRIMARY KEY, piggy_id TEXT NOT NULL, sig TEXT);   -- goals sent to Firefly III as piggy banks   -- Firefly III piggy banks, as last read
"""


COLUMNS = {  # added after the first release: (table, column) -> DDL fragment
    ("accounts", "ff_apr"): "REAL", ("accounts", "ff_interest_period"): "TEXT", ("accounts", "ff_due_date"): "TEXT",     # from Firefly III: a liability's yearly rate, a card's payment day
    ("subscriptions", "every"): "INTEGER DEFAULT 1", ("subscriptions", "unit"): "TEXT DEFAULT 'month'",
    ("subscriptions", "account_id"): "TEXT", ("subscriptions", "payment_method"): "TEXT DEFAULT ''",
    ("subscriptions", "payer"): "TEXT DEFAULT 'me'", ("subscriptions", "payer_name"): "TEXT DEFAULT ''",
    ("subscriptions", "notify_days"): "INTEGER DEFAULT 3", ("subscriptions", "plan_total"): "INTEGER", ("notes", "tags"): "TEXT DEFAULT ''", ("incomes", "source"): "TEXT DEFAULT 'manual'", ("accounts", "sv_kind"): "TEXT", ("accounts", "apy"): "REAL", ("accounts", "maturity"): "TEXT", ("accounts", "opened"): "TEXT", ("accounts", "term_months"): "INTEGER", ("notes", "piggy_id"): "TEXT", ("transactions", "tags"): "TEXT", ("transactions", "budget"): "TEXT", ("transactions", "payee"): "TEXT", ("incomes", "ff_key"): "TEXT", ("subscriptions", "end_date"): "TEXT", ("subscriptions", "created"): "TEXT", ("subscriptions", "match_key"): "TEXT", ("incomes", "match_key"): "TEXT",
    ("transactions", "plaid_category"): "TEXT", ("transactions", "category_locked"): "INTEGER DEFAULT 0", ("transactions", "ai_category"): "TEXT", ("transactions", "cat_ok"): "INTEGER DEFAULT 0", ("transactions", "ff_uncat"): "INTEGER DEFAULT 0", ("transactions", "ai_seen"): "INTEGER DEFAULT 0", ("transactions", "notes"): "TEXT DEFAULT ''", ("transactions", "ff_group"): "TEXT",
    ("accounts", "min_balance"): "REAL", ("accounts", "subtype"): "TEXT", ("accounts", "savings_pool"): "INTEGER", ("accounts", "mask"): "TEXT", ("plaid_items", "last_sync"): "REAL", ("plaid_items", "last_slow"): "REAL", ("plaid_items", "schedule"): "TEXT", ("plaid_items", "category"): "TEXT", ("accounts", "category"): "TEXT", ("plaid_items", "last_hook"): "REAL", ("plaid_items", "status"): "TEXT", ("plaid_items", "status_detail"): "TEXT", ("plaid_items", "hook_url"): "TEXT", ("plaid_items", "recurring"): "TEXT", ("accounts", "joint_with"): "TEXT", ("accounts", "my_share"): "REAL", ("goals", "shared_id"): "TEXT", ("goals", "members"): "TEXT", ("goals", "shared_state"): "TEXT", ("goals", "rev"): "INTEGER DEFAULT 0", ("goals", "edited_by"): "TEXT", ("goals", "sent_sig"): "TEXT", ("accounts", "nickname"): "TEXT", ("accounts", "pinned"): "INTEGER DEFAULT 0", ("providers", "context_tokens"): "INTEGER DEFAULT 8192", ("chat_messages", "peer"): "INTEGER DEFAULT 0", ("chats", "summary_peer"): "INTEGER DEFAULT 0", ("goals", "approved"): "TEXT", ("incomes", "currency"): "TEXT",
    # money in another currency than the person's primary one: balance/amount hold the primary-currency value (what every total adds up),
    # native_* the account's own amount and currency (NULL when it is the primary currency)
    ("accounts", "native_balance"): "REAL", ("accounts", "native_currency"): "TEXT", ("accounts", "in_net_worth"): "INTEGER DEFAULT 1", ("accounts", "in_totals"): "INTEGER DEFAULT 1", ("accounts", "ff_closed"): "INTEGER DEFAULT 0",
    ("transactions", "native_amount"): "REAL", ("transactions", "native_currency"): "TEXT", ("transactions", "ff_bill"): "TEXT",
    ("subscriptions", "native_amount"): "REAL", ("subscriptions", "native_currency"): "TEXT",
    # holdings: last known positions per investment account (Robinhood), for the Orb's holdings share
    ("holdings", "net_cost"): "REAL", ("holdings", "updated"): "TEXT",
}
DEFAULT_CATEGORIES = [("Income", "income"), ("Food", "expense"), ("Groceries", "expense"), ("Clothes", "expense"), ("Fun", "expense"), ("Games", "expense"),
                      ("Gas", "expense"), ("Transport", "expense"), ("Bills", "expense"), ("Housing", "expense"), ("Health", "expense"), ("Shopping", "expense"),
                      ("Subscriptions", "expense"), ("Travel", "expense"), ("Savings", "transfer"), ("Investing", "transfer"), ("Transfer", "transfer"), ("Misc", "expense")]


class Closed(Exception):
    """This person's database was closed (Forget me) while something still wanted it."""


class DB:
    closed = False

    def close(self) -> None:
        """Close under the lock, so no other thread is inside a query on this connection when it goes."""
        with self.lock:
            if not self.closed:
                self.closed = True
                self.conn.close()

    def __init__(self, path: str | None = None):
        path = path or os.environ.get("COINPILE_DB", "/data/coinpile.db")
        if path != ":memory:":
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        if path != ":memory:":
            try:
                os.chmod(path, 0o600)                       # a person's money data: readable by Coinpile only
            except OSError:
                pass
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        with self.tx() as c:
            c.executescript(SCHEMA)
            for (table, col), ddl in COLUMNS.items():
                if col not in [r[1] for r in c.execute(f"PRAGMA table_info({table})")]:
                    c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
            c.executemany("INSERT OR IGNORE INTO categories(name,kind,builtin) VALUES(?,?,1)", DEFAULT_CATEGORIES)
            # "loan" became "liability", Firefly III's own name (its loan/debt/mortgage type stays in subtype)
            c.execute("UPDATE accounts SET kind='liability', subtype=coalesce(subtype, 'loan') WHERE kind='loan'")
            c.execute("UPDATE shared_in SET acct_kind='liability' WHERE acct_kind='loan'")
            c.execute("UPDATE OR IGNORE settings SET key='nw_without_liabilities' WHERE key='nw_without_loans'")

    @contextmanager
    def tx(self):
        with self.lock:
            if self.closed:
                raise Closed()
            try:
                yield self.conn
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise

    def all(self, sql, args=()):
        with self.lock:
            if self.closed:
                raise Closed()
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def one(self, sql, args=()):
        rows = self.all(sql, args)
        return rows[0] if rows else None
