import sqlite3
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
import pandas as pd
import re
from datetime import date as _date
import calendar
from decimal import Decimal, ROUND_HALF_UP
from daftarche.style import TAB20_COLORS

TRANSFER_MATCHED = "matched"
TRANSFER_UNMATCHED = "unmatched"
TRANSFER_LOAN = "loan"  # a Transfer › Loans row: money lent, borrowed or paid back; never matched

UNCATEGORIZED_CAT = "Uncategorized"
UNCATEGORIZED_SUB = "Uncategorized"

CAT_INTERNAL_TRANSFER = "Internal Transfer"
CAT_EXTERNAL_TRANSFER = "External Transfer"
CAT_LOANS = "Loans"  # under Transfer; the person is the merchant
SUB_MATCHED = "✅ Matched"
SUB_UNMATCHED = "⚠️ Unmatched"


LOGO_PREFIX = "logo:"
"""A category's icon that is a merchant's logo: "logo:" and the merchant's name."""
PICTURE_PREFIX = "pic:"
"""A category's icon that is a picture of its own (no merchant's): "pic:" and its id in category_pictures."""


def clean_icon(text):
    """One emoji from ``text`` ("" for none). Raises ValueError for anything else (letters,
    digits, several emoji): an icon is drawn in a small square beside a name."""
    if (text or "").startswith(LOGO_PREFIX):  # a merchant's logo (Manage › Merchants › Logo…)
        name = " ".join(text[len(LOGO_PREFIX):].split())
        if not name:
            raise ValueError("Which merchant's logo?")
        return LOGO_PREFIX + name
    if (text or "").startswith(PICTURE_PREFIX):  # a picture added in the icon window
        number = text[len(PICTURE_PREFIX):].strip()
        if not number.isdigit():
            raise ValueError("Which picture?")
        return PICTURE_PREFIX + number
    text = "".join((text or "").split())
    if not text:
        return ""
    joiners = {0x200D, 0xFE0E, 0xFE0F, 0x20E3}
    end = 1
    while end < len(text):
        cp = ord(text[end])
        if (cp in joiners or 0x1F3FB <= cp <= 0x1F3FF or 0xE0020 <= cp <= 0xE007F
                or ord(text[end - 1]) == 0x200D
                or (0x1F1E6 <= cp <= 0x1F1FF and end == 1 and 0x1F1E6 <= ord(text[0]) <= 0x1F1FF)):
            end += 1  # part of the same emoji: a skin tone, a flag's second letter, a joined one
        else:
            break
    if end < len(text) or any(ch.isalnum() for ch in text if ord(ch) < 0x2000):
        raise ValueError("An icon is one emoji (no letters or numbers).")
    return text


def round2(value):
    """Round to 2 decimal places using standard rounding (0.5 rounds up)."""
    return float(Decimal(str(value)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))


MONTHS_ORDER = [
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December"
]
MONTH_NUM = {m: i + 1 for i, m in enumerate(MONTHS_ORDER)}


def _norm_text(text):
    """A rule's text as matching sees it: spaces and letter case aside (lower(), as re.IGNORECASE
    compares: casefold would make "straße" the same as "STRASSE")."""
    return " ".join((text or "").split()).lower()


def rule_rank(match_length, account_ids, rule_id):
    """How lookup_mapping ranks the rules that match: the most matched text, then a rule for
    fewer accounts (one for all accounts last), then the newest."""
    return (match_length, bool(account_ids), -len(account_ids), rule_id)


def rule_match_length(value, pattern):
    """How much of a rule pattern matches ``value``: the total length of its ``|``-separated
    terms when every term appears as whole words (case-insensitive), 0 for an empty pattern
    (matches anything), None when it does not match."""
    if not pattern or not pattern.strip():
        return 0
    terms = [t.strip() for t in pattern.split("|") if t.strip()]
    for term in terms:
        words = r"\s+".join(re.escape(w) for w in term.split())
        if not re.search(rf"(?<!\w){words}(?!\w)", value or "", re.IGNORECASE):
            return None
    return sum(len(" ".join(t.split())) for t in terms)


def _ymd_to_date_str(year, month, day):
    """Convert year (int), month (name str), day (int) -> 'YYYY-MM-DD'."""
    mn = MONTH_NUM.get(month, 1)
    return f"{int(year):04d}-{mn:02d}-{int(day):02d}"


def _date_str_to_parts(date_str):
    """Convert 'YYYY-MM-DD' -> (year int, month_name str, day int)."""
    if not date_str:
        return None, None, None
    try:
        d = _date.fromisoformat(date_str)
        return d.year, MONTHS_ORDER[d.month - 1], d.day
    except Exception:
        return None, None, None


SCHEMA_VERSION = 10  # 2: note; 3: merchant; 4: split transactions; 5: loans; 6: category and sub-category icons;
#                    7: a rule for several accounts (table rule_accounts); 8: merchants' logos (merchant_logos);
#                    9: merchants that are people (merchant_people), categories' own pictures (category_pictures);
#                    10: a split transaction's parts have tags of their own (split_tags)
"""Database layout version, stored in the file (PRAGMA user_version). Raise it whenever
_migrate learns something new, so an older Daftarche refuses a database it cannot read."""


class NewerDatabaseError(ValueError):
    """The database was written by a newer Daftarche."""


def atomic(method):
    """Run a Database method as one transaction: all its writes are kept, or none."""
    @wraps(method)
    def wrapper(self, *args, **kwargs):
        with self.transaction():
            return method(self, *args, **kwargs)
    return wrapper


class Database:
    def __init__(self, path):
        self.path = path
        self._tx_depth = 0
        self._data_version = 0  # goes up with every committed change; keys self._cache
        self._cache = {}
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            self.conn.close()
            raise NewerDatabaseError(
                f"This database was saved by a newer version of Daftarche (layout {version}; this "
                f"version knows up to {SCHEMA_VERSION}). Update Daftarche to open it.")
        if 0 < version < SCHEMA_VERSION:
            self._copy_before_upgrade(version)
        self.conn.execute("PRAGMA foreign_keys = ON")
        self._create_tables()
        self._migrate()
        self.conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def _copy_before_upgrade(self, version):
        """A copy of the file as it was before a newer layout is written into it (an older
        Daftarche cannot open the upgraded one; the start-up backup is made after this): in the
        backups folder for the app's own database, else beside the file."""
        if str(self.path) == ":memory:":
            return
        from daftarche.paths import BACKUP_DIR
        path = Path(self.path)
        folder = BACKUP_DIR if path.resolve().parent == BACKUP_DIR.resolve().parent else path.parent
        target = folder / f"{path.stem}-before-layout-{SCHEMA_VERSION}.db"
        if target.exists():
            return
        folder.mkdir(parents=True, exist_ok=True)
        copy = sqlite3.connect(target)
        try:
            self.conn.backup(copy)
        finally:
            copy.close()

    @contextmanager
    def transaction(self):
        """Group writes: committed together at the end, rolled back together on any error.

        Nested uses (an @atomic method called inside another, or inside an import) join the
        outer transaction, so nothing is committed until the outermost one finishes.
        """
        self._tx_depth += 1
        try:
            yield
        except BaseException:
            self._tx_depth -= 1
            if self._tx_depth == 0:
                self.conn.rollback()
                self._data_version += 1  # nothing cached from inside it is kept
            raise
        self._tx_depth -= 1
        if self._tx_depth == 0:
            self.conn.commit()
            self._data_version += 1

    # ── Schema ────────────────────────────────────────────────────
    def _create_tables(self):
        self.conn.executescript("""
                                CREATE TABLE IF NOT EXISTS types
                                (
                                    id
                                    INTEGER
                                    PRIMARY
                                    KEY
                                    AUTOINCREMENT,
                                    name
                                    TEXT
                                    UNIQUE
                                    NOT
                                    NULL
                                );

                                CREATE TABLE IF NOT EXISTS categories
                                (
                                    id
                                    INTEGER
                                    PRIMARY
                                    KEY
                                    AUTOINCREMENT,
                                    name
                                    TEXT
                                    NOT
                                    NULL,
                                    type_id
                                    INTEGER
                                    REFERENCES
                                    types
                                (
                                    id
                                ),
                                    UNIQUE
                                (
                                    name,
                                    type_id
                                )
                                    );

                                CREATE TABLE IF NOT EXISTS subcategories
                                (
                                    id
                                    INTEGER
                                    PRIMARY
                                    KEY
                                    AUTOINCREMENT,
                                    name
                                    TEXT
                                    NOT
                                    NULL,
                                    category_id
                                    INTEGER
                                    NOT
                                    NULL
                                    REFERENCES
                                    categories
                                (
                                    id
                                ) ON DELETE CASCADE,
                                    UNIQUE
                                (
                                    name,
                                    category_id
                                )
                                    );

                                CREATE TABLE IF NOT EXISTS accounts
                                (
                                    id
                                    INTEGER
                                    PRIMARY
                                    KEY
                                    AUTOINCREMENT,
                                    name
                                    TEXT
                                    UNIQUE
                                    NOT
                                    NULL,
                                    color
                                    TEXT
                                    DEFAULT
                                    '#7c6af7',
                                    active
                                    INTEGER
                                    DEFAULT
                                    1,
                                    visible
                                    INTEGER
                                    DEFAULT
                                    1,
                                    show_in_accounts
                                    INTEGER
                                    DEFAULT
                                    1
                                );

                                CREATE TABLE IF NOT EXISTS transactions
                                (
                                    id
                                    INTEGER
                                    PRIMARY
                                    KEY
                                    AUTOINCREMENT,
                                    date
                                    TEXT
                                    NOT
                                    NULL,
                                    type_id
                                    INTEGER
                                    REFERENCES
                                    types
                                (
                                    id
                                ),
                                    account_id INTEGER REFERENCES accounts
                                (
                                    id
                                ),
                                    to_account_id INTEGER REFERENCES accounts
                                (
                                    id
                                ),
                                    amount REAL NOT NULL,
                                    subcategory_id INTEGER REFERENCES subcategories
                                (
                                    id
                                ),
                                    category_id INTEGER REFERENCES categories
                                (
                                    id
                                ),
                                    name TEXT,
                                    memorandum TEXT,
                                    description TEXT,
                                    fitid TEXT,
                                    transfer_status TEXT DEFAULT NULL,
                                    created_at TEXT DEFAULT
                                (
                                    datetime
                                (
                                    'now'
                                ))
                                    );

                                CREATE TABLE IF NOT EXISTS import_mappings
                                (
                                    id
                                    INTEGER
                                    PRIMARY
                                    KEY
                                    AUTOINCREMENT,
                                    type_id
                                    INTEGER
                                    REFERENCES
                                    types
                                (
                                    id
                                ),
                                    account_id INTEGER REFERENCES accounts
                                (
                                    id
                                ),
                                    name TEXT,
                                    memorandum TEXT,
                                    subcategory_id INTEGER REFERENCES subcategories
                                (
                                    id
                                ) ON DELETE CASCADE,
                                    category_id INTEGER REFERENCES categories
                                (
                                    id
                                ),
                                    UNIQUE
                                (
                                    type_id,
                                    account_id,
                                    name,
                                    memorandum
                                )
                                    );

                                CREATE TABLE IF NOT EXISTS account_ids
                                (
                                    id
                                    INTEGER
                                    PRIMARY
                                    KEY
                                    AUTOINCREMENT,
                                    acctid
                                    TEXT
                                    UNIQUE
                                    NOT
                                    NULL,
                                    accttype
                                    TEXT,
                                    bankid
                                    TEXT,
                                    account_id
                                    INTEGER
                                    REFERENCES
                                    accounts
                                (
                                    id
                                )
                                    );

                                CREATE INDEX IF NOT EXISTS idx_tx_type ON transactions(type_id);
                                CREATE INDEX IF NOT EXISTS idx_tx_category ON transactions(category_id);
                                CREATE INDEX IF NOT EXISTS idx_tx_account ON transactions(account_id);
                                CREATE INDEX IF NOT EXISTS idx_tx_status ON transactions(transfer_status);

                                CREATE TABLE IF NOT EXISTS tags
                                (
                                    id   INTEGER PRIMARY KEY AUTOINCREMENT,
                                    name TEXT UNIQUE NOT NULL
                                );

                                CREATE TABLE IF NOT EXISTS transaction_tags
                                (
                                    transaction_id INTEGER NOT NULL REFERENCES transactions (id) ON DELETE CASCADE,
                                    tag_id         INTEGER NOT NULL REFERENCES tags (id) ON DELETE CASCADE,
                                    PRIMARY KEY (transaction_id, tag_id)
                                );

                                CREATE INDEX IF NOT EXISTS idx_tx_tags_tx  ON transaction_tags(transaction_id);
                                CREATE INDEX IF NOT EXISTS idx_tx_tags_tag ON transaction_tags(tag_id);

                                CREATE TABLE IF NOT EXISTS transaction_splits
                                (
                                    id             INTEGER PRIMARY KEY AUTOINCREMENT,
                                    transaction_id INTEGER NOT NULL REFERENCES transactions (id) ON DELETE CASCADE,
                                    category_id    INTEGER REFERENCES categories (id),
                                    subcategory_id INTEGER REFERENCES subcategories (id),
                                    amount         REAL NOT NULL,
                                    note           TEXT,
                                    position       INTEGER NOT NULL DEFAULT 0
                                );
                                CREATE INDEX IF NOT EXISTS idx_splits_tx ON transaction_splits(transaction_id);
                                CREATE INDEX IF NOT EXISTS idx_splits_cat ON transaction_splits(category_id);
                                CREATE INDEX IF NOT EXISTS idx_splits_sub ON transaction_splits(subcategory_id);

                                CREATE TABLE IF NOT EXISTS loans
                                (
                                    merchant    TEXT PRIMARY KEY COLLATE NOCASE,
                                    opening     REAL NOT NULL DEFAULT 0,
                                    written_off REAL NOT NULL DEFAULT 0,
                                    note        TEXT
                                );
                                """)
        self.conn.commit()

    def _migrate(self):
        """Seed default types/categories; handle schema upgrades for existing DBs."""
        c = self.conn

        if not c.execute("SELECT 1 FROM types LIMIT 1").fetchone():
            for t in ["Income", "Expense", "Transfer"]:
                c.execute("INSERT OR IGNORE INTO types(name) VALUES(?)", (t,))
            c.commit()

        def add_col_if_missing(table, col, typedef):
            cols = [r[1] for r in c.execute(f"PRAGMA table_info({table})").fetchall()]
            if col not in cols:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typedef}")

        # Migrate old year/month/day/weekday columns to single date column
        tx_cols = [r[1] for r in c.execute("PRAGMA table_info(transactions)").fetchall()]
        if "year" in tx_cols and "date" not in tx_cols:
            # Add date column
            c.execute("ALTER TABLE transactions ADD COLUMN date TEXT")
            # Populate from existing y/m/d
            month_case = " ".join(f"WHEN '{m}' THEN {i}" for i, m in enumerate(MONTHS_ORDER, 1))
            c.execute(f"""
                UPDATE transactions
                SET date = printf('%04d-%02d-%02d',
                    year,
                    CASE month {month_case} ELSE 1 END,
                    day)
            """)
            c.commit()
            # Remove old columns via table rebuild
            c.executescript("""
                            CREATE TABLE transactions_new
                            (
                                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                                date            TEXT NOT NULL DEFAULT '2026-01-01',
                                type_id         INTEGER REFERENCES types (id),
                                account_id      INTEGER REFERENCES accounts (id),
                                to_account_id   INTEGER REFERENCES accounts (id),
                                amount          REAL NOT NULL DEFAULT 0,
                                subcategory_id  INTEGER REFERENCES subcategories (id),
                                category_id     INTEGER REFERENCES categories (id),
                                name            TEXT,
                                memorandum      TEXT,
                                description     TEXT,
                                fitid           TEXT,
                                transfer_status TEXT          DEFAULT NULL,
                                created_at      TEXT          DEFAULT (datetime('now'))
                            );
                            INSERT INTO transactions_new
                            (id, date, type_id, account_id, to_account_id, amount,
                             subcategory_id, category_id, name, memorandum, description,
                             fitid, transfer_status, created_at)
                            SELECT id, date, type_id, account_id, to_account_id, amount, subcategory_id, category_id, name, memorandum, description, fitid, transfer_status, created_at
                            FROM transactions;
                            DROP TABLE transactions;
                            ALTER TABLE transactions_new RENAME TO transactions;
                            CREATE INDEX IF NOT EXISTS idx_tx_date ON transactions(date);
                            CREATE INDEX IF NOT EXISTS idx_tx_type ON transactions(type_id);
                            CREATE INDEX IF NOT EXISTS idx_tx_category ON transactions(category_id);
                            CREATE INDEX IF NOT EXISTS idx_tx_account ON transactions(account_id);
                            CREATE INDEX IF NOT EXISTS idx_tx_status ON transactions(transfer_status);
                            """)
            c.commit()
        elif "date" not in tx_cols:
            add_col_if_missing("transactions", "date", "TEXT NOT NULL DEFAULT '2026-01-01'")
        add_col_if_missing("transactions", "note", "TEXT")  # your own words: what it was (layout 2)
        add_col_if_missing("transactions", "merchant", "TEXT")  # the shop or person (layout 3)
        add_col_if_missing("import_mappings", "merchant", "TEXT")  # what a rule sets as merchant (layout 3)

        # Ensure date index exists (safe to run every time)
        c.execute("CREATE INDEX IF NOT EXISTS idx_tx_date ON transactions(date)")
        c.commit()

        add_col_if_missing("transactions", "to_account_id", "INTEGER REFERENCES accounts(id)")
        add_col_if_missing("transactions", "description", "TEXT")
        add_col_if_missing("transactions", "type_id", "INTEGER REFERENCES types(id)")
        add_col_if_missing("transactions", "transfer_status", "TEXT DEFAULT NULL")
        add_col_if_missing("transactions", "name", "TEXT")
        add_col_if_missing("transactions", "memorandum", "TEXT")
        add_col_if_missing("transactions", "fitid", "TEXT")
        add_col_if_missing("accounts", "color", "TEXT DEFAULT '#7c6af7'")
        add_col_if_missing("accounts", "active", "INTEGER DEFAULT 1")
        add_col_if_missing("accounts", "visible", "INTEGER DEFAULT 1")
        add_col_if_missing("accounts", "show_in_accounts", "INTEGER DEFAULT 1")

        existing_cols = [r[1] for r in c.execute("PRAGMA table_info(import_mappings)").fetchall()]
        needs_rebuild = "keyword" in existing_cols or "name" not in existing_cols
        if needs_rebuild:
            c.executescript("""
                            CREATE TABLE IF NOT EXISTS import_mappings_new
                            (
                                id
                                INTEGER
                                PRIMARY
                                KEY
                                AUTOINCREMENT,
                                type_id
                                INTEGER
                                REFERENCES
                                types
                            (
                                id
                            ),
                                account_id INTEGER REFERENCES accounts
                            (
                                id
                            ),
                                name TEXT,
                                memorandum TEXT,
                                subcategory_id INTEGER REFERENCES subcategories
                            (
                                id
                            ) ON DELETE CASCADE,
                                category_id INTEGER REFERENCES categories
                            (
                                id
                            ),
                                UNIQUE
                            (
                                type_id,
                                account_id,
                                name,
                                memorandum
                            )
                                );
                            DROP TABLE IF EXISTS import_mappings;
                            ALTER TABLE import_mappings_new RENAME TO import_mappings;
                            """)

        # Migrate categories to UNIQUE(name, type_id) if still using old UNIQUE(name)
        # Check by trying to detect the old single-column unique index
        cat_index_info = c.execute("PRAGMA index_list(categories)").fetchall()
        needs_cat_rebuild = False
        for idx_row in cat_index_info:
            if idx_row[2]:  # unique index
                cols = c.execute(f"PRAGMA index_info('{idx_row[1]}')").fetchall()
                if len(cols) == 1 and cols[0][2] == "name":
                    needs_cat_rebuild = True
                    break
        if needs_cat_rebuild:
            c.execute("PRAGMA foreign_keys = OFF")
            c.execute("DROP TABLE IF EXISTS categories_new")
            c.execute("""
                      CREATE TABLE categories_new
                      (
                          id      INTEGER PRIMARY KEY AUTOINCREMENT,
                          name    TEXT NOT NULL,
                          type_id INTEGER REFERENCES types (id),
                          UNIQUE (name, type_id)
                      )
                      """)
            c.execute("""
                      INSERT INTO categories_new (id, name, type_id)
                      SELECT id, name, type_id
                      FROM categories
                      """)
            c.execute("DROP TABLE categories")
            c.execute("ALTER TABLE categories_new RENAME TO categories")
            c.commit()
            c.execute("PRAGMA foreign_keys = ON")

        add_col_if_missing("categories", "icon", "TEXT")  # an emoji shown before the name (layout 6)
        add_col_if_missing("subcategories", "icon", "TEXT")  # its own (layout 6)

        # Tags tables — ensure indices exist for older DBs
        c.execute("CREATE INDEX IF NOT EXISTS idx_tx_tags_tx  ON transaction_tags(transaction_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_tx_tags_tag ON transaction_tags(tag_id)")
        for column in ("to_account_id", "subcategory_id", "fitid", "merchant"):
            c.execute(f"CREATE INDEX IF NOT EXISTS idx_tx_{column} ON transactions({column})")

        # what totals and charts read: a transaction, or each part of a split one in its own category.
        # A future migration that rebuilds `transactions` must DROP VIEW tx_lines and turn foreign
        # keys off first: dropping the table would delete every part (ON DELETE CASCADE).
        c.executescript("""
            DROP VIEW IF EXISTS tx_lines;
            CREATE VIEW tx_lines AS
                SELECT t.id, t.date, t.type_id, t.account_id, t.to_account_id, t.amount, t.category_id,
                       t.subcategory_id, t.merchant, t.note, t.name, t.memorandum, t.transfer_status,
                       t.description, t.fitid, 0 AS part
                FROM transactions t
                WHERE NOT EXISTS (SELECT 1 FROM transaction_splits sp WHERE sp.transaction_id = t.id)
                UNION ALL
                SELECT t.id, t.date, t.type_id, t.account_id, t.to_account_id, sp.amount, sp.category_id,
                       sp.subcategory_id, t.merchant, COALESCE(sp.note, t.note), t.name, t.memorandum,
                       t.transfer_status, t.description, t.fitid, sp.id
                FROM transaction_splits sp JOIN transactions t ON t.id = sp.transaction_id;
        """)
        # a Transfer › Loans row is always a loan (kept out of matching); one moved out of Loans
        # is an ordinary transfer again. Triggers, so every way of changing a category obeys it.
        is_transfer = "((SELECT name FROM types WHERE id = NEW.type_id) LIKE '%Transfer%')"
        is_loans = (f"(SELECT 1 FROM categories c JOIN types ty ON ty.id = c.type_id WHERE c.id = NEW.category_id "
                    f"AND c.name = '{CAT_LOANS}' AND ty.name LIKE '%Transfer%' AND {is_transfer})")
        body = f"""
            BEGIN
                UPDATE transactions SET transfer_status = CASE
                    WHEN {is_loans} IS NOT NULL THEN '{TRANSFER_LOAN}'
                    WHEN NEW.transfer_status = '{TRANSFER_LOAN}' THEN
                        CASE WHEN NOT {is_transfer} THEN NULL
                             WHEN NEW.account_id IS NOT NULL AND NEW.to_account_id IS NOT NULL THEN '{TRANSFER_MATCHED}'
                             ELSE '{TRANSFER_UNMATCHED}' END
                    ELSE NEW.transfer_status END
                WHERE id = NEW.id;
            END;"""
        c.executescript(f"""
            DROP TRIGGER IF EXISTS trg_loan_status_ins;
            DROP TRIGGER IF EXISTS trg_loan_status_upd;
            CREATE TRIGGER trg_loan_status_ins AFTER INSERT ON transactions {body}
            CREATE TRIGGER trg_loan_status_upd
                AFTER UPDATE OF category_id, type_id, transfer_status, account_id, to_account_id
                ON transactions {body}
        """)
        # rows already in a Transfer › Loans category before the triggers (an older database)
        c.execute(f"""UPDATE transactions SET transfer_status = '{TRANSFER_LOAN}'
                      WHERE IFNULL(transfer_status, '') <> '{TRANSFER_LOAN}'
                        AND type_id IN (SELECT id FROM types WHERE name LIKE '%Transfer%')
                        AND category_id IN (SELECT c.id FROM categories c JOIN types ty ON ty.id = c.type_id
                                            WHERE c.name = '{CAT_LOANS}' AND ty.name LIKE '%Transfer%')""")
        self._move_rule_accounts()
        c.execute("""CREATE TABLE IF NOT EXISTS merchant_logos (
                         merchant TEXT PRIMARY KEY COLLATE NOCASE,
                         image    BLOB NOT NULL,
                         source   TEXT)""")  # layout 8: a PNG of at most 128 px, and where it came from
        c.execute("""CREATE TABLE IF NOT EXISTS merchant_people (
                         merchant TEXT PRIMARY KEY COLLATE NOCASE)""")  # layout 9: 👤 instead of a logo
        c.execute("""CREATE TABLE IF NOT EXISTS category_pictures (
                         id    INTEGER PRIMARY KEY,
                         name  TEXT,
                         image BLOB NOT NULL)""")  # layout 9: a category's icon that is no merchant's logo
        c.execute("""CREATE TABLE IF NOT EXISTS split_tags (
                         split_id INTEGER NOT NULL REFERENCES transaction_splits (id) ON DELETE CASCADE,
                         tag_id   INTEGER NOT NULL REFERENCES tags (id) ON DELETE CASCADE,
                         PRIMARY KEY (split_id, tag_id))""")  # layout 10: a part's own tags
        c.execute("CREATE INDEX IF NOT EXISTS idx_split_tags_tag ON split_tags(tag_id)")
        self._dedupe_rules()
        c.commit()
        self._seed_uncategorized()
        self._seed_transfer_categories()
        self._seed_loans()
        c.commit()

    def _move_rule_accounts(self):
        """Layout 7: a rule's accounts are in rule_accounts (none: all accounts), so one rule can
        be for several. The old column import_mappings.account_id is left empty. Rules that were
        the same but for their account become one rule for all their accounts."""
        c = self.conn
        c.execute("""CREATE TABLE IF NOT EXISTS rule_accounts (
                         rule_id    INTEGER NOT NULL REFERENCES import_mappings (id) ON DELETE CASCADE,
                         account_id INTEGER NOT NULL REFERENCES accounts (id) ON DELETE CASCADE,
                         PRIMARY KEY (rule_id, account_id))""")
        c.execute("DROP INDEX IF EXISTS ux_mapping_key")  # had the account in it: _same_rule decides now
        moved = c.execute("SELECT COUNT(*) FROM import_mappings WHERE account_id IS NOT NULL").fetchone()[0]
        if not moved:
            return
        # a rule for an account that is gone never matched: it must not become one for all accounts
        c.execute("DELETE FROM import_mappings WHERE account_id IS NOT NULL "
                  "AND account_id NOT IN (SELECT id FROM accounts)")
        c.execute("""INSERT OR IGNORE INTO rule_accounts (rule_id, account_id)
                     SELECT id, account_id FROM import_mappings WHERE account_id IS NOT NULL""")
        c.execute("UPDATE import_mappings SET account_id = NULL WHERE account_id IS NOT NULL")
        sets = self._rule_account_sets()
        rows = c.execute("SELECT id, type_id, name, memorandum, merchant, category_id, subcategory_id "
                         "FROM import_mappings").fetchall()
        specific = {}  # (type, account) → its rules for one account: all of them, before joining
        groups = {}
        for r in rows:
            if r["id"] in sets:  # a rule for all accounts stays its own
                for account in sets[r["id"]]:
                    specific.setdefault((r["type_id"], account), set()).add(r["id"])
                key = (r["type_id"], _norm_text(r["name"]), _norm_text(r["memorandum"]),
                       (r["merchant"] or "").strip(), r["category_id"], r["subcategory_id"])
                groups.setdefault(key, []).append(r["id"])
        for key, ids in groups.items():
            members = set(ids)
            # joined, it would rank below a rule for one of its accounts that it tied with before:
            # only when it is the one account rule there, the import gives what it gave
            if len(ids) < 2 or any(specific.get((key[0], a), set()) - members
                                   for i in ids for a in sets[i]):
                continue
            keep = max(ids)
            for rule_id in ids:
                if rule_id != keep:
                    c.execute("INSERT OR IGNORE INTO rule_accounts (rule_id, account_id) "
                              "SELECT ?, account_id FROM rule_accounts WHERE rule_id = ?", (keep, rule_id))
                    c.execute("DELETE FROM rule_accounts WHERE rule_id = ?", (rule_id,))
                    c.execute("DELETE FROM import_mappings WHERE id = ?", (rule_id,))

    def _dedupe_rules(self):
        """One rule per (type, accounts, name, memo; letter case and spaces aside): saving a rule
        again used to add a copy. Keep the newest (the one meant last, and the one that wins)."""
        c = self.conn
        c.execute("UPDATE import_mappings SET name=NULL WHERE TRIM(name)=''")
        c.execute("UPDATE import_mappings SET memorandum=NULL WHERE TRIM(memorandum)=''")
        sets = self._rule_account_sets()
        seen = set()
        for r in c.execute("SELECT id, type_id, name, memorandum FROM import_mappings ORDER BY id DESC").fetchall():
            # matched alike (letter case and spaces aside): the older one never won
            key = (r["type_id"], _norm_text(r["name"]), _norm_text(r["memorandum"]), sets.get(r["id"], frozenset()))
            if key in seen:
                c.execute("DELETE FROM rule_accounts WHERE rule_id = ?", (r["id"],))
                c.execute("DELETE FROM import_mappings WHERE id = ?", (r["id"],))
            seen.add(key)

    def _rule_account_sets(self):
        """{rule id: frozenset of its account ids}; a rule for all accounts is not in it."""
        sets = {}
        for rule_id, account_id in self.conn.execute("SELECT rule_id, account_id FROM rule_accounts"):
            sets.setdefault(rule_id, set()).add(account_id)
        return {k: frozenset(v) for k, v in sets.items()}

    def account_id_set(self, accounts):
        """Account names (one name, a list, or None/empty for all) → frozenset of their ids.
        A name that is no account is left out."""
        if not accounts:
            return frozenset()
        if isinstance(accounts, str):
            accounts = [accounts]
        ids = set()
        for name in accounts:
            acc = self.get_account_by_name(name) if name else None
            if acc:
                ids.add(acc["id"])
        return frozenset(ids)

    def _rule_accounts_named(self, rule_ids):
        """{rule id: [account names, A to Z]} for these rules (a rule for all: [])."""
        out = {i: [] for i in rule_ids}
        for r in self.conn.execute("SELECT ra.rule_id, a.name FROM rule_accounts ra JOIN accounts a "
                                   "ON a.id = ra.account_id ORDER BY a.name COLLATE NOCASE"):
            if r["rule_id"] in out:
                out[r["rule_id"]].append(r["name"])
        return out

    def _set_rule_accounts(self, rule_id, account_ids):
        self.conn.execute("DELETE FROM rule_accounts WHERE rule_id = ?", (rule_id,))
        self.conn.executemany("INSERT INTO rule_accounts (rule_id, account_id) VALUES (?, ?)",
                              [(rule_id, a) for a in sorted(account_ids)])

    def _seed_transfer_categories(self):
        for cat_name in [CAT_INTERNAL_TRANSFER, CAT_EXTERNAL_TRANSFER]:
            if not self.get_category_by_name(cat_name):
                self.add_category(cat_name, "Transfer")
            cat = self.get_category_by_name(cat_name)
            if cat:
                for sub_name in [SUB_MATCHED, SUB_UNMATCHED]:
                    if not self.get_subcategory_by_name(sub_name, cat["id"]):
                        self.add_subcategory(sub_name, cat["id"])

    def _seed_loans(self):
        if self.get_type_id("Transfer") is None:
            return
        cat = self.loans_category()
        if cat is None:
            self.add_category(CAT_LOANS, "Transfer")
            cat = self.loans_category()
        self.uncategorized_subcategory(cat["id"])

    def loans_category(self):
        """The Transfer › Loans category (None if it is missing)."""
        return self.conn.execute(
            """SELECT c.* FROM categories c JOIN types ty ON ty.id = c.type_id
               WHERE c.name = ? AND ty.name LIKE '%Transfer%' ORDER BY c.id LIMIT 1""", (CAT_LOANS,)).fetchone()

    def _seed_uncategorized(self):
        if not self.get_category_by_name(UNCATEGORIZED_CAT):
            self.add_category(UNCATEGORIZED_CAT, None)
        cat = self.get_category_by_name(UNCATEGORIZED_CAT)
        if cat and not self.get_subcategory_by_name(UNCATEGORIZED_SUB, cat["id"]):
            self.add_subcategory(UNCATEGORIZED_SUB, cat["id"])

    def get_uncategorized_ids(self):
        cat = self.get_category_by_name(UNCATEGORIZED_CAT)
        if not cat:
            self._seed_uncategorized()
            cat = self.get_category_by_name(UNCATEGORIZED_CAT)
        sub = self.get_subcategory_by_name(UNCATEGORIZED_SUB, cat["id"])
        return cat["id"], sub["id"] if sub else None

    def get_transfer_cat_sub(self, description="", matched=False,
                             from_account="", to_account=""):
        BANK_KEYWORDS = ["CIBC", "TD", "RBC", "BMO", "SCOTIABANK", "TANGERINE",
                         "SIMPLII", "DESJARDINS", "NATIONAL", "HSBC", "ATB"]

        def _bank(name):
            name_upper = (name or "").upper()
            for kw in BANK_KEYWORDS:
                if kw in name_upper:
                    return kw
            return None

        def _person(name):
            return (name or "").split("-")[0].strip().upper()

        is_internal = False

        if "INTERNET TRANSFER" in (description or "").upper():
            is_internal = True

        if not is_internal and from_account and to_account:
            b1, b2 = _bank(from_account), _bank(to_account)
            p1, p2 = _person(from_account), _person(to_account)
            if b1 and b1 == b2 and p1 and p1 == p2:
                is_internal = True

        cat_name = CAT_INTERNAL_TRANSFER if is_internal else CAT_EXTERNAL_TRANSFER
        sub_name = SUB_MATCHED if matched else SUB_UNMATCHED

        cat = self.get_category_by_name(cat_name)
        if not cat:
            self._seed_transfer_categories()
            cat = self.get_category_by_name(cat_name)

        sub = self.get_subcategory_by_name(sub_name, cat["id"])
        if not sub:
            self.add_subcategory(sub_name, cat["id"])
            sub = self.get_subcategory_by_name(sub_name, cat["id"])

        return cat["id"], sub["id"] if sub else None

    # ── Types ─────────────────────────────────────────────────────
    def get_types(self):
        return self.conn.execute("SELECT * FROM types ORDER BY id").fetchall()

    def get_type_by_name(self, name):
        return self.conn.execute("SELECT * FROM types WHERE name=?", (name,)).fetchone()

    def get_type_id(self, name):
        row = self.get_type_by_name(name)
        return row["id"] if row else None

    @atomic
    def add_type(self, name):
        try:
            self.conn.execute("INSERT INTO types(name) VALUES(?)", (name,))
            return True
        except sqlite3.IntegrityError:
            return False

    @atomic
    def rename_type(self, old_name, new_name):
        """Raises ValueError when another type already has ``new_name``."""
        if self.get_type_by_name(new_name):
            raise ValueError(f"A type named '{new_name}' already exists.")
        self.conn.execute("UPDATE types SET name=? WHERE name=?", (new_name, old_name))

    @atomic
    def delete_type(self, name):
        """Raises ValueError while transactions, categories or rules still use the type."""
        type_id = self.get_type_id(name)
        uses = {
            ("transaction", "transactions"): self.get_transaction_count_for_type(type_id),
            ("category", "categories"): self.get_category_count_for_type(type_id),
            ("rule", "rules"): self.conn.execute("SELECT COUNT(*) FROM import_mappings WHERE type_id=?",
                                                 (type_id,)).fetchone()[0],
        }
        used = [f"{n} {one if n == 1 else many}" for (one, many), n in uses.items() if n]
        if used:
            raise ValueError(f"'{name}' is still used by {', '.join(used)}. "
                             "Move or delete them first.")
        self.conn.execute("DELETE FROM types WHERE name=?", (name,))

    # ── Categories ────────────────────────────────────────────────
    def get_categories(self, type_id=None):
        if type_id:
            return self.conn.execute(
                "SELECT c.*, t.name as type_name FROM categories c LEFT JOIN types t ON c.type_id=t.id WHERE c.type_id=? ORDER BY c.name",
                (type_id,)).fetchall()
        return self.conn.execute(
            "SELECT c.*, t.name as type_name FROM categories c LEFT JOIN types t ON c.type_id=t.id ORDER BY c.name"
        ).fetchall()

    def get_category_by_name(self, name, type_id=None, type_name=None):
        """The category ``name``. With ``type_id``: only that type's. With ``type_name``: that
        type's if there is one, else one without a type (Uncategorized), else any — the same
        name can exist under several types (e.g. "Other" under Income and under Expense)."""
        if type_id is not None:
            return self.conn.execute(
                "SELECT c.*, t.name as type_name FROM categories c LEFT JOIN types t ON c.type_id=t.id WHERE c.name=? AND c.type_id=?",
                (name, type_id)).fetchone()
        preferred = self.get_type_id(type_name) if type_name else None
        return self.conn.execute(
            "SELECT c.*, t.name as type_name FROM categories c LEFT JOIN types t ON c.type_id=t.id WHERE c.name=? "
            "ORDER BY (c.type_id IS ?) DESC, (c.type_id IS NULL) DESC, c.id LIMIT 1",
            (name, preferred)).fetchone()

    def get_category_by_id(self, id_):
        return self.conn.execute(
            "SELECT c.*, t.name as type_name FROM categories c LEFT JOIN types t ON c.type_id=t.id WHERE c.id=?",
            (id_,)).fetchone()

    @atomic
    def add_category(self, name, type_name=None):
        try:
            type_id = self.get_type_id(type_name) if type_name else None
            self.conn.execute("INSERT INTO categories(name, type_id) VALUES(?,?)", (name, type_id))
            return True
        except sqlite3.IntegrityError:
            return False  # already exists under same type

    @atomic
    def rename_category(self, cat_id, new_name):
        """Rename a category; when its type already has ``new_name``, merge into that one:
        transactions, sub-categories (same-named ones merged too) and rules all move."""
        old = self.get_category_by_id(cat_id)
        if not old:
            return
        target = self.get_category_by_name(new_name, old["type_id"]) if old["type_id"] is not None else \
            self.conn.execute("SELECT * FROM categories WHERE name=? AND type_id IS NULL", (new_name,)).fetchone()
        if not target or target["id"] == old["id"]:
            self.conn.execute("UPDATE categories SET name=? WHERE id=?", (new_name, old["id"]))
            return
        for sub in self.get_subcategories(old["id"]):
            twin = self.get_subcategory_by_name(sub["name"], target["id"])
            if twin:
                self._move_subcategory_contents(sub["id"], twin["id"], target["id"])
                self.conn.execute("DELETE FROM subcategories WHERE id=?", (sub["id"],))
            else:
                self.conn.execute("UPDATE subcategories SET category_id=? WHERE id=?", (target["id"], sub["id"]))
        self.conn.execute("UPDATE transactions SET category_id=? WHERE category_id=?", (target["id"], old["id"]))
        self.conn.execute("UPDATE transaction_splits SET category_id=? WHERE category_id=?", (target["id"], old["id"]))
        self.conn.execute("UPDATE import_mappings SET category_id=? WHERE category_id=?", (target["id"], old["id"]))
        self.conn.execute("UPDATE categories SET icon = COALESCE(icon, ?) WHERE id=?", (old["icon"], target["id"]))
        self.conn.execute("DELETE FROM categories WHERE id=?", (old["id"],))

    def _move_subcategory_contents(self, from_sub_id, to_sub_id, to_cat_id):
        """Transactions (and parts of split ones) and rules of one sub-category over to another;
        its icon too, when the other has none."""
        self.conn.execute("""UPDATE subcategories SET icon = COALESCE(icon, (SELECT icon FROM subcategories WHERE id=?))
                             WHERE id=?""", (from_sub_id, to_sub_id))
        self.conn.execute("UPDATE transactions SET subcategory_id=?, category_id=? WHERE subcategory_id=?",
                          (to_sub_id, to_cat_id, from_sub_id))
        self.conn.execute("UPDATE transaction_splits SET subcategory_id=?, category_id=? WHERE subcategory_id=?",
                          (to_sub_id, to_cat_id, from_sub_id))
        self.conn.execute("UPDATE import_mappings SET subcategory_id=?, category_id=? WHERE subcategory_id=?",
                          (to_sub_id, to_cat_id, from_sub_id))

    @atomic
    def delete_category(self, cat_id):
        uncat_cat_id, uncat_sub_id = self.get_uncategorized_ids()
        self.conn.execute("""
                          UPDATE transactions
                          SET category_id=?,
                              subcategory_id=?
                          WHERE category_id = ?
                          """, (uncat_cat_id, uncat_sub_id, cat_id))
        self.conn.execute("UPDATE transaction_splits SET category_id=?, subcategory_id=? WHERE category_id=?",
                          (uncat_cat_id, uncat_sub_id, cat_id))
        self.conn.execute("DELETE FROM import_mappings WHERE category_id=?", (cat_id,))
        self.conn.execute("DELETE FROM categories WHERE id=?", (cat_id,))

    # ── Subcategories ─────────────────────────────────────────────
    # ── Icons ─────────────────────────────────────────────────────
    @atomic
    def set_category_icon(self, category_id, icon):
        self.conn.execute("UPDATE categories SET icon=? WHERE id=?", (clean_icon(icon) or None, category_id))

    @atomic
    def set_subcategory_icon(self, subcategory_id, icon):
        """A sub-category's own icon; none (None or ""): none is shown (its category's is beside it)."""
        self.conn.execute("UPDATE subcategories SET icon=? WHERE id=?", (clean_icon(icon) or None, subcategory_id))

    def get_icons(self):
        """What to show before category names, kept until the next change:
        {"cat": {category id: icon}, "sub": {sub-category id: its own icon}, "sub_own": the same,
         "cat_name": {(type name, name): icon}, "sub_name": {(category id, name): own icon}}.
        Ids and names without an icon are left out. A sub-category shows only its own: its
        category's is beside it already (0.33.5; before, it showed its category's)."""
        cached = self._cache.get("icons")
        if cached and cached[0] == self._data_version:
            return cached[1]
        icons = {"cat": {}, "sub": {}, "sub_own": {}, "cat_name": {}, "sub_name": {}}
        for r in self.conn.execute("SELECT c.id, c.name, c.icon, t.name AS type_name FROM categories c "
                                   "LEFT JOIN types t ON t.id = c.type_id WHERE c.icon IS NOT NULL"):
            icons["cat"][r["id"]] = r["icon"]
            icons["cat_name"][(r["type_name"] or "", r["name"])] = r["icon"]
        for r in self.conn.execute("SELECT id, name, icon, category_id FROM subcategories WHERE icon IS NOT NULL"):
            icons["sub_own"][r["id"]] = icons["sub"][r["id"]] = r["icon"]
            icons["sub_name"][(r["category_id"], r["name"])] = r["icon"]
        self._cache["icons"] = (self._data_version, icons)
        return icons

    def category_icon(self, name, type_name=None):
        """The icon of the category ``name`` (of a type whose name contains ``type_name``), or ""."""
        for (t, n), icon in self.get_icons()["cat_name"].items():
            if n == name and (not type_name or type_name in t):
                return icon
        return ""

    def get_subcategories(self, category_id=None):
        if category_id:
            return self.conn.execute(
                "SELECT s.*, c.name as cat_name FROM subcategories s JOIN categories c ON s.category_id=c.id WHERE s.category_id=? ORDER BY s.name",
                (category_id,)).fetchall()
        return self.conn.execute(
            "SELECT s.*, c.name as cat_name FROM subcategories s JOIN categories c ON s.category_id=c.id ORDER BY c.name, s.name"
        ).fetchall()

    def get_subcategory_by_name(self, name, category_id):
        return self.conn.execute(
            "SELECT * FROM subcategories WHERE name=? AND category_id=?", (name, category_id)
        ).fetchone()

    def get_subcategory_by_id(self, id_):
        return self.conn.execute(
            "SELECT s.*, c.name as cat_name FROM subcategories s JOIN categories c ON s.category_id=c.id WHERE s.id=?",
            (id_,)).fetchone()

    @atomic
    def add_subcategory(self, name, category_id):
        try:
            self.conn.execute("INSERT INTO subcategories(name, category_id) VALUES(?,?)", (name, category_id))
            return True
        except sqlite3.IntegrityError:
            return False

    @atomic
    def rename_subcategory(self, subcat_id, new_name, new_category_id=None):
        old = self.get_subcategory_by_id(subcat_id)
        if not old:
            return
        target_cat_id = new_category_id if new_category_id else old["category_id"]
        existing = self.get_subcategory_by_name(new_name, target_cat_id)
        if existing and existing["id"] != subcat_id:
            self._move_subcategory_contents(subcat_id, existing["id"], target_cat_id)
            self.conn.execute("DELETE FROM subcategories WHERE id=?", (subcat_id,))
        else:
            self.conn.execute(
                "UPDATE subcategories SET name=?, category_id=? WHERE id=?",
                (new_name, target_cat_id, subcat_id))
            self.conn.execute("UPDATE transactions SET category_id=? WHERE subcategory_id=?",
                              (target_cat_id, subcat_id))
            self.conn.execute("UPDATE transaction_splits SET category_id=? WHERE subcategory_id=?",
                              (target_cat_id, subcat_id))
            self.conn.execute("UPDATE import_mappings SET category_id=? WHERE subcategory_id=?",
                              (target_cat_id, subcat_id))

    @atomic
    def reparent_subcategory(self, subcat_id, new_category_id):
        old = self.get_subcategory_by_id(subcat_id)
        if not old:
            return

        existing = self.get_subcategory_by_name(old["name"], new_category_id)

        if existing:
            self._move_subcategory_contents(subcat_id, existing["id"], new_category_id)
            self.conn.execute("DELETE FROM subcategories WHERE id=?", (subcat_id,))
        else:
            self.conn.execute(
                "UPDATE subcategories SET category_id=? WHERE id=?",
                (new_category_id, subcat_id))
            self.conn.execute(
                "UPDATE transactions SET category_id=? WHERE subcategory_id=?",
                (new_category_id, subcat_id))
            self.conn.execute(
                "UPDATE transaction_splits SET category_id=? WHERE subcategory_id=?",
                (new_category_id, subcat_id))
            self.conn.execute(
                "UPDATE import_mappings SET category_id=? WHERE subcategory_id=?",
                (new_category_id, subcat_id))


    @atomic
    def delete_subcategory(self, subcat_id):
        uncat_cat_id, uncat_sub_id = self.get_uncategorized_ids()
        self.conn.execute("""
                          UPDATE transactions
                          SET category_id=?,
                              subcategory_id=?
                          WHERE subcategory_id = ?
                          """, (uncat_cat_id, uncat_sub_id, subcat_id))
        self.conn.execute("UPDATE transaction_splits SET category_id=?, subcategory_id=? WHERE subcategory_id=?",
                          (uncat_cat_id, uncat_sub_id, subcat_id))
        self.conn.execute("DELETE FROM subcategories WHERE id=?", (subcat_id,))

    # ── Accounts ──────────────────────────────────────────────────
    def get_accounts(self, active_only=False, visible_only=False):
        q = "SELECT * FROM accounts"
        conds = []
        if active_only:  conds.append("active=1")
        if visible_only: conds.append("visible=1")
        if conds: q += " WHERE " + " AND ".join(conds)
        q += " ORDER BY name"
        return self.conn.execute(q).fetchall()

    def get_account_monthly_inout(self, account_id, type_filter, account_field="account_id"):
        q = f"""
            SELECT strftime('%Y', t.date) AS year,
                   strftime('%m', t.date) AS month_num,
                   SUM(t.amount) as total
            FROM transactions t
            LEFT JOIN types ty ON t.type_id = ty.id
            WHERE t.{account_field} = ?
              AND ty.name LIKE ?
            GROUP BY year, month_num
        """
        rows = self.conn.execute(q, (account_id, f"%{type_filter}%")).fetchall()
        result = {}
        for r in rows:
            y = int(r["year"])
            m = MONTHS_ORDER[int(r["month_num"]) - 1]
            result[(y, m)] = r["total"] or 0
        return result

    def get_account_monthly_transfer_net(self, account_id):
        """Transfer In minus Transfer Out per month for one account."""
        t_out = self.get_account_monthly_inout(account_id, "Transfer", "account_id")
        t_in = self.get_account_monthly_inout(account_id, "Transfer", "to_account_id")
        all_periods = set(t_out.keys()) | set(t_in.keys())
        return {
            p: round2(t_in.get(p, 0) - t_out.get(p, 0))
            for p in all_periods
        }

    def get_account_by_name(self, name):
        return self.conn.execute("SELECT * FROM accounts WHERE name=?", (name,)).fetchone()

    @atomic
    def get_or_create_account(self, name):
        row = self.conn.execute("SELECT id FROM accounts WHERE name=?", (name,)).fetchone()
        if row:
            return row["id"]
        cur = self.conn.execute("INSERT INTO accounts(name, color) VALUES(?,?)", (name, self.next_account_color()))
        return cur.lastrowid

    def next_account_color(self):
        """The colour a new account gets: the first of the palette no account has yet."""
        used = [r["color"] for r in self.conn.execute("SELECT color FROM accounts").fetchall()]
        return next((c for c in TAB20_COLORS if c not in used), TAB20_COLORS[0])

    @atomic
    def update_account(self, account_id, **kwargs):
        sets = ", ".join(f"{k}=?" for k in kwargs)
        self.conn.execute(f"UPDATE accounts SET {sets} WHERE id=?",
                          list(kwargs.values()) + [account_id])

    @atomic
    def rename_account(self, old_name, new_name):
        existing = self.get_account_by_name(new_name)
        old = self.get_account_by_name(old_name)
        if not old:
            return
        if existing and existing["id"] != old["id"]:
            new_id, old_id = existing["id"], old["id"]
            self.conn.execute("UPDATE transactions SET account_id=? WHERE account_id=?", (new_id, old_id))
            self.conn.execute("UPDATE transactions SET to_account_id=? WHERE to_account_id=?", (new_id, old_id))
            self.conn.execute("UPDATE account_ids SET account_id=? WHERE account_id=?", (new_id, old_id))
            self._move_rules_to_account(old_id, new_id)
            self.conn.execute("DELETE FROM accounts WHERE id=?", (old_id,))
        else:
            self.conn.execute("UPDATE accounts SET name=? WHERE name=?", (new_name, old_name))

    def _move_rules_to_account(self, old_id, new_id):
        """Merging accounts: the rules for ``old_id`` are for ``new_id`` from now on; where that
        makes one the same as a rule there is already, the one already there wins."""
        sets = self._rule_account_sets()
        # those already for new_id first: they are the ones already there, and win
        for rule_id, accounts in sorted(sets.items(), key=lambda kv: new_id not in kv[1]):
            if old_id not in accounts:
                continue
            row = self.conn.execute("SELECT type_id, name, memorandum FROM import_mappings WHERE id = ?",
                                    (rule_id,)).fetchone()
            now = (accounts - {old_id}) | {new_id}
            if self._same_rule(row["type_id"], now, row["name"], row["memorandum"], exclude=rule_id):
                self.conn.execute("DELETE FROM import_mappings WHERE id = ?", (rule_id,))
            else:
                self._set_rule_accounts(rule_id, now)

    @atomic
    def delete_account(self, account_id):
        self.conn.execute("UPDATE transactions SET account_id=NULL WHERE account_id=?", (account_id,))
        self.conn.execute("UPDATE transactions SET to_account_id=NULL WHERE to_account_id=?", (account_id,))
        for rule_id, accounts in self._rule_account_sets().items():
            if accounts == {account_id}:  # it was only for this account: no use without it
                self.conn.execute("DELETE FROM import_mappings WHERE id = ?", (rule_id,))
        self.conn.execute("DELETE FROM rule_accounts WHERE account_id = ?", (account_id,))
        self._dedupe_rules()
        self.conn.execute("DELETE FROM account_ids WHERE account_id=?", (account_id,))
        self.conn.execute("DELETE FROM accounts WHERE id=?", (account_id,))

    # ── Transactions ──────────────────────────────────────────────
    def get_transactions(self, filters=None):
        q = """
            SELECT t.id,
                   t.date,
                   ty.name  as type,
                   a.name   as account,
                   a.color  as account_color,
                   ta.name  as to_account,
                   ta.color as to_account_color,
                   t.amount,
                   s.name   as subcategory,
                   c.name   as category,
                   t.name,
                   t.memorandum,
                   t.note,
                   t.merchant,
                   t.description,
                   t.fitid,
                   t.transfer_status,
                   t.account_id,
                   t.to_account_id,
                   t.subcategory_id,
                   t.category_id,
                   t.type_id
            FROM transactions t
                     LEFT JOIN types ty ON t.type_id = ty.id
                     LEFT JOIN accounts a ON t.account_id = a.id
                     LEFT JOIN accounts ta ON t.to_account_id = ta.id
                     LEFT JOIN subcategories s ON t.subcategory_id = s.id
                     LEFT JOIN categories c ON t.category_id = c.id
            WHERE 1 = 1 \
            """
        params = []
        f = filters or {}

        if f.get("type"):
            q += " AND ty.name IN (" + ",".join("?" * len(f["type"])) + ")"
            params += f["type"]
        if f.get("account"):
            q += " AND (a.name IN (" + ",".join("?" * len(f["account"])) + ") OR ta.name IN (" + ",".join(
                "?" * len(f["account"])) + "))"
            params += f["account"]
            params += f["account"]
        line_where, line_params = self._line_filter(f)
        if line_where:  # a split transaction matches by a part with that category and sub-category
            q += f" AND t.id IN (SELECT l.id FROM tx_lines l {line_where})"
            params += line_params
        if f.get("merchant"):
            names = [m for m in f["merchant"] if m]
            conds = ["t.merchant IN (" + ",".join("?" * len(names)) + ")"] if names else []
            if len(names) < len(f["merchant"]):  # "": the rows with no merchant
                conds.append("TRIM(IFNULL(t.merchant, '')) = ''")
            q += " AND (" + " OR ".join(conds) + ")"
            params += names
        if f.get("ids") is not None:  # just these (e.g. those just imported)
            if not f["ids"]:
                return []
            q += " AND t.id IN (" + ",".join("?" * len(f["ids"])) + ")"
            params += list(f["ids"])
        if f.get("tags"):  # the transaction has the tag, or one of its parts has
            ph = ",".join("?" * len(f["tags"]))
            tag_id_rows = self.conn.execute(f"""
                SELECT tt.transaction_id
                FROM transaction_tags tt
                JOIN tags tg ON tg.id = tt.tag_id
                WHERE tg.name IN ({ph})
                UNION
                SELECT sp.transaction_id
                FROM split_tags st
                JOIN tags tg ON tg.id = st.tag_id
                JOIN transaction_splits sp ON sp.id = st.split_id
                WHERE tg.name IN ({ph})
            """, list(f["tags"]) * 2).fetchall()
            allowed_ids = [r[0] for r in tag_id_rows]
            if not allowed_ids:
                return []
            q += " AND t.id IN (" + ",".join("?" * len(allowed_ids)) + ")"
            params += allowed_ids
        if f.get("transfer_status") == "unmatched":
            q += " AND t.transfer_status = 'unmatched'"
        elif f.get("transfer_status") == "matched":
            q += " AND t.transfer_status = 'matched'"

        if f.get("from_day"):
            q += " AND t.date >= ?"
            params.append(f["from_day"])

        if f.get("to_day"):
            q += " AND t.date <= ?"
            params.append(f["to_day"])

        if f.get("search"):
            kw = f"%{f['search']}%"
            sf = f.get("search_fields") or {}
            # default: name + memo + category + subcategory if no fields specified
            if not any(sf.values()):
                sf = {"name": True, "memo": True, "category": True, "subcategory": True}
            field_clauses = []
            if sf.get("name"):
                field_clauses.append("t.name LIKE ?")
                params.append(kw)
            if sf.get("memo"):
                field_clauses.append("t.memorandum LIKE ?")
                params.append(kw)
            if sf.get("category"):
                field_clauses.append("(c.name LIKE ? OR t.id IN (SELECT sp.transaction_id FROM transaction_splits sp "
                                     "JOIN categories c3 ON c3.id = sp.category_id WHERE c3.name LIKE ?))")
                params += [kw, kw]
            if sf.get("subcategory"):
                field_clauses.append("(s.name LIKE ? OR t.id IN (SELECT sp.transaction_id FROM transaction_splits sp "
                                     "JOIN subcategories s3 ON s3.id = sp.subcategory_id WHERE s3.name LIKE ?))")
                params += [kw, kw]
            if sf.get("tags"):
                field_clauses.append("""t.id IN (
                    SELECT tt2.transaction_id FROM transaction_tags tt2
                    JOIN tags tg2 ON tg2.id = tt2.tag_id
                    WHERE tg2.name LIKE ?
                    UNION
                    SELECT sp2.transaction_id FROM split_tags st2
                    JOIN tags tg2 ON tg2.id = st2.tag_id
                    JOIN transaction_splits sp2 ON sp2.id = st2.split_id
                    WHERE tg2.name LIKE ?)""")
                params += [kw, kw]
            if sf.get("fitid"):
                field_clauses.append("t.fitid LIKE ?")
                params.append(kw)
            if sf.get("note", True):  # on unless turned off (older settings do not know it)
                field_clauses.append("(t.note LIKE ? OR t.id IN (SELECT transaction_id FROM transaction_splits "
                                     "WHERE note LIKE ?))")
                params += [kw, kw]
            if sf.get("merchant", True):  # the same
                field_clauses.append("t.merchant LIKE ?")
                params.append(kw)
            if field_clauses:
                q += " AND (" + " OR ".join(field_clauses) + ")"

        q += " ORDER BY t.date DESC, t.id"
        rows = self.conn.execute(q, params).fetchall()

        if not rows:
            return []

        # Second pass — attach tags without blowing up the main query
        ids = [r["id"] for r in rows]
        ph = ",".join("?" * len(ids))
        tag_rows = self.conn.execute(f"""
            SELECT tt.transaction_id, tg.name
            FROM transaction_tags tt
            JOIN tags tg ON tg.id = tt.tag_id
            WHERE tt.transaction_id IN ({ph})
            ORDER BY tg.name
        """, ids).fetchall()

        tag_map = {}
        for tr in tag_rows:
            tag_map.setdefault(tr["transaction_id"], []).append(tr["name"])
        part_map = {}
        for p in self.conn.execute(f"""
                SELECT sp.transaction_id, sp.id, sp.amount, sp.note, c.name AS category, s.name AS subcategory,
                       sp.category_id, sp.subcategory_id
                FROM transaction_splits sp
                     LEFT JOIN categories c ON c.id = sp.category_id
                     LEFT JOIN subcategories s ON s.id = sp.subcategory_id
                WHERE sp.transaction_id IN ({ph}) ORDER BY sp.position, sp.id""", ids):
            part_map.setdefault(p["transaction_id"], []).append(dict(p))

        part_tags = {}  # a part's own tags
        if part_map:
            all_parts = [p["id"] for parts in part_map.values() for p in parts]
            for pr in self.conn.execute(f"""
                    SELECT st.split_id, tg.name FROM split_tags st JOIN tags tg ON tg.id = st.tag_id
                    WHERE st.split_id IN ({",".join("?" * len(all_parts))}) ORDER BY tg.name""", all_parts):
                part_tags.setdefault(pr["split_id"], []).append(pr["name"])
        for parts in part_map.values():
            for p in parts:
                p["tags"] = part_tags.get(p["id"], [])

        in_filter = {}  # with a category filter: the parts of a split one in it
        line_where, line_params = self._line_filter(f)
        if line_where and part_map:
            split_ids = list(part_map)
            for r in self.conn.execute(
                    f"SELECT l.id, l.part FROM tx_lines l {line_where} AND l.id IN "
                    f"({','.join('?' * len(split_ids))})", line_params + split_ids):
                in_filter.setdefault(r[0], set()).add(r[1])
        wanted_tags = set(f.get("tags") or ())

        result = []
        for r in rows:
            d = dict(r)
            own = tag_map.get(r["id"], [])
            d["parts"] = part_map.get(r["id"], [])
            shown_parts = [p for p in d["parts"] if p["id"] in in_filter[r["id"]]] if r["id"] in in_filter \
                else list(d["parts"])
            if wanted_tags and d["parts"] and not wanted_tags & set(own):  # only the parts with the tag
                shown_parts = [p for p in shown_parts if wanted_tags & set(p["tags"])]
                if not shown_parts:  # its category's parts are not those with the tag
                    continue
            # the parts in the category, sub-category or tag filtered by (all of them without a filter)
            d["shown_parts"] = shown_parts
            d["shown_amount"] = round2(sum(p["amount"] for p in shown_parts)) \
                if d["parts"] and len(shown_parts) < len(d["parts"]) else d["amount"]
            names = list(own) + [t for p in shown_parts for t in p["tags"]]  # its own and its parts'
            d["tags"] = ", ".join(sorted(dict.fromkeys(names), key=str.casefold))
            result.append(d)
        return result

    @atomic
    def add_transaction(self, year, month, day, type_name, account_name, amount,
                        subcategory_id, category_id, name=None, memorandum=None,
                        description=None, to_account_name=None, transfer_status=None,
                        fitid=None, merchant=None, note=None):
        """``amount`` is positive, or negative for money back of that type (a refund is a
        negative Expense, in the category it was spent in)."""
        amount = round2(amount)
        type_id = self.get_type_id(type_name)
        account_id = self.get_or_create_account(account_name) if account_name else None
        to_account_id = self.get_or_create_account(to_account_name) if to_account_name else None

        if transfer_status is None and type_name and "Transfer" in type_name:
            if account_id and to_account_id:
                transfer_status = TRANSFER_MATCHED
            else:
                transfer_status = TRANSFER_UNMATCHED

        date_str = _ymd_to_date_str(year, month, day)

        self.conn.execute("""
                          INSERT INTO transactions(date, type_id, account_id, to_account_id,
                                                   amount, subcategory_id, category_id, name, memorandum,
                                                   description, fitid, transfer_status, merchant, note)
                          VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                          """, (date_str, type_id, account_id, to_account_id,
                                amount, subcategory_id, category_id, name, memorandum,
                                description, fitid, transfer_status,
                                (merchant or "").strip() or None, (note or "").strip() or None))
        return self.conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    @atomic
    def update_transaction(self, tx_id, **kwargs):
        # Convert y/m/d -> date if passed separately
        if "year" in kwargs or "month" in kwargs or "day" in kwargs:
            row = self.conn.execute("SELECT date FROM transactions WHERE id=?", (tx_id,)).fetchone()
            old_y, old_m, old_d = _date_str_to_parts(row["date"] if row else None)
            year = kwargs.pop("year", old_y)
            month = kwargs.pop("month", old_m)
            day = kwargs.pop("day", old_d)
            kwargs["date"] = _ymd_to_date_str(year, month, day)
        if "type_name" in kwargs:
            kwargs["type_id"] = self.get_type_id(kwargs.pop("type_name"))
        if "account_name" in kwargs:
            n = kwargs.pop("account_name")
            kwargs["account_id"] = self.get_or_create_account(n) if n else None
        if "to_account_name" in kwargs:
            n = kwargs.pop("to_account_name")
            kwargs["to_account_id"] = self.get_or_create_account(n) if n else None
        if "amount" in kwargs:
            kwargs["amount"] = round2(kwargs["amount"])
        if "amount" in kwargs or "type_id" in kwargs:  # a split one: its parts must still fit
            row = self.conn.execute("SELECT amount, type_id FROM transactions WHERE id=?", (tx_id,)).fetchone()
            parts = self.conn.execute("SELECT COUNT(*), SUM(amount) FROM transaction_splits WHERE transaction_id=?",
                                      (tx_id,)).fetchone()
            if row and parts[0] and (round2(kwargs.get("amount", row["amount"])) != round2(parts[1])
                                     or kwargs.get("type_id", row["type_id"]) != row["type_id"]):
                raise ValueError("This transaction is split: change its parts (or join it again) with it.")
        sets = ", ".join(f"{k}=?" for k in kwargs)
        self.conn.execute(f"UPDATE transactions SET {sets} WHERE id=?",
                          list(kwargs.values()) + [tx_id])

    @atomic
    def delete_transaction(self, tx_id):
        self.conn.execute("DELETE FROM transactions WHERE id=?", (tx_id,))

    @staticmethod
    def _line_filter(f):
        """(WHERE …, params) on tx_lines l for the category and sub-category filters (one part
        must have both), or ("", [])."""
        conds, params = [], []
        if f.get("category"):
            conds.append("l.category_id IN (SELECT id FROM categories WHERE name IN (%s))"
                         % ",".join("?" * len(f["category"])))
            params += list(f["category"])
        if f.get("subcategory"):
            conds.append("l.subcategory_id IN (SELECT id FROM subcategories WHERE name IN (%s))"
                         % ",".join("?" * len(f["subcategory"])))
            params += list(f["subcategory"])
        return ("WHERE " + " AND ".join(conds), params) if conds else ("", [])

    # ── Split transactions ────────────────────────────────────────
    def get_splits(self, tx_id):
        """The parts of a split transaction, in order (empty when it is not split), each with its
        own tags (names, A to Z)."""
        parts = [dict(r) for r in self.conn.execute("""
            SELECT sp.id, sp.amount, sp.note, sp.category_id, sp.subcategory_id,
                   c.name AS category, s.name AS subcategory
            FROM transaction_splits sp
                 LEFT JOIN categories c ON c.id = sp.category_id
                 LEFT JOIN subcategories s ON s.id = sp.subcategory_id
            WHERE sp.transaction_id = ? ORDER BY sp.position, sp.id""", (tx_id,))]
        for p in parts:
            p["tags"] = [r[0] for r in self.conn.execute(
                "SELECT tg.name FROM split_tags st JOIN tags tg ON tg.id = st.tag_id WHERE st.split_id = ? "
                "ORDER BY tg.name COLLATE NOCASE", (p["id"],))]
        return parts

    @atomic
    def set_splits(self, tx_id, parts, keep_tags=True):
        """Split a transaction into ``parts`` [(category_id, subcategory_id, amount, note[, tags])]
        (tags: names, new ones made), or join it again (no parts). Two parts or more, in categories
        of its type, adding up to its amount. The transaction keeps the first part's category, for
        places that show one. Joined again (no parts), the parts' own tags become the
        transaction's (``keep_tags``; False: the parts are only being set anew)."""
        if not parts and keep_tags:
            self.conn.execute("""INSERT OR IGNORE INTO transaction_tags(transaction_id, tag_id)
                                 SELECT ?, st.tag_id FROM split_tags st
                                 JOIN transaction_splits sp ON sp.id = st.split_id WHERE sp.transaction_id = ?""",
                              (tx_id, tx_id))
        self.conn.execute("DELETE FROM transaction_splits WHERE transaction_id=?", (tx_id,))
        if not parts:
            return
        tx = self.conn.execute("SELECT t.amount, t.type_id, ty.name AS type FROM transactions t "
                               "LEFT JOIN types ty ON ty.id = t.type_id WHERE t.id=?", (tx_id,)).fetchone()
        if len(parts) < 2:
            raise ValueError("A split needs at least two parts.")
        if "Transfer" in (tx["type"] or ""):
            raise ValueError("A transfer is not split.")
        for cat_id, *_ in parts:
            cat = self.get_category_by_id(cat_id)
            if not cat or cat["type_id"] not in (None, tx["type_id"]):
                raise ValueError(f"A part's category is not a {tx['type']} category.")
        if round2(sum(p[2] for p in parts)) != round2(tx["amount"]):
            raise ValueError(f"The parts add up to {round2(sum(p[2] for p in parts))}, not {round2(tx['amount'])}.")
        for pos, (cat_id, sub_id, amount, note, *more) in enumerate(parts):
            cur = self.conn.execute("""INSERT INTO transaction_splits(transaction_id, category_id, subcategory_id,
                                       amount, note, position) VALUES (?, ?, ?, ?, ?, ?)""",
                                    (tx_id, cat_id, sub_id, round2(amount), (note or "").strip() or None, pos))
            for name in dict.fromkeys(" ".join((t or "").split()) for t in (more[0] if more else ()) or ()):
                if not name:
                    continue
                self.conn.execute("INSERT OR IGNORE INTO split_tags(split_id, tag_id) VALUES (?, ?)",
                                  (cur.lastrowid, self._tag_id(name)))
        self.conn.execute("UPDATE transactions SET category_id=?, subcategory_id=? WHERE id=?",
                          (parts[0][0], parts[0][1], tx_id))

    def get_transaction_lines(self, type_name, from_day, to_day, category=None, subcategory=None,
                              account_names=None):
        """Lines of a type in a period (a split transaction gives one line per part, with the
        part's amount and note): what the Charts details panel lists."""
        q = """SELECT t.id, t.date, t.amount, t.merchant, t.note, t.name, t.memorandum, t.part,
                      c.name AS category, s.name AS subcategory
               FROM tx_lines t
                    JOIN types ty ON ty.id = t.type_id
                    LEFT JOIN categories c ON c.id = t.category_id
                    LEFT JOIN subcategories s ON s.id = t.subcategory_id
                    LEFT JOIN accounts a ON a.id = t.account_id
                    LEFT JOIN accounts ta ON ta.id = t.to_account_id
               WHERE ty.name = ? AND t.date BETWEEN ? AND ?"""
        params = [type_name, from_day, to_day]
        if category:
            q += " AND c.name = ?"
            params.append(category)
        if subcategory:
            q += " AND s.name = ?"
            params.append(subcategory)
        if account_names:
            ph = ",".join("?" * len(account_names))
            q += f" AND (a.name IN ({ph}) OR ta.name IN ({ph}))"
            params += list(account_names) * 2
        return [dict(r) for r in self.conn.execute(q + " ORDER BY t.date DESC, t.id", params)]

    def fitid_exists(self, fitid, account_name):
        """Whether the account already has a transaction with this FITID. A matched transfer
        keeps both sides' FITIDs as "a|b" and counts for both accounts."""
        if not fitid:
            return False
        acc = self.get_account_by_name(account_name)
        if not acc:
            return False
        return self.conn.execute("""
            SELECT 1 FROM transactions
            WHERE (account_id = :acc OR to_account_id = :acc) AND fitid IS NOT NULL
              AND (fitid = :fitid OR instr('|' || fitid || '|', '|' || :fitid || '|') > 0)
            LIMIT 1""", {"acc": acc["id"], "fitid": fitid}).fetchone() is not None

    def get_uncategorized_transactions(self, from_str, to_str):
        uncat_cat_id, _ = self.get_uncategorized_ids()
        return self.conn.execute("""
                                 SELECT t.date,
                                        t.amount,
                                        a.name  as account,
                                        ty.name as type_name,
                                        t.name,
                                        t.memorandum
                                 FROM tx_lines t
                                          LEFT JOIN accounts a ON t.account_id = a.id
                                          LEFT JOIN types ty ON t.type_id = ty.id
                                 WHERE t.category_id = ?
                                   AND (ty.name LIKE '%Income%' OR ty.name LIKE '%Expense%')
                                   AND t.date BETWEEN ? AND ?
                                 ORDER BY t.date DESC
                                 """, (uncat_cat_id, from_str, to_str)).fetchall()

    def get_unmatched_transfer_transactions(self, from_str, to_str):
        return self.conn.execute("""
                                 SELECT t.date,
                                        t.amount,
                                        a.name  as account,
                                        ta.name as to_account,
                                        t.name,
                                        t.memorandum
                                 FROM transactions t
                                          LEFT JOIN accounts a ON t.account_id = a.id
                                          LEFT JOIN accounts ta ON t.to_account_id = ta.id
                                 WHERE t.transfer_status = 'unmatched'
                                   AND t.date BETWEEN ? AND ?
                                 ORDER BY t.date DESC
                                 """, (from_str, to_str)).fetchall()

    def get_unmatched_transfers(self):
        return self.conn.execute("""
                                 SELECT t.date,
                                        t.amount,
                                        a.name  as account,
                                        ta.name as to_account,
                                        t.memorandum,
                                        t.name
                                 FROM transactions t
                                          LEFT JOIN accounts a ON t.account_id = a.id
                                          LEFT JOIN accounts ta ON t.to_account_id = ta.id
                                 WHERE t.transfer_status = ?
                                 ORDER BY t.date DESC
                                 """, (TRANSFER_UNMATCHED,)).fetchall()

    # ── Account ID Mappings ───────────────────────────────────────
    def get_account_by_acctid(self, acctid):
        return self.conn.execute("""
                                 SELECT a.name, a.id, ai.accttype, ai.bankid
                                 FROM account_ids ai
                                          JOIN accounts a ON ai.account_id = a.id
                                 WHERE ai.acctid = ?
                                 """, (acctid,)).fetchone()

    @atomic
    def save_account_id(self, acctid, account_name, accttype=None, bankid=None):
        acc = self.get_account_by_name(account_name)
        if not acc:
            return False
        self.conn.execute("""
                          INSERT INTO account_ids(acctid, accttype, bankid, account_id)
                          VALUES (?, ?, ?, ?) ON CONFLICT(acctid) DO
                          UPDATE SET
                              account_id = excluded.account_id,
                              accttype = excluded.accttype,
                              bankid = excluded.bankid
                          """, (acctid, accttype, bankid, acc["id"]))
        return True

    def get_all_account_ids(self):
        return self.conn.execute("""
                                 SELECT ai.id, ai.acctid, ai.accttype, ai.bankid, a.name as account_name
                                 FROM account_ids ai
                                          LEFT JOIN accounts a ON ai.account_id = a.id
                                 ORDER BY a.name, ai.acctid
                                 """).fetchall()

    # ── Transfer matching ─────────────────────────────────────────
    @atomic
    def match_unmatched_transfers(self):
        rows = self.conn.execute("""
                                 SELECT t.id,
                                        t.date,
                                        t.amount,
                                        t.account_id,
                                        t.to_account_id,
                                        t.subcategory_id,
                                        t.category_id,
                                        t.fitid,
                                        t.memorandum,
                                        t.name
                                 FROM transactions t
                                 WHERE t.transfer_status = 'unmatched'
                                    OR (
                                     t.transfer_status IS NULL
                                         AND t.type_id IN (SELECT id FROM types WHERE name LIKE '%Transfer%')
                                         AND (
                                         (t.account_id IS NOT NULL AND t.to_account_id IS NULL)
                                             OR
                                         (t.account_id IS NULL AND t.to_account_id IS NOT NULL)
                                         )
                                     )
                                 ORDER BY t.date, t.id
                                 """).fetchall()

        def _transfer_type(memo, name):
            text = ((memo or "") + " " + (name or "")).upper()
            if "E-TRANSFER" in text or "ETRANSFER" in text:
                return "etransfer"
            if "INTERNET TRANSFER" in text:
                return "internet"
            return "other"

        from_rows = [r for r in rows if r["account_id"] is not None and r["to_account_id"] is None]
        to_rows = [r for r in rows if r["to_account_id"] is not None and r["account_id"] is None]

        # every possible pair, closest dates first: a greedy pass over the rows in date order
        # could take an 8-day-apart partner while an exact same-day one existed
        pairs = []
        for r1 in from_rows:
            r1_ttype = _transfer_type(r1["memorandum"], r1["name"])
            for r2 in to_rows:
                if round2(r2["amount"]) != round2(r1["amount"]) or r2["to_account_id"] == r1["account_id"]:
                    continue
                r2_ttype = _transfer_type(r2["memorandum"], r2["name"])
                if r1_ttype != "other" and r2_ttype != "other" and r1_ttype != r2_ttype:
                    continue
                try:
                    diff = abs((_date.fromisoformat(r2["date"]) - _date.fromisoformat(r1["date"])).days)
                except (TypeError, ValueError):
                    continue
                if diff <= 10:
                    pairs.append((diff, r1["date"], r1["id"], r2["id"], r1, r2))
        pairs.sort(key=lambda p: p[:4])

        internal = self.get_category_by_name(CAT_INTERNAL_TRANSFER)
        internal_id = internal["id"] if internal else None
        used = set()
        matched = 0
        self.last_merged = {}  # incoming id → the id of the pair it became (the incoming row is deleted)
        for _, _, _, _, r1, r2 in pairs:
            if r1["id"] in used or r2["id"] in used:
                continue
            acc1_name = self.get_account_name_by_id(r1["account_id"]) or ""
            acc2_name = self.get_account_name_by_id(r2["to_account_id"]) or ""
            text = " ".join(t for t in (r1["name"], r1["memorandum"], r2["name"], r2["memorandum"]) if t)
            cat_id, sub_id = self.get_transfer_cat_sub(
                description=text, from_account=acc1_name, to_account=acc2_name, matched=True)
            if internal_id in (r1["category_id"], r2["category_id"]):  # already known to be internal
                cat_id, sub_id = internal_id, self.get_subcategory_by_name(SUB_MATCHED, internal_id)["id"]

            combined_fitid = "|".join(f for f in [r1["fitid"], r2["fitid"]] if f) or None
            self.conn.execute("""
                              UPDATE transactions
                              SET to_account_id=?,
                                  transfer_status=?,
                                  subcategory_id=?,
                                  category_id=?,
                                  fitid=?,
                                  name=?,
                                  memorandum=?
                              WHERE id = ?
                              """, (r2["to_account_id"], TRANSFER_MATCHED, sub_id, cat_id, combined_fitid,
                                    r1["name"] or r2["name"], r1["memorandum"] or r2["memorandum"], r1["id"]))
            # the incoming side's tags stay with the pair
            self.conn.execute("""INSERT OR IGNORE INTO transaction_tags(transaction_id, tag_id)
                                 SELECT ?, tag_id FROM transaction_tags WHERE transaction_id = ?""",
                              (r1["id"], r2["id"]))
            self.conn.execute("DELETE FROM transactions WHERE id=?", (r2["id"],))
            self.last_merged[r2["id"]] = r1["id"]
            used.update((r1["id"], r2["id"]))
            matched += 1

        return matched

    # ── Cascading filter options ───────────────────────────────────
    def get_filter_options(self, filters=None):
        f = filters or {}

        def _selected(key):
            vals = f.get(key)
            return bool(vals)

        def _add_date_filters(q, params):
            if f.get("from_day"):
                q += " AND t.date >= ?"
                params.append(f["from_day"])
            if f.get("to_day"):
                q += " AND t.date <= ?"
                params.append(f["to_day"])
            return q, params

        def _add_search_filter(q, params):
            search = (f.get("search") or "").strip()
            if search:
                kw = f"%{search}%"
                q += """
                    AND (
                        s.name LIKE ?
                        OR c.name LIKE ?
                        OR a.name LIKE ?
                        OR ta.name LIKE ?
                        OR t.name LIKE ?
                        OR t.memorandum LIKE ?
                        OR t.description LIKE ?
                        OR t.fitid LIKE ?
                        OR t.merchant LIKE ?
                        OR t.note LIKE ?
                    )
                """
                params += [kw] * 10
            return q, params

        def build_base(exclude_key):
            q = """
                SELECT ty.name AS type_name,
                       a.name  AS aname,
                       ta.name AS taname,
                       c.name  AS cname,
                       s.name  AS sname
                FROM tx_lines t
                         LEFT JOIN types ty ON t.type_id = ty.id
                         LEFT JOIN accounts a ON t.account_id = a.id
                         LEFT JOIN accounts ta ON t.to_account_id = ta.id
                         LEFT JOIN subcategories s ON t.subcategory_id = s.id
                         LEFT JOIN categories c ON t.category_id = c.id
                WHERE 1 = 1 \
                """
            params = []

            q, params = _add_date_filters(q, params)

            if exclude_key != "type" and _selected("type"):
                vals = f["type"]
                ph = ",".join("?" * len(vals))
                q += f" AND ty.name IN ({ph})"
                params += vals

            if exclude_key != "account" and _selected("account"):
                vals = f["account"]
                ph = ",".join("?" * len(vals))
                q += f" AND (a.name IN ({ph}) OR ta.name IN ({ph}))"
                params += vals + vals

            if exclude_key != "category" and _selected("category"):
                vals = f["category"]
                ph = ",".join("?" * len(vals))
                q += f" AND c.name IN ({ph})"
                params += vals

            if exclude_key != "subcategory" and _selected("subcategory"):
                vals = f["subcategory"]
                ph = ",".join("?" * len(vals))
                q += f" AND s.name IN ({ph})"
                params += vals

            q, params = _add_search_filter(q, params)

            return q, params

        result = {}

        for dim in ["type", "account", "category", "subcategory"]:
            q, params = build_base(dim)

            if dim == "account":
                rows = self.conn.execute(
                    f"""
                    SELECT DISTINCT aname AS val FROM ({q}) x WHERE val IS NOT NULL
                    UNION
                    SELECT DISTINCT taname AS val FROM ({q}) x WHERE val IS NOT NULL
                    """,
                    params + params
                ).fetchall()
                result[dim] = sorted({r["val"] for r in rows})

            elif dim == "type":
                rows = self.conn.execute(
                    f"SELECT DISTINCT type_name AS val FROM ({q}) x WHERE val IS NOT NULL ORDER BY val",
                    params
                ).fetchall()
                result[dim] = [r["val"] for r in rows]

            elif dim == "category":
                rows = self.conn.execute(
                    f"SELECT DISTINCT cname AS val FROM ({q}) x WHERE val IS NOT NULL ORDER BY val",
                    params
                ).fetchall()
                result[dim] = [r["val"] for r in rows]

            elif dim == "subcategory":
                rows = self.conn.execute(
                    f"SELECT DISTINCT sname AS val FROM ({q}) x WHERE val IS NOT NULL ORDER BY val",
                    params
                ).fetchall()
                result[dim] = [r["val"] for r in rows]

        return result

    # ── Import Mappings ───────────────────────────────────────────
    @atomic
    def save_mapping(self, type_name, account_name, name=None, memorandum=None,
                     subcategory_id=None, category_id=None, merchant=None):
        """Add a rule, or change the rule with the same type, accounts, name and memo. Returns its id.

        ``account_name``: the rule's accounts, one name or a list (None or empty: all accounts).
        A rule sets the merchant and the category; one in Uncategorized sets only the merchant
        (the category is then chosen by hand: Amazon, a friend who pays back)."""
        merchant = (merchant or "").strip() or None
        type_id = self.get_type_id(type_name) if type_name else None
        accounts = self.account_id_set(account_name)
        name = (name or "").strip() or None
        memorandum = (memorandum or "").strip() or None
        same = self._same_rule(type_id, accounts, name, memorandum)
        if same:  # matching ignores letter case, so "kobo" is the rule "KOBO": that one is changed
            self.conn.execute("UPDATE import_mappings SET subcategory_id=?, category_id=?, merchant=? WHERE id=?",
                              (subcategory_id, category_id, merchant, same["id"]))
            return same["id"]
        rule_id = self.conn.execute(
            "INSERT INTO import_mappings(type_id, name, memorandum, subcategory_id, category_id, merchant) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (type_id, name, memorandum, subcategory_id, category_id, merchant)).lastrowid
        self._set_rule_accounts(rule_id, accounts)
        return rule_id

    def _same_rule(self, type_id, account_ids, name, memorandum, exclude=None):
        """The rule with this type, these accounts (a set of ids; empty: all), name and memo
        (letter case and spaces aside: a rule matches them the same way), or None."""
        sets = self._rule_account_sets()
        account_ids = frozenset(account_ids or ())
        for row in self.conn.execute("SELECT id, name, memorandum FROM import_mappings "
                                     "WHERE type_id IS ? AND id IS NOT ? ORDER BY id DESC", (type_id, exclude)):
            if (sets.get(row["id"], frozenset()) == account_ids and _norm_text(row["name"]) == _norm_text(name)
                    and _norm_text(row["memorandum"]) == _norm_text(memorandum)):
                return row
        return None

    def get_rule_id(self, type_name, account_name, name=None, memorandum=None):
        """The id of the rule with this type, accounts (a name or a list; None = all), name and
        memo (letter case aside)."""
        type_id = self.get_type_id(type_name) if type_name else None
        row = self._same_rule(type_id, self.account_id_set(account_name), (name or "").strip() or None,
                              (memorandum or "").strip() or None)
        return row["id"] if row else None

    def get_rules(self, merchant=None, no_merchant=False):
        """The rules of one merchant, or (``no_merchant``) those with none, with the names of
        their type, account, category and sub-category; by type, then bank text."""
        where, params = ("(m.merchant IS NULL OR TRIM(m.merchant) = '')", ()) if no_merchant else \
            ("m.merchant = ?", (merchant,))
        rules = [dict(r) for r in self.conn.execute(f"""
            SELECT m.id, m.type_id, ty.name AS type, m.name,
                   m.memorandum, m.category_id, c.name AS category, m.subcategory_id, s.name AS subcategory,
                   m.merchant
            FROM import_mappings m LEFT JOIN types ty ON ty.id = m.type_id
                 LEFT JOIN categories c ON c.id = m.category_id
                 LEFT JOIN subcategories s ON s.id = m.subcategory_id
            WHERE {where}
            ORDER BY m.type_id, IFNULL(m.name, '') COLLATE NOCASE, IFNULL(m.memorandum, '') COLLATE NOCASE""",
            params)]
        return self._with_accounts(rules)

    def _with_accounts(self, rules):
        """Each rule with ``accounts``: its account names, A to Z ([]: all accounts). Rules with
        the same text are ordered by them, those for all accounts first."""
        named = self._rule_accounts_named([r["id"] for r in rules])
        for r in rules:
            r["accounts"] = named[r["id"]]
        order = {id(r): i for i, r in enumerate(rules)}
        return sorted(rules, key=lambda r: (r.get("type_id") or 0, (r["name"] or "").casefold(),
                                            (r["memorandum"] or "").casefold(),
                                            [a.casefold() for a in r["accounts"]], order[id(r)]))

    def get_no_merchant_total(self):
        """Expenses minus income of the transactions with no merchant (transfers left out), as
        get_merchant_overview adds up a merchant's."""
        return round2(self.conn.execute("""
            SELECT SUM(CASE WHEN ty.name LIKE '%Expense%' THEN t.amount
                            WHEN ty.name LIKE '%Income%' THEN -t.amount ELSE 0 END)
            FROM transactions t LEFT JOIN types ty ON ty.id = t.type_id
            WHERE t.merchant IS NULL OR TRIM(t.merchant) = ''""").fetchone()[0] or 0)

    def get_no_merchant_counts(self):
        """(transactions, rules) with no merchant."""
        none = "merchant IS NULL OR TRIM(merchant) = ''"
        return (self.conn.execute(f"SELECT COUNT(*) FROM transactions WHERE {none}").fetchone()[0],
                self.conn.execute(f"SELECT COUNT(*) FROM import_mappings WHERE {none}").fetchone()[0])

    @atomic
    def set_rules_merchant(self, rule_ids, merchant):
        """Give these rules a merchant (one already used, in any letter case, keeps its spelling).
        Their transactions keep theirs. Returns the name used."""
        merchant = " ".join((merchant or "").split())
        if not merchant:
            raise ValueError("A rule needs a merchant.")
        name = next((m for m in self.get_merchants() if m.casefold() == merchant.casefold()), merchant)
        self.conn.executemany("UPDATE import_mappings SET merchant=? WHERE id=?", [(name, i) for i in rule_ids])
        return name

    def get_rule_texts(self, type_name, account_name=None):
        """(name, memo) of the transactions a rule of this type and accounts (a name or a list;
        None: all) could match: for counting what a rule being written matches."""
        type_id = self.get_type_id(type_name) if type_name else None
        q, params = "SELECT name, memorandum FROM transactions WHERE type_id IS ?", [type_id]
        if account_name:
            ids = sorted(self.account_id_set(account_name)) or [-1]
            marks = ", ".join("?" * len(ids))
            q += f" AND (account_id IN ({marks}) OR to_account_id IN ({marks}))"
            params += ids + ids
        return [(r["name"], r["memorandum"]) for r in self.conn.execute(q, params)]

    def rule_apply_rows(self, type_name, exclude_rule_id=None):
        """The transactions of ``type_name`` a rule being written could be applied to (split ones
        left out), each with the rule_rank of the best saved rule that matches it, as lookup_mapping
        ranks them (``exclude_rule_id``: the rule being edited does not count):
        [{id, account_id, name, memo, merchant, uncategorized, best}] (best None: no rule)."""
        type_id = self.get_type_id(type_name) if type_name else None
        if type_id is None:
            return []
        uncat_cat, _ = self.get_uncategorized_ids()
        rules = self.conn.execute("SELECT id, name, memorandum FROM import_mappings "
                                  "WHERE type_id = ? AND id IS NOT ?", (type_id, exclude_rule_id)).fetchall()
        sets = self._rule_account_sets()
        out = []
        for t in self.conn.execute(
                """SELECT t.id, COALESCE(t.account_id, t.to_account_id) AS account_id, t.name, t.memorandum,
                          t.merchant, t.category_id
                   FROM transactions t WHERE t.type_id = ?
                     AND NOT EXISTS (SELECT 1 FROM transaction_splits sp WHERE sp.transaction_id = t.id)""",
                (type_id,)):
            best = None
            for r in rules:
                accounts = sets.get(r["id"], frozenset())
                if accounts and t["account_id"] not in accounts:
                    continue
                name_len = rule_match_length(t["name"], r["name"])
                memo_len = rule_match_length(t["memorandum"], r["memorandum"])
                if name_len is None or memo_len is None:
                    continue
                key = rule_rank(name_len + memo_len, accounts, r["id"])
                if best is None or key > best:
                    best = key
            out.append({"id": t["id"], "account_id": t["account_id"], "name": t["name"], "memo": t["memorandum"],
                        "merchant": (t["merchant"] or "").strip(),
                        "uncategorized": t["category_id"] is None or t["category_id"] == uncat_cat,
                        "best": best})
        return out

    @atomic
    def apply_rule_to_transactions(self, ids, merchant, category_id, subcategory_id, everything=False):
        """Give these transactions a rule's merchant and category. ``everything`` False: only what
        they miss (no merchant, no category); a rule that only sets the merchant (Uncategorized)
        never changes a category. Split transactions are left alone. Returns how many changed."""
        uncat_cat, _ = self.get_uncategorized_ids()
        merchant_only = category_id is None or category_id == uncat_cat
        not_split = "NOT EXISTS (SELECT 1 FROM transaction_splits sp WHERE sp.transaction_id = transactions.id)"
        missing_merchant = "" if everything else " AND (merchant IS NULL OR TRIM(merchant) = '')"
        missing_category = "" if everything else " AND (category_id IS NULL OR category_id = ?)"
        changed = set()
        for tx_id in ids:
            if self.conn.execute(f"UPDATE transactions SET merchant = ? WHERE id = ? AND merchant IS NOT ? "
                                 f"AND {not_split}{missing_merchant}", (merchant, tx_id, merchant)).rowcount:
                changed.add(tx_id)
            if merchant_only:
                continue
            params = [category_id, subcategory_id, tx_id, category_id, subcategory_id] + \
                ([] if everything else [uncat_cat])
            if self.conn.execute(f"""UPDATE transactions SET category_id = ?, subcategory_id = ?
                                     WHERE id = ? AND (category_id IS NOT ? OR subcategory_id IS NOT ?)
                                       AND {not_split}{missing_category}""", params).rowcount:
                changed.add(tx_id)
        return len(changed)

    def get_lines(self, category_id=None, subcategory_id=None, merchant=None, account_id=None, tag_id=None):
        """The transactions of a sub-category (or a whole category) and/or a merchant ("": those
        with none; None: any), an account or a tag, all time, newest first, a split one as its part(s) there with their
        own amount: [{id, part, date, type, account, merchant, category, subcategory, amount, name,
        memorandum, note, fitid, tags}] (tags: their names, A to Z). For the transaction lists in Manage."""
        where, params = [], []
        if subcategory_id is not None:
            where.append("l.subcategory_id = ?")
            params.append(subcategory_id)
        elif category_id is not None:
            where.append("l.category_id = ?")
            params.append(category_id)
        if account_id is not None:
            where.append("(l.account_id = ? OR l.to_account_id = ?)")
            params += [account_id, account_id]
        if tag_id is not None:
            where.append("(EXISTS (SELECT 1 FROM transaction_tags tt WHERE tt.transaction_id = l.id AND tt.tag_id = ?)"
                         " OR EXISTS (SELECT 1 FROM split_tags st WHERE st.split_id = l.part AND st.tag_id = ?))")
            params += [tag_id, tag_id]
        if merchant is not None:
            if merchant:
                where.append("TRIM(l.merchant) = ?")
                params.append(merchant.strip())
            else:
                where.append("(l.merchant IS NULL OR TRIM(l.merchant) = '')")
        rows = self.conn.execute(f"""
            SELECT l.id, l.part, l.date, ty.name AS type, COALESCE(a.name, ta.name) AS account,
                   IFNULL(TRIM(l.merchant), '') AS merchant, c.name AS category, s.name AS subcategory,
                   l.amount, l.name, l.memorandum, l.note, l.fitid,
                   (SELECT GROUP_CONCAT(tg.name, ', ') FROM (
                        SELECT g.name FROM transaction_tags tt JOIN tags g ON g.id = tt.tag_id
                        WHERE tt.transaction_id = l.id
                        UNION
                        SELECT g.name FROM split_tags st JOIN tags g ON g.id = st.tag_id
                        WHERE st.split_id = l.part ORDER BY 1 COLLATE NOCASE) tg) AS tags
            FROM tx_lines l LEFT JOIN types ty ON ty.id = l.type_id
                 LEFT JOIN accounts a ON a.id = l.account_id
                 LEFT JOIN accounts ta ON ta.id = l.to_account_id
                 LEFT JOIN categories c ON c.id = l.category_id
                 LEFT JOIN subcategories s ON s.id = l.subcategory_id
            {"WHERE " + " AND ".join(where) if where else ""}
            ORDER BY l.date DESC, l.id DESC, l.part""", params)
        return [dict(r) for r in rows]

    def get_merchants_in(self, category_id, subcategory_id=None, type_id=None):
        """The merchants of a sub-category (or a whole category), all time, split parts in their
        own category with their own amount: [{merchant ("" for none), count, total, rules}]
        (rules: how many of the merchant's rules send money here). Most transactions first;
        merchants that only have a rule here come with count 0; no merchant last. ``type_id``:
        only that type's (Uncategorized belongs to no type: its income and expenses apart)."""
        where, key = ("subcategory_id = ?", subcategory_id) if subcategory_id else ("category_id = ?", category_id)
        params = (key,)
        if type_id is not None:
            where += " AND type_id = ?"
            params = (key, type_id)
        out = {}
        for r in self.conn.execute(f"""
                SELECT IFNULL(TRIM(merchant), '') AS merchant, COUNT(DISTINCT id) AS n, SUM(amount) AS total
                FROM tx_lines WHERE {where} GROUP BY IFNULL(TRIM(merchant), '')""", params):
            out[r["merchant"]] = {"merchant": r["merchant"], "count": r["n"], "total": round2(r["total"] or 0),
                                  "rules": 0}
        for r in self.conn.execute(f"""
                SELECT IFNULL(TRIM(merchant), '') AS merchant, COUNT(*) AS n FROM import_mappings
                WHERE {where} GROUP BY IFNULL(TRIM(merchant), '')""", params):
            out.setdefault(r["merchant"], {"merchant": r["merchant"], "count": 0, "total": 0.0, "rules": 0})
            out[r["merchant"]]["rules"] = r["n"]
        return sorted(out.values(), key=lambda m: (m["merchant"] == "", -m["count"], m["merchant"].casefold()))

    def get_uncategorized_rows(self, type_name):
        """Transactions of a type with no category (To review). One with a category but no
        sub-category is not missing anything, so a new rule never changes it."""
        return self.conn.execute(
            """SELECT t.id, a.name AS account, t.name, t.memorandum
               FROM transactions t
                    JOIN types ty ON ty.id = t.type_id
                    LEFT JOIN accounts a ON a.id = t.account_id
                    LEFT JOIN categories c ON c.id = t.category_id
               WHERE ty.name = ? AND (t.category_id IS NULL OR c.name = ?)
                 AND NOT EXISTS (SELECT 1 FROM transaction_splits sp WHERE sp.transaction_id = t.id)""",
            (type_name, UNCATEGORIZED_CAT)).fetchall()

    def get_merchants(self, with_transactions=False):
        """Every merchant name in use (transactions and rules), A to Z; ``with_transactions``:
        only those some transaction has (the Merchant filter in Transactions)."""
        rules = "" if with_transactions else """
            UNION SELECT merchant FROM import_mappings WHERE merchant IS NOT NULL AND TRIM(merchant) <> ''"""
        rows = self.conn.execute(f"""
            SELECT merchant FROM transactions WHERE merchant IS NOT NULL AND TRIM(merchant) <> ''{rules}
        """).fetchall()
        return sorted({r[0] for r in rows}, key=lambda m: (m.casefold(), m))

    def get_merchant_overview(self):
        """Every merchant: transactions, total, rules, and what its rules set
        [{merchant, types, count, total, rules, rule_targets}] (total: expenses minus income,
        transfers left out; rule_targets: set of "Category › Sub" names, "(merchant only)" for
        rules without a category)."""
        uncat_cat, _ = self.get_uncategorized_ids()
        out = {}
        for r in self.conn.execute("""
                SELECT t.merchant, ty.name AS type, COUNT(*) AS n,
                       SUM(CASE WHEN ty.name LIKE '%Expense%' THEN t.amount
                                WHEN ty.name LIKE '%Income%' THEN -t.amount ELSE 0 END) AS total
                FROM transactions t LEFT JOIN types ty ON ty.id = t.type_id
                WHERE t.merchant IS NOT NULL AND TRIM(t.merchant) <> '' GROUP BY t.merchant, ty.name"""):
            m = out.setdefault(r["merchant"], {"merchant": r["merchant"], "types": {}, "count": 0, "total": 0.0,
                                               "rules": 0, "rule_targets": set()})
            m["types"][r["type"]] = r["n"]
            m["count"] += r["n"]
            m["total"] += r["total"] or 0
        for r in self.conn.execute("""
                SELECT m.merchant, m.category_id, c.name AS cat, s.name AS sub
                FROM import_mappings m LEFT JOIN categories c ON c.id = m.category_id
                     LEFT JOIN subcategories s ON s.id = m.subcategory_id
                WHERE m.merchant IS NOT NULL AND TRIM(m.merchant) <> ''"""):
            m = out.setdefault(r["merchant"], {"merchant": r["merchant"], "types": {}, "count": 0, "total": 0.0,
                                               "rules": 0, "rule_targets": set()})
            m["rules"] += 1
            if r["category_id"] in (None, uncat_cat):
                m["rule_targets"].add("(merchant only)")
            else:
                m["rule_targets"].add(r["cat"] if r["sub"] in (None, UNCATEGORIZED_SUB) else f"{r['cat']} › {r['sub']}")
        for m in out.values():
            m["total"] = round2(m["total"])
        return sorted(out.values(), key=lambda m: m["merchant"].casefold())

    @atomic
    def rename_merchant(self, old, new):
        """Rename a merchant in its transactions and rules; a name already used (any letter case)
        merges the two. Returns the name it now has."""
        new = " ".join((new or "").split())
        if not new:
            raise ValueError("A merchant needs a name.")
        target = next((m for m in self.get_merchants() if m.casefold() == new.casefold() and m != old), new)
        for table in ("transactions", "import_mappings"):
            self.conn.execute(f"UPDATE {table} SET merchant=? WHERE merchant=?", (target, old))
        old_loan = self.conn.execute("SELECT * FROM loans WHERE merchant=?", (old,)).fetchone()
        if old_loan and old.casefold() != target.casefold():  # merged: the two loans' records add up
            self.conn.execute("DELETE FROM loans WHERE merchant=?", (old,))
            self.conn.execute(
                """INSERT INTO loans(merchant, opening, written_off, note) VALUES (?, ?, ?, ?)
                   ON CONFLICT(merchant) DO UPDATE SET opening = opening + excluded.opening,
                       written_off = written_off + excluded.written_off,
                       note = COALESCE(note, excluded.note)""",
                (target, old_loan["opening"], old_loan["written_off"], old_loan["note"]))
        elif old_loan:
            self.conn.execute("UPDATE loans SET merchant=? WHERE merchant=?", (target, old))
        self._move_logo(old, target)
        self._move_person(old, target)
        return target

    def _person_rows(self, merchant):
        """The rowids of a merchant's line in merchant_people, any letter case (NOCASE is ASCII only:
        "Café" and "CAFÉ" are the same merchant here)."""
        key = (merchant or "").strip().casefold()
        return [r[0] for r in self.conn.execute("SELECT rowid, merchant FROM merchant_people")
                if r[1].casefold() == key]

    def _move_person(self, old, new):
        """A renamed merchant stays a person; merged, the one it becomes is a person if either was."""
        rows = self._person_rows(old)
        if rows and old.casefold() != new.casefold():
            self.conn.executemany("DELETE FROM merchant_people WHERE rowid = ?", [(r,) for r in rows])
        if rows:
            self.conn.execute("INSERT OR IGNORE INTO merchant_people (merchant) VALUES (?)", (new,))
        self._cache.pop("people", None)

    def _move_logo(self, old, new):
        """A renamed merchant keeps its logo (merged into one that has a logo: that one stays), and
        the categories that show it follow."""
        mine = self.conn.execute("SELECT rowid FROM merchant_logos WHERE merchant = ?", (old,)).fetchone()
        mine = mine[0] if mine else None
        if self.conn.execute("SELECT 1 FROM merchant_logos WHERE merchant = ? AND rowid IS NOT ?",
                             (new, mine)).fetchone():  # another row (also "Café" and "CAFÉ": NOCASE is ASCII only)
            self.conn.execute("DELETE FROM merchant_logos WHERE rowid IS ?", (mine,))
        elif mine is not None:
            self.conn.execute("UPDATE merchant_logos SET merchant = ? WHERE rowid = ?", (new, mine))
        for table in ("categories", "subcategories"):
            self.conn.execute(f"UPDATE {table} SET icon = ? WHERE icon = ? COLLATE NOCASE",
                              (LOGO_PREFIX + new, LOGO_PREFIX + old))

    @atomic
    def delete_merchant(self, name):
        """Take the merchant off its transactions and rules. Rules that only set this merchant
        would set nothing, so they are deleted; the others and the transactions stay.
        Returns the number of rules deleted."""
        uncat_cat, _ = self.get_uncategorized_ids()
        gone = self.conn.execute(
            "DELETE FROM import_mappings WHERE merchant=? AND (category_id IS NULL OR category_id=?)",
            (name, uncat_cat)).rowcount
        for table in ("transactions", "import_mappings"):
            self.conn.execute(f"UPDATE {table} SET merchant=NULL WHERE merchant=?", (name,))
        self.conn.execute("DELETE FROM loans WHERE merchant=?", (name,))
        self.remove_logo(name)
        self.set_person(name, False)
        return gone

    # ── categories' own pictures (icons that are no merchant's logo) ──────────
    def get_pictures(self):
        """{id: (name, PNG bytes)}, the oldest first. Kept until the next change."""
        cached = self._cache.get("pictures")
        if cached and cached[0] == self._data_version:
            return cached[1]
        pictures = {r["id"]: (r["name"] or "", bytes(r["image"]))
                    for r in self.conn.execute("SELECT id, name, image FROM category_pictures ORDER BY id")}
        self._cache["pictures"] = (self._data_version, pictures)
        return pictures

    def picture(self, picture_id):
        """The PNG of a picture, or None."""
        row = self.conn.execute("SELECT image FROM category_pictures WHERE id = ?", (picture_id,)).fetchone()
        return bytes(row["image"]) if row else None

    @atomic
    def add_picture(self, name, image):
        """A picture to use as icons (PNG bytes, logos.normalise made them); returns its id."""
        if not image:
            raise ValueError("No picture.")
        cur = self.conn.execute("INSERT INTO category_pictures (name, image) VALUES (?, ?)", (name or "", image))
        self._cache.pop("pictures", None)
        return cur.lastrowid

    def picture_uses(self, picture_id):
        """How many categories and sub-categories have the picture as their icon."""
        icon = f"{PICTURE_PREFIX}{picture_id}"
        return sum(self.conn.execute(f"SELECT COUNT(*) FROM {t} WHERE icon = ?", (icon,)).fetchone()[0]
                   for t in ("categories", "subcategories"))

    @atomic
    def delete_picture(self, picture_id):
        """The picture gone; the categories that had it as their icon have none."""
        self.conn.execute("DELETE FROM category_pictures WHERE id = ?", (picture_id,))
        for table in ("categories", "subcategories"):
            self.conn.execute(f"UPDATE {table} SET icon = NULL WHERE icon = ?", (f"{PICTURE_PREFIX}{picture_id}",))
        self._cache.pop("pictures", None)

    # ── merchants that are people ─────────────────────────────────────────────
    def get_people(self):
        """The merchants that are people, as their names in lower case (casefold): 👤 beside them
        where a logo would be. Kept until the next change."""
        cached = self._cache.get("people")
        if cached and cached[0] == self._data_version:
            return cached[1]
        people = {r["merchant"].casefold() for r in self.conn.execute("SELECT merchant FROM merchant_people")}
        self._cache["people"] = (self._data_version, people)
        return people

    def is_person(self, merchant):
        return (merchant or "").strip().casefold() in self.get_people()

    @atomic
    def set_person(self, merchant, person=True):
        """Mark a merchant as a person (or a shop again)."""
        merchant = (merchant or "").strip()
        if not merchant:
            raise ValueError("A merchant needs a name.")
        if person:
            if not self._person_rows(merchant):
                self.conn.execute("INSERT OR IGNORE INTO merchant_people (merchant) VALUES (?)", (merchant,))
        else:
            self.conn.executemany("DELETE FROM merchant_people WHERE rowid = ?",
                                  [(r,) for r in self._person_rows(merchant)])
        self._cache.pop("people", None)  # also inside a transaction, before it is committed

    # ── merchants' logos ──────────────────────────────────────────────────────
    def get_logos(self):
        """{merchant: PNG bytes} (the names as the logos were saved; look up with logo_for).
        Kept until the next change."""
        cached = self._cache.get("logos")
        if cached and cached[0] == self._data_version:
            return cached[1]
        logos = {r["merchant"]: bytes(r["image"]) for r in self.conn.execute(
            "SELECT merchant, image FROM merchant_logos ORDER BY merchant COLLATE NOCASE")}
        self._cache["logos"] = (self._data_version, logos)
        return logos

    def logo_for(self, merchant):
        """The PNG of a merchant's logo (any letter case), or None."""
        key = (merchant or "").strip().casefold()
        return next((image for name, image in self.get_logos().items() if name.casefold() == key), None)

    def logo_source(self, merchant):
        """Where a merchant's logo came from (a website, or a file's name), or ""."""
        row = self.conn.execute("SELECT source FROM merchant_logos WHERE merchant = ?",
                                ((merchant or "").strip(),)).fetchone()
        return (row["source"] or "") if row else ""

    @atomic
    def set_logo(self, merchant, image, source=""):
        """A merchant's logo: ``image``, PNG bytes (logos.normalise made them)."""
        merchant = (merchant or "").strip()
        if not merchant or not image:
            raise ValueError("A logo needs a merchant and a picture.")
        self.conn.execute("""INSERT INTO merchant_logos (merchant, image, source) VALUES (?, ?, ?)
                             ON CONFLICT(merchant) DO UPDATE SET image = excluded.image, source = excluded.source""",
                          (merchant, image, source or None))

    @atomic
    def remove_logo(self, merchant):
        """No logo any more; the categories that showed it show none."""
        merchant = (merchant or "").strip()
        self.conn.execute("DELETE FROM merchant_logos WHERE merchant = ?", (merchant,))
        for table in ("categories", "subcategories"):
            self.conn.execute(f"UPDATE {table} SET icon = NULL WHERE icon = ? COLLATE NOCASE",
                              (LOGO_PREFIX + merchant,))

    @atomic
    def set_merchant_category(self, merchant, type_name, category_id, subcategory_id,
                              rules=True, uncategorized=True, all_transactions=False):
        """Give a merchant's rules and/or transactions of ``type_name`` this category (Uncategorized:
        its rules only set the merchant). Split transactions are left alone. Returns
        (rules changed, transactions changed)."""
        type_id = self.get_type_id(type_name)
        if type_id is None:
            raise ValueError(f"No type named {type_name!r}.")
        uncat_cat, _ = self.get_uncategorized_ids()
        if category_id == uncat_cat:
            all_transactions = False  # never wipe the categories it already has
        else:
            row = self.conn.execute("SELECT type_id FROM categories WHERE id=?", (category_id,)).fetchone()
            if row is None or row["type_id"] != type_id:
                raise ValueError(f"That category is not a {type_name} category.")
            sub_row = self.conn.execute("SELECT category_id FROM subcategories WHERE id=?", (subcategory_id,)).fetchone()
            if sub_row is None or sub_row["category_id"] != category_id:
                raise ValueError("That sub-category is not in that category.")
        n_rules = n_tx = 0
        if rules:
            n_rules = self.conn.execute(
                "UPDATE import_mappings SET category_id=?, subcategory_id=? WHERE merchant=? AND type_id=?",
                (category_id, subcategory_id, merchant, type_id)).rowcount
        if uncategorized or all_transactions:
            which = "" if all_transactions else " AND (category_id IS NULL OR category_id = ?)"
            params = [category_id, subcategory_id, merchant, type_id] + ([] if all_transactions else [uncat_cat])
            n_tx = self.conn.execute(
                f"""UPDATE transactions SET category_id=?, subcategory_id=?
                    WHERE merchant=? AND type_id=? {which}
                      AND NOT EXISTS (SELECT 1 FROM transaction_splits sp WHERE sp.transaction_id = transactions.id)""",
                params).rowcount
        return n_rules, n_tx

    # ── Loans ─────────────────────────────────────────────────────
    def get_loans(self):
        """One entry per person with Transfer › Loans rows or a loan record:
        {merchant, paid_out, received, opening, written_off, balance, count, last, note}.
        ``balance`` > 0: they owe you; < 0: you owe them (starting balance + money out − money
        in − what was marked settled). ``merchant`` is "" for loan rows with no person."""
        out = {}

        def entry(name):
            key = (name or "").casefold()
            if key not in out:
                out[key] = {"merchant": name or "", "paid_out": 0.0, "received": 0.0, "opening": 0.0,
                            "written_off": 0.0, "count": 0, "last": None, "note": None}
            return out[key]
        for r in self.conn.execute(f"""
                SELECT TRIM(merchant) AS merchant,
                       SUM(CASE WHEN account_id IS NOT NULL AND to_account_id IS NULL THEN amount ELSE 0 END) AS paid_out,
                       SUM(CASE WHEN to_account_id IS NOT NULL AND account_id IS NULL THEN amount ELSE 0 END) AS received,
                       COUNT(*) AS n, MAX(date) AS last
                FROM transactions WHERE transfer_status = '{TRANSFER_LOAN}'
                GROUP BY TRIM(merchant) COLLATE NOCASE"""):
            e = entry(r["merchant"])
            e.update(paid_out=r["paid_out"] or 0.0, received=r["received"] or 0.0, count=r["n"], last=r["last"])
        for r in self.conn.execute("SELECT * FROM loans"):
            e = entry(r["merchant"])
            e.update(opening=r["opening"], written_off=r["written_off"], note=r["note"])
        for e in out.values():
            e["paid_out"], e["received"] = round2(e["paid_out"]), round2(e["received"])
            e["balance"] = round2(e["opening"] + e["paid_out"] - e["received"] - e["written_off"]) + 0.0  # no -0.0
        return sorted(out.values(), key=lambda e: (e["merchant"] == "", e["merchant"].casefold()))

    def get_loan_names(self, person):
        """The merchant names of a person's loan rows as written ("Sahar", "sahar "): the Loans
        window counts them as one person. [""] for the rows with no person."""
        key = (person or "").strip().casefold()
        if not key:
            return [""]
        rows = self.conn.execute(f"SELECT DISTINCT merchant FROM transactions WHERE transfer_status = '{TRANSFER_LOAN}' "
                                 "AND merchant IS NOT NULL").fetchall()
        return [r[0] for r in rows if r[0].strip().casefold() == key] or [person]

    def get_loan_totals(self):
        """(you owe, owed to you), both positive."""
        loans = self.get_loans()
        return (round2(-sum(e["balance"] for e in loans if e["balance"] < 0)),
                round2(sum(e["balance"] for e in loans if e["balance"] > 0)))

    def _loan_row(self, merchant):
        merchant = (merchant or "").strip()
        if not merchant:
            raise ValueError("A loan needs a person (the merchant).")
        self.conn.execute("INSERT OR IGNORE INTO loans(merchant) VALUES (?)", (merchant,))
        return merchant

    @atomic
    def set_loan_opening(self, merchant, opening, note=None):
        """The balance before your records (> 0: they owed you; < 0: you owed them)."""
        merchant = self._loan_row(merchant)
        self.conn.execute("UPDATE loans SET opening=?, note=? WHERE merchant=?",
                          (round2(opening), (note or "").strip() or None, merchant))

    @atomic
    def settle_loan(self, merchant, note=None):
        """Mark a loan settled: what is left of it is written off (no transaction is made).
        Returns the amount written off."""
        e = next((e for e in self.get_loans() if e["merchant"].casefold() == (merchant or "").strip().casefold()), None)
        if e is None or not e["balance"]:
            return 0.0
        merchant = self._loan_row(e["merchant"])
        self.conn.execute("UPDATE loans SET written_off = written_off + ?, note=COALESCE(?, note) WHERE merchant=?",
                          (e["balance"], note, merchant))
        return e["balance"]

    @atomic
    def unsettle_loan(self, merchant):
        self.conn.execute("UPDATE loans SET written_off = 0 WHERE merchant=?", ((merchant or "").strip(),))

    @atomic
    def make_loan(self, tx_ids, merchant=None):
        """Turn income and expense rows into Transfer › Loans rows, keeping the money's direction
        (an income, or a negative expense, is money in), the account and the amount: account
        balances do not change. ``merchant``: the person, for rows that have none (or all of
        them). Split rows and transfers are refused. Returns how many were changed."""
        cat = self.loans_category()
        if cat is None:
            self._seed_loans()
            cat = self.loans_category()
        sub_id = self.uncategorized_subcategory(cat["id"])["id"]
        transfer_id = self.get_type_id("Transfer")
        rows = [self.conn.execute(
            """SELECT t.*, ty.name AS type_name FROM transactions t LEFT JOIN types ty ON ty.id = t.type_id
               WHERE t.id=?""", (i,)).fetchone() for i in tx_ids]
        for r in rows:
            if r is None:
                raise ValueError("A transaction is missing.")
            if not r["type_name"] or not ("Income" in r["type_name"] or "Expense" in r["type_name"]):
                raise ValueError("Only income and expense rows can be made loans.")
            if self.conn.execute("SELECT 1 FROM transaction_splits WHERE transaction_id=?", (r["id"],)).fetchone():
                raise ValueError("A split transaction can't be a loan: join it again first.")
            if not r["account_id"]:
                raise ValueError("A transaction with no account can't be a loan.")
            if not ((merchant or "").strip() or (r["merchant"] or "").strip()):
                raise ValueError("Each loan needs a person: give the merchant.")
        for r in rows:
            money_in = ("Income" in r["type_name"]) == (r["amount"] >= 0)
            self.conn.execute(
                """UPDATE transactions SET type_id=?, category_id=?, subcategory_id=?, amount=?,
                       account_id=?, to_account_id=?, merchant=? WHERE id=?""",
                (transfer_id, cat["id"], sub_id, round2(abs(r["amount"])),
                 None if money_in else r["account_id"], r["account_id"] if money_in else None,
                 (merchant or "").strip() or r["merchant"], r["id"]))
        return len(rows)

    def get_categories_for_merchant(self, merchant, type_name):
        """The categories this merchant's transactions of ``type_name`` are in, most used first
        (Uncategorized left out): suggested first when choosing a category."""
        if not (merchant or "").strip():
            return []
        rows = self.conn.execute("""
            SELECT c.name, COUNT(*) AS n FROM tx_lines t
                 JOIN categories c ON c.id = t.category_id
                 JOIN types ty ON ty.id = t.type_id
            WHERE t.merchant = ? COLLATE NOCASE AND ty.name = ? AND c.name <> ?
            GROUP BY c.name ORDER BY n DESC, c.name""", (merchant.strip(), type_name, UNCATEGORIZED_CAT)).fetchall()
        return [r["name"] for r in rows]

    def merchant_categories(self, merchant, type_name):
        """What this merchant's transactions of ``type_name`` were given before, as suggestions:
        [{category_id, subcategory_id, category, subcategory, count, total, last}] (split parts in
        their own category; Uncategorized left out). Most used first, but the one used last
        comes first when it is not among the three most used: the next one is often the same."""
        if not (merchant or "").strip() or not type_name:
            return []
        rows = [dict(r) for r in self.conn.execute("""
            SELECT t.category_id, t.subcategory_id, c.name AS category, s.name AS subcategory,
                   COUNT(DISTINCT t.id) AS count, SUM(t.amount) AS total, MAX(t.date) AS last
            FROM tx_lines t JOIN categories c ON c.id = t.category_id
                 JOIN types ty ON ty.id = t.type_id
                 LEFT JOIN subcategories s ON s.id = t.subcategory_id
            WHERE TRIM(t.merchant) = ? COLLATE NOCASE AND ty.name = ? AND c.name <> ?
            GROUP BY t.category_id, t.subcategory_id""",
            (merchant.strip(), type_name, UNCATEGORIZED_CAT))]
        for r in rows:
            r["total"] = round2(r["total"] or 0)
        rows.sort(key=lambda r: (-r["count"], r["category"].casefold(), (r["subcategory"] or "").casefold()))
        latest = max(rows, key=lambda r: r["last"] or "", default=None)
        if latest is not None and rows.index(latest) >= 3:
            rows.remove(latest)
            rows.insert(0, latest)
        return rows

    @atomic
    def make_rule_merchant_only(self, rule_id):
        """The rule sets only the merchant from now on: you choose each transaction's category."""
        cat, sub = self.get_uncategorized_ids()
        self.conn.execute("UPDATE import_mappings SET category_id = ?, subcategory_id = ? WHERE id = ?",
                          (cat, sub, rule_id))

    def get_to_review_count(self):
        """Income and expense transactions with no category (all time): the "To review" list."""
        cat_id, _ = self.get_uncategorized_ids()
        return self.conn.execute("""
            SELECT COUNT(DISTINCT t.id) FROM tx_lines t JOIN types ty ON ty.id = t.type_id
            WHERE (t.category_id = ? OR t.category_id IS NULL)
              AND (ty.name LIKE '%Income%' OR ty.name LIKE '%Expense%')""", (cat_id,)).fetchone()[0]

    def rule_winners(self):
        """{transaction id: the id of the rule that recognises and wins it now}, as lookup_mapping
        ranks them (what an import would give it today); split ones too, those no rule
        recognises left out. Which rule a transaction came with is not kept: this is how to
        tell. Kept until the next change."""
        cached = self._cache.get("rule_winners")
        if cached and cached[0] == self._data_version:
            return cached[1]
        sets = self._rule_account_sets()
        rules = {}

        def words(pattern):  # every word of every term must be in the text: a quick test before the real one
            return [w.lower() for term in (pattern or "").split("|") for w in term.split()]
        for r in self.conn.execute("SELECT id, type_id, name, memorandum FROM import_mappings"):
            rules.setdefault(r["type_id"], []).append((r, words(r["name"]), words(r["memorandum"])))
        out = {}
        for t in self.conn.execute("""SELECT id, type_id, COALESCE(account_id, to_account_id) AS account_id, name,
                                             memorandum FROM transactions"""):
            best = None
            name, memo = t["name"] or "", t["memorandum"] or ""
            quick = name.isascii() and memo.isascii()  # lower() is what IGNORECASE compares only there
            name_low, memo_low = name.lower(), memo.lower()
            for r, name_words, memo_words in rules.get(t["type_id"], ()):
                accounts = sets.get(r["id"], frozenset())
                if accounts and t["account_id"] not in accounts:
                    continue
                if quick and (any(w not in name_low for w in name_words) or any(w not in memo_low for w in memo_words)):
                    continue
                name_len = rule_match_length(t["name"], r["name"])
                memo_len = rule_match_length(t["memorandum"], r["memorandum"])
                if name_len is None or memo_len is None:
                    continue
                key = rule_rank(name_len + memo_len, accounts, r["id"])
                if best is None or key > best:
                    best = key
            if best is not None:
                out[t["id"]] = best[3]
        self._cache["rule_winners"] = (self._data_version, out)
        return out

    def rule_transaction_ids(self, rule_ids):
        """The transactions these rules recognise and win now (rule_winners), whatever merchant
        they have now."""
        rule_ids = set(rule_ids or ())
        return [t for t, r in self.rule_winners().items() if r in rule_ids]

    def merchant_rule_counts(self, merchant):
        """For Manage › Merchants: ({rule id: how many transactions it wins}, for the merchant's
        rules) and {total: its transactions, from_rules: won by its rules, none: by no rule (set
        by hand), other_rule: by another merchant's rule, elsewhere: won by its rules but with
        another merchant now}."""
        rule_ids = {r["id"] for r in self.get_rules(merchant)}
        winners = self.rule_winners()
        counts = {i: 0 for i in rule_ids}
        for rule in winners.values():
            if rule in counts:
                counts[rule] += 1
        mine = {r[0] for r in self.conn.execute(
            "SELECT id FROM transactions WHERE IFNULL(TRIM(merchant), '') = ?", ((merchant or "").strip(),))}
        from_rules = sum(1 for t in mine if winners.get(t) in rule_ids)
        none = sum(1 for t in mine if t not in winners)
        won = sum(counts.values())
        return counts, {"total": len(mine), "from_rules": from_rules, "none": none,
                        "other_rule": len(mine) - from_rules - none, "elsewhere": won - from_rules}

    def lookup_mapping(self, type_name, account_name, name=None, memorandum=None, with_rank=False):
        """The rule for a transaction, or None.

        A rule's name and memo patterns are terms separated by ``|``; all of them must appear
        as whole words (case-insensitive), so "Ali" matches "E-TRANSFER ALI" and "ALI MOHAMMAD"
        but not "NATALIE". When several rules match, the most specific wins (rule_rank): the most
        matched text, then a rule for fewer accounts (one for all accounts last), then the newest.
        The rule comes with ``account_ids``, the set of its accounts (empty: all). ``with_rank``:
        (rule, its rule_rank), to compare rules of different types (find_rule).
        """
        type_id = self.get_type_id(type_name) if type_name else None
        account_id = None
        if account_name:
            acc = self.get_account_by_name(account_name)
            account_id = acc["id"] if acc else None
        sets = self._rule_account_sets()
        best, best_key = None, None
        for row in self.conn.execute("SELECT * FROM import_mappings WHERE type_id = ?", (type_id,)):
            accounts = sets.get(row["id"], frozenset())
            if accounts and account_id not in accounts:
                continue
            name_len = rule_match_length(name, row["name"])
            memo_len = rule_match_length(memorandum, row["memorandum"])
            if name_len is None or memo_len is None:
                continue
            key = rule_rank(name_len + memo_len, accounts, row["id"])
            if best_key is None or key > best_key:
                best, best_key = {**dict(row), "account_ids": accounts}, key
        return (best, best_key) if with_rank else best

    # ── Dashboard / Analytics ─────────────────────────────────────
    @staticmethod
    def _month_range_dates(from_year, from_month, to_year, to_month):
        """Returns (from_date_str, to_date_str) for a month range."""
        from_str = f"{int(from_year):04d}-{MONTH_NUM.get(from_month, 1):02d}-01"
        last_day = calendar.monthrange(int(to_year), MONTH_NUM.get(to_month, 12))[1]
        to_str = f"{int(to_year):04d}-{MONTH_NUM.get(to_month, 12):02d}-{last_day:02d}"
        return from_str, to_str

    def get_dashboard_summary(self, from_year, from_month, to_year, to_month):
        from_str, to_str = self._month_range_dates(from_year, from_month, to_year, to_month)
        row = self.conn.execute("""
                                SELECT SUM(CASE WHEN ty.name LIKE '%Income%' THEN t.amount ELSE 0 END)  AS income,
                                       SUM(CASE WHEN ty.name LIKE '%Expense%' THEN t.amount ELSE 0 END) AS expense,
                                       COUNT(*)                                                         AS tx_count
                                FROM transactions t
                                         LEFT JOIN types ty ON t.type_id = ty.id
                                WHERE t.date BETWEEN ? AND ?
                                """, (from_str, to_str)).fetchone()

        income = round2(row["income"] or 0)
        expense = round2(row["expense"] or 0)
        return {
            "income": income,
            "expense": expense,
            "net": round2(income - expense),
            "tx_count": row["tx_count"] or 0,
        }

    def uncategorized_subcategory(self, category_id):
        """The "Uncategorized" sub-category of a category (category known, sub-category not yet),
        created the first time it is needed."""
        sub = self.get_subcategory_by_name(UNCATEGORIZED_SUB, category_id)
        if not sub:
            self.add_subcategory(UNCATEGORIZED_SUB, category_id)
            sub = self.get_subcategory_by_name(UNCATEGORIZED_SUB, category_id)
        return sub

    def get_uncategorized_overview(self):
        """All-time Income/Expense transactions without a (sub-)category, grouped.

        Returns rows of {kind: "Income"|"Expense", type, category, count, total}; ``category`` is
        "Uncategorized" for fully uncategorized rows, else the category whose sub-category is
        "Uncategorized".
        """
        rows = self.conn.execute("""
            SELECT CASE WHEN ty.name LIKE '%Income%' THEN 'Income' ELSE 'Expense' END AS kind,
                   ty.name AS type, c.name AS category, COUNT(DISTINCT t.id) AS count, SUM(t.amount) AS total
            FROM tx_lines t
            JOIN types ty ON t.type_id = ty.id
            JOIN categories c ON t.category_id = c.id
            LEFT JOIN subcategories s ON t.subcategory_id = s.id
            WHERE (ty.name LIKE '%Income%' OR ty.name LIKE '%Expense%')
              AND (c.name = :uncat OR s.name = :uncat OR t.subcategory_id IS NULL)
            GROUP BY kind, ty.name, c.name
            ORDER BY kind DESC, c.name <> :uncat, c.name
        """, {"uncat": UNCATEGORIZED_SUB}).fetchall()
        return [{**dict(r), "total": round2(r["total"] or 0)} for r in rows]

    def get_unmatched_transfer_overview(self):
        """All-time transfers still waiting for their other side, per account.

        Returns rows of {account, direction: "Outgoing"|"Incoming", type, category, count, total}.
        """
        rows = self.conn.execute("""
            SELECT COALESCE(a.name, ta.name) AS account,
                   CASE WHEN t.account_id IS NOT NULL THEN 'Outgoing' ELSE 'Incoming' END AS direction,
                   ty.name AS type, c.name AS category, COUNT(*) AS count, SUM(t.amount) AS total
            FROM transactions t
            JOIN types ty ON t.type_id = ty.id
            LEFT JOIN categories c ON t.category_id = c.id
            LEFT JOIN accounts a ON t.account_id = a.id
            LEFT JOIN accounts ta ON t.to_account_id = ta.id
            WHERE ty.name LIKE '%Transfer%'
              AND (t.transfer_status = :unmatched
                   OR (t.transfer_status IS NULL AND (t.account_id IS NULL OR t.to_account_id IS NULL)))
            GROUP BY account, direction, ty.name, c.name
            ORDER BY account, direction DESC, c.name
        """, {"unmatched": TRANSFER_UNMATCHED}).fetchall()
        return [{**dict(r), "total": round2(r["total"] or 0)} for r in rows]

    def get_uncategorized_count(self, from_year, from_month, to_year, to_month):
        from_str, to_str = self._month_range_dates(from_year, from_month, to_year, to_month)
        cat_id, _ = self.get_uncategorized_ids()
        row = self.conn.execute("""
                                SELECT COUNT(DISTINCT t.id) AS cnt
                                FROM tx_lines t
                                         LEFT JOIN types ty ON t.type_id = ty.id
                                WHERE t.date BETWEEN ? AND ?
                                  AND t.category_id = ?
                                  AND (ty.name LIKE '%Income%' OR ty.name LIKE '%Expense%')
                                """, (from_str, to_str, cat_id)).fetchone()
        return row["cnt"] if row else 0

    def get_unmatched_transfer_count(self, from_year, from_month, to_year, to_month):
        from_str, to_str = self._month_range_dates(from_year, from_month, to_year, to_month)
        row = self.conn.execute("""
                                SELECT COUNT(*) AS cnt
                                FROM transactions t
                                WHERE t.date BETWEEN ? AND ?
                                  AND t.transfer_status = ?
                                """, (from_str, to_str, TRANSFER_UNMATCHED)).fetchone()
        return row["cnt"] if row else 0

    def get_monthly_summary_for_range(self, from_year, from_month, to_year, to_month):
        from_str, to_str = self._month_range_dates(from_year, from_month, to_year, to_month)
        rows = self.conn.execute("""
                                 SELECT strftime('%Y', t.date) AS year,
                strftime('%m', t.date) AS month_num,
                SUM(CASE WHEN ty.name LIKE '%Income%'  THEN t.amount ELSE 0 END) AS income,
                SUM(CASE WHEN ty.name LIKE '%Expense%' THEN t.amount ELSE 0 END) AS expense
                                 FROM transactions t
                                     LEFT JOIN types ty
                                 ON t.type_id = ty.id
                                 WHERE t.date BETWEEN ?
                                   AND ?
                                   AND (ty.name LIKE '%Income%'
                                    OR ty.name LIKE '%Expense%')
                                 GROUP BY year, month_num
                                 ORDER BY year, month_num
                                 """, (from_str, to_str)).fetchall()

        result = {}
        for r in rows:
            y = int(r["year"])
            m = MONTHS_ORDER[int(r["month_num"]) - 1]
            result[(y, m)] = {
                "income": round2(r["income"] or 0),
                "expense": round2(r["expense"] or 0),
            }
        return result

    def get_category_totals_for_range(self, from_year, from_month, to_year, to_month):
        from_str, to_str = self._month_range_dates(from_year, from_month, to_year, to_month)
        return self.conn.execute("""
                                 SELECT c.name AS category, ty.name AS type_name, SUM(t.amount) AS total
                                 FROM tx_lines t
                                          JOIN categories c ON t.category_id = c.id
                                          LEFT JOIN types ty ON t.type_id = ty.id
                                 WHERE t.date BETWEEN ? AND ?
                                   AND (ty.name LIKE '%Income%' OR ty.name LIKE '%Expense%')
                                 GROUP BY c.name, ty.name
                                 HAVING total > 0
                                 ORDER BY total DESC
                                 """, (from_str, to_str)).fetchall()

    def get_latest_account_balances(self, visible_only=False):
        snapshots, _ = self.get_account_monthly_balance()
        if not snapshots:
            return {}
        latest_period = sorted(
            snapshots.keys(),
            key=lambda ym: (ym[0], MONTH_NUM.get(ym[1], 0))
        )[-1]
        balances = snapshots[latest_period]
        if visible_only:
            visible_ids = {a["id"] for a in self.get_accounts(visible_only=True)}
            balances = {aid: bal for aid, bal in balances.items() if aid in visible_ids}
        return {aid: round2(bal) for aid, bal in balances.items()}

    def balance_breakdown(self):
        """How the balance of all accounts comes from the transactions (Balance Check):
        {spent: expenses − income of all of them (the Merchants' Total), no_account / no_date:
        income − expenses not in any balance (no account, or no date; undated_transfers: how
        many transfers have no date, also in none), between: moved between two
        of your accounts, transfers: {category: {"in", "out"}} for transfers with one side only
        (money from or to outside; Loans among them), accounts: {id: {name, income, expense, in,
        out, balance}}, computed: the sum of it all, balance: the Total Balance shown}."""
        accounts = {a["id"]: {"name": a["name"], "income": 0.0, "expense": 0.0, "in": 0.0, "out": 0.0}
                    for a in self.get_accounts()}
        spent = no_account = no_date = between = 0.0
        undated_transfers = 0
        transfers = {}
        for r in self.conn.execute("""
                SELECT t.date, t.account_id, t.to_account_id, t.amount, ty.name AS type, c.name AS category
                FROM transactions t LEFT JOIN types ty ON ty.id = t.type_id
                LEFT JOIN categories c ON c.id = t.category_id"""):
            kind, amount = r["type"] or "", r["amount"] or 0.0
            aid, taid = r["account_id"], r["to_account_id"]
            if "Income" in kind or "Expense" in kind:
                net = amount if "Income" in kind else -amount  # what it adds to a balance
                spent -= net
                if not aid:
                    no_account += net
                elif not r["date"]:
                    no_date += net
                else:
                    accounts.setdefault(aid, {"name": "?", "income": 0.0, "expense": 0.0, "in": 0.0, "out": 0.0})
                    accounts[aid]["income" if "Income" in kind else "expense"] += amount
            elif "Transfer" in kind:
                if not r["date"]:  # in no balance, and not in the sums below either
                    undated_transfers += 1
                    continue
                for side, key in ((aid, "out"), (taid, "in")):
                    if side:
                        accounts.setdefault(side, {"name": "?", "income": 0.0, "expense": 0.0, "in": 0.0, "out": 0.0})
                        accounts[side][key] += amount
                if aid and taid:
                    between += amount
                elif aid or taid:
                    t = transfers.setdefault(r["category"] or "(no category)", {"in": 0.0, "out": 0.0})
                    t["in" if taid else "out"] += amount
        balances = self.get_latest_account_balances()
        for aid, a in accounts.items():
            for key in ("income", "expense", "in", "out"):
                a[key] = round2(a[key])
            a["balance"] = balances.get(aid, 0.0)
        transfers = {k: {"in": round2(v["in"]), "out": round2(v["out"])} for k, v in sorted(transfers.items())}
        computed = -spent - no_account - no_date + sum(v["in"] - v["out"] for v in transfers.values())
        # the line under Manage › Merchants counts types as SQL's LIKE does (any letter case,
        # Expense first): with an odd type name the two could differ, so it is given as it is
        merchants_total = self.conn.execute("""
            SELECT SUM(CASE WHEN ty.name LIKE '%Expense%' THEN t.amount
                            WHEN ty.name LIKE '%Income%' THEN -t.amount ELSE 0 END)
            FROM transactions t LEFT JOIN types ty ON ty.id = t.type_id""").fetchone()[0] or 0
        return {"spent": round2(spent), "merchants_total": round2(merchants_total),
                "no_account": round2(no_account), "no_date": round2(no_date),
                "between": round2(between), "transfers": transfers, "accounts": accounts,
                "undated_transfers": undated_transfers,
                "computed": round2(computed), "balance": self.get_current_total_balance()}

    def get_current_total_balance(self):
        return round2(sum(self.get_latest_account_balances().values()))

    def get_monthly_category_totals(self, year_from, month_from, year_to, month_to,
                                    type_filter="Expense",
                                    account_names=None,
                                    category_name=None,
                                    group_by="category"):
        if group_by not in ("category", "subcategory"):
            group_by = "category"

        key_expr = "c.name" if group_by == "category" else "COALESCE(s.name, '(No Sub-Category)')"
        from_str, to_str = self._month_range_dates(year_from, month_from, year_to, month_to)

        q = f"""
            SELECT strftime('%Y', t.date) AS year,
                   strftime('%m', t.date) AS month_num,
                   {key_expr} AS k, SUM(t.amount) AS total
            FROM tx_lines t
            LEFT JOIN categories c ON t.category_id = c.id
            LEFT JOIN subcategories s ON t.subcategory_id = s.id
            LEFT JOIN types ty ON t.type_id = ty.id
            LEFT JOIN accounts a ON t.account_id = a.id
            LEFT JOIN accounts ta ON t.to_account_id = ta.id
            WHERE ty.name LIKE ?
              AND t.date BETWEEN ? AND ?
        """
        params = [f"%{type_filter}%", from_str, to_str]

        if account_names:
            placeholders = ",".join("?" * len(account_names))
            q += f" AND (a.name IN ({placeholders}) OR ta.name IN ({placeholders}))"
            params += account_names + account_names

        if category_name:
            q += " AND c.name = ?"
            params.append(category_name)

        q += f" GROUP BY year, month_num, {key_expr}"

        rows = self.conn.execute(q, params).fetchall()
        result = {}
        for r in rows:
            y = int(r["year"])
            m = MONTHS_ORDER[int(r["month_num"]) - 1]
            key = (y, m)
            if key not in result:
                result[key] = {}
            result[key][r["k"]] = r["total"] or 0
        return result

    def get_period_totals_by_group(self, from_year, from_month, to_year, to_month,
                                   type_filter, account_names=None,
                                   category_name=None, group_by="category"):
        if group_by not in ("category", "subcategory"):
            group_by = "category"

        key_expr = "c.name" if group_by == "category" else "COALESCE(s.name, '(No Sub-Category)')"
        from_str, to_str = self._month_range_dates(from_year, from_month, to_year, to_month)

        q = f"""
            SELECT {key_expr} AS k, SUM(t.amount) AS total
            FROM tx_lines t
            LEFT JOIN categories c ON t.category_id = c.id
            LEFT JOIN subcategories s ON t.subcategory_id = s.id
            LEFT JOIN types ty ON t.type_id = ty.id
            LEFT JOIN accounts a ON t.account_id = a.id
            LEFT JOIN accounts ta ON t.to_account_id = ta.id
            WHERE ty.name LIKE ?
              AND t.date BETWEEN ? AND ?
        """
        params = [f"%{type_filter}%", from_str, to_str]

        if account_names:
            ph = ",".join("?" * len(account_names))
            q += f" AND (a.name IN ({ph}) OR ta.name IN ({ph}))"
            params += account_names + account_names

        if category_name:
            q += " AND c.name = ?"
            params.append(category_name)

        q += f" GROUP BY {key_expr} HAVING ROUND(total, 2) <> 0 ORDER BY total DESC"  # negative: money back
        rows = self.conn.execute(q, params).fetchall()
        return {r["k"]: round2(r["total"] or 0) for r in rows if r["k"]}

    def get_account_monthly_balance(self):
        """Running balance per account at the end of every month, starting from 0.

        Every month from the first transaction to the last has an entry (a month without
        transactions repeats the balances before it). One pass over the transactions, and
        cached until the next change to the database: three tabs ask for it on each refresh.
        """
        cached = self._cache.get("monthly_balance")
        if cached and cached[0] == self._data_version:
            return cached[1]
        rows = self.conn.execute("""
            SELECT t.date, t.account_id, t.to_account_id, t.amount, ty.name AS type_name
            FROM transactions t LEFT JOIN types ty ON t.type_id = ty.id
            WHERE t.date IS NOT NULL
            ORDER BY t.date
        """).fetchall()
        accounts = {a["id"]: a["name"] for a in self.get_accounts()}
        running = {aid: 0.0 for aid in accounts}
        snapshots = {}

        def close_months(until):  # snapshot every month before ``until`` (year, month_num)
            nonlocal current
            while current is not None and current < until:
                y, mn = current
                snapshots[(y, MONTHS_ORDER[mn - 1])] = {aid: round2(bal) for aid, bal in running.items()}
                current = (y + 1, 1) if mn == 12 else (y, mn + 1)

        current = None
        for r in rows:
            month = (int(r["date"][:4]), int(r["date"][5:7]))
            if current is None:
                current = month
            close_months(month)
            type_name = r["type_name"] or ""
            aid, taid, total = r["account_id"], r["to_account_id"], r["amount"] or 0
            if "Income" in type_name:
                if aid: running[aid] = running.get(aid, 0) + total
            elif "Expense" in type_name:
                if aid: running[aid] = running.get(aid, 0) - total
            elif "Transfer" in type_name:
                if aid: running[aid] = running.get(aid, 0) - total
                if taid: running[taid] = running.get(taid, 0) + total
        if current is not None:
            last = current
            close_months((last[0] + 1, 1) if last[1] == 12 else (last[0], last[1] + 1))

        self._cache["monthly_balance"] = (self._data_version, (snapshots, accounts))
        return snapshots, accounts

    def get_categories_in_month_range(self, from_year, from_month, to_year, to_month,
                                      type_filter, account_names=None):
        from_str, to_str = self._month_range_dates(from_year, from_month, to_year, to_month)
        q = """
            SELECT c.name
            FROM tx_lines t
            JOIN categories c ON t.category_id = c.id
            LEFT JOIN types ty ON t.type_id = ty.id
            LEFT JOIN accounts a ON t.account_id = a.id
            LEFT JOIN accounts ta ON t.to_account_id = ta.id
            WHERE ty.name LIKE ?
              AND t.date BETWEEN ? AND ?
        """
        params = [f"%{type_filter}%", from_str, to_str]

        if account_names:
            ph = ",".join("?" * len(account_names))
            q += f" AND (a.name IN ({ph}) OR ta.name IN ({ph}))"
            params += account_names + account_names

        q += " GROUP BY c.name HAVING ROUND(SUM(t.amount), 2) <> 0 ORDER BY c.name"
        rows = self.conn.execute(q, params).fetchall()
        return [r["name"] for r in rows]

    def months_with_data(self):
        """{"2026-09", …}: the months that have transactions (Custom's months and years)."""
        return {r[0] for r in self.conn.execute("SELECT DISTINCT substr(date, 1, 7) FROM transactions")}

    def get_data_date_range(self):
        row = self.conn.execute("""
                                SELECT MIN(date) as min_date, MAX(date) as max_date
                                FROM transactions
                                """).fetchone()
        today = _date.today()
        if not row or not row["min_date"]:
            return today, today
        return _date.fromisoformat(row["min_date"]), _date.fromisoformat(row["max_date"])

    # ── Export from xlsx ──────────────────────────────────────────
    def export_to_xlsx(self, path, filters=None, rows=None):
        """Write transactions to an Excel file: ``rows`` as given (e.g. the table's rows in
        their on-screen order), or those matching ``filters``."""
        rows = self.get_transactions(filters) if rows is None else rows
        data = []
        for whole in rows:
            parts = (whole["parts"] if "parts" in whole.keys() else None) or [None]
            for n, part in enumerate(parts, start=1):  # a split transaction: one line per part
                r = dict(whole)
                if part:
                    tags = self._tx_tags(whole["id"]) + list(part.get("tags") or [])  # its own and the part's
                    r.update(amount=part["amount"], category=part["category"], subcategory=part["subcategory"],
                             note=part["note"] or whole["note"],
                             tags=", ".join(sorted(dict.fromkeys(tags), key=str.casefold)))
                data.append(self._export_line(r, f"{n} of {len(parts)}" if part else ""))
        pd.DataFrame(data).to_excel(path, index=False)

    def _tag_id(self, name):
        """The id of the tag ``name``, in any letter case (made when there is none)."""
        key = name.casefold()
        found = next((r["id"] for r in self.conn.execute("SELECT id, name FROM tags") if r["name"].casefold() == key),
                     None)
        if found is None:
            found = self.conn.execute("INSERT INTO tags(name) VALUES(?)", (name,)).lastrowid
        return found

    def _tx_tags(self, tx_id):
        return [r[0] for r in self.conn.execute(
            "SELECT tg.name FROM transaction_tags tt JOIN tags tg ON tg.id = tt.tag_id WHERE tt.transaction_id = ?",
            (tx_id,))]

    @staticmethod
    def _export_line(r, split):
        y, m, d = _date_str_to_parts(r["date"])
        return {
                "Date": r["date"],
                "Year": y, "Month": m, "Day": d,
                "Type": r["type"],
                "Account": r["account"],
                "To Account": r["to_account"] or "",
                "Amount": r["amount"],
                "Merchant": (r["merchant"] if "merchant" in r.keys() else "") or "",
                "Sub-Category": r["subcategory"],
                "Category": r["category"],
                "Name": r["name"] or "",
                "Memorandum": r["memorandum"] or "",
                "Note": (r["note"] if "note" in r.keys() else "") or "",
                "Description": r["description"] or "",
                "Status": r["transfer_status"] or "",
                "Tags": r["tags"] if "tags" in r.keys() else "",
                "FITID": r["fitid"] or "",
                "Split": split,
            }

    # ── Manage dialog helpers ─────────────────────────────────────
    def get_transaction_count_for_account(self, account_id):
        return self.conn.execute(
            "SELECT COUNT(*) FROM transactions WHERE account_id=? OR to_account_id=?",
            (account_id, account_id)
        ).fetchone()[0]

    def get_account_name_by_id(self, account_id):
        row = self.conn.execute(
            "SELECT name FROM accounts WHERE id=?", (account_id,)
        ).fetchone()
        return row["name"] if row else None

    def get_account_with_bank_by_id(self, account_id):
        acc = self.conn.execute(
            "SELECT * FROM accounts WHERE id=?", (account_id,)
        ).fetchone()
        bank = self.conn.execute(
            "SELECT * FROM account_ids WHERE account_id=?", (account_id,)
        ).fetchone()
        return acc, bank

    @atomic
    def delete_account_id_by_account(self, account_id):
        self.conn.execute(
            "DELETE FROM account_ids WHERE account_id=?", (account_id,)
        )

    def get_account_color_by_id(self, account_id):
        row = self.conn.execute(
            "SELECT color FROM accounts WHERE id=?", (account_id,)
        ).fetchone()
        return row["color"] if row else None

    def line_totals(self, column):
        """{id: the sum of the amounts} by type, category or sub-category (``column``: "type_id",
        "category_id" or "subcategory_id"), all dates, each part of a split transaction in its own."""
        if column not in ("type_id", "category_id", "subcategory_id"):
            raise ValueError(column)
        return {r[0]: round2(r[1] or 0) for r in self.conn.execute(
            f"SELECT {column}, SUM(amount) FROM tx_lines GROUP BY {column}")}

    def get_transaction_count_for_type(self, type_id):
        return self.conn.execute(
            "SELECT COUNT(*) FROM transactions WHERE type_id=?", (type_id,)
        ).fetchone()[0]

    def get_rule_count_for_type(self, type_id):
        return self.conn.execute("""
                                 SELECT COUNT(*)
                                 FROM import_mappings m
                                          JOIN subcategories s ON m.subcategory_id = s.id
                                          JOIN categories c ON s.category_id = c.id
                                 WHERE c.type_id = ?
                                 """, (type_id,)).fetchone()[0]

    def get_category_count_for_type(self, type_id):
        return self.conn.execute(
            "SELECT COUNT(*) FROM categories WHERE type_id=?", (type_id,)
        ).fetchone()[0]

    def get_transaction_count_for_category(self, category_id):
        return self.conn.execute(
            "SELECT COUNT(DISTINCT id) FROM tx_lines WHERE category_id=?", (category_id,)
        ).fetchone()[0]

    def get_rule_count_for_category(self, category_id):
        return self.conn.execute("""
                                 SELECT COUNT(*)
                                 FROM import_mappings m
                                          JOIN subcategories s ON m.subcategory_id = s.id
                                 WHERE s.category_id = ?
                                 """, (category_id,)).fetchone()[0]

    def no_category(self, type_id):
        """A type's transactions with no category (Uncategorized, which belongs to no type):
        {category: that row, count, total, rules}, each part of a split one in its own."""
        cat = self.conn.execute("SELECT * FROM categories WHERE name=? AND type_id IS NULL",
                                (UNCATEGORIZED_CAT,)).fetchone()
        if cat is None:
            return None
        n, total = self.conn.execute("SELECT COUNT(DISTINCT id), SUM(amount) FROM tx_lines "
                                     "WHERE category_id=? AND type_id=?", (cat["id"], type_id)).fetchone()
        rules = self.conn.execute("SELECT COUNT(*) FROM import_mappings WHERE category_id=? AND type_id=?",
                                  (cat["id"], type_id)).fetchone()[0]
        return {"category": cat, "count": n or 0, "total": round2(total or 0), "rules": rules}

    def get_subcategory_count_for_category(self, category_id):
        return self.conn.execute(
            "SELECT COUNT(*) FROM subcategories WHERE category_id=?", (category_id,)
        ).fetchone()[0]

    def get_transaction_count_for_subcategory(self, subcategory_id):
        return self.conn.execute(
            "SELECT COUNT(DISTINCT id) FROM tx_lines WHERE subcategory_id=?", (subcategory_id,)
        ).fetchone()[0]

    def get_merchant_count_for_subcategory(self, subcategory_id):
        """How many merchants (with a name) have transactions here, a split one's part counting
        in its own sub-category."""
        return self.conn.execute(
            "SELECT COUNT(DISTINCT TRIM(merchant)) FROM tx_lines WHERE subcategory_id=? "
            "AND merchant IS NOT NULL AND TRIM(merchant) <> ''", (subcategory_id,)).fetchone()[0]

    def get_rule_count_for_subcategory(self, subcategory_id):
        return self.conn.execute(
            "SELECT COUNT(*) FROM import_mappings WHERE subcategory_id=?", (subcategory_id,)
        ).fetchone()[0]

    def get_rules_for_subcategory(self, subcategory_id):
        """The rules of a sub-category, each with ``accounts`` (its account names; []: all)."""
        return self._with_accounts([dict(r) for r in self.conn.execute(
            "SELECT id, name, memorandum, type_id, subcategory_id, category_id, merchant "
            "FROM import_mappings WHERE subcategory_id = ?", (subcategory_id,))])

    @atomic
    def delete_rule(self, rule_id):
        self.conn.execute("DELETE FROM import_mappings WHERE id=?", (rule_id,))

    @atomic
    def delete_rule_and_save(self, rule_id, type_name, account_name,
                             name, memorandum, subcategory_id, category_id, merchant=None):
        self.conn.execute("DELETE FROM import_mappings WHERE id=?", (rule_id,))
        self.save_mapping(
            type_name=type_name,
            account_name=account_name,
            name=name,
            memorandum=memorandum,
            subcategory_id=subcategory_id,
            category_id=category_id,
            merchant=merchant,
        )

    # ── Tags ──────────────────────────────────────────────────────
    def get_tags(self):
        return self.conn.execute(
            "SELECT id, name FROM tags ORDER BY name"
        ).fetchall()

    @atomic
    def add_tag(self, name):
        try:
            self.conn.execute("INSERT INTO tags(name) VALUES(?)", (name,))
            return True
        except sqlite3.IntegrityError:
            return False

    @atomic
    def rename_tag(self, tag_id, new_name):
        try:
            self.conn.execute("UPDATE tags SET name=? WHERE id=?", (new_name, tag_id))
            return True
        except sqlite3.IntegrityError:
            return False

    @atomic
    def delete_tag(self, tag_id):
        self.conn.execute("DELETE FROM tags WHERE id=?", (tag_id,))

    def get_tags_for_transaction(self, transaction_id):
        return self.conn.execute("""
            SELECT t.id, t.name
            FROM tags t
            JOIN transaction_tags tt ON tt.tag_id = t.id
            WHERE tt.transaction_id = ?
            ORDER BY t.name
        """, (transaction_id,)).fetchall()

    @atomic
    def set_tags_for_transaction(self, transaction_id, tag_ids):
        self.conn.execute(
            "DELETE FROM transaction_tags WHERE transaction_id=?",
            (transaction_id,)
        )
        for tag_id in tag_ids:
            self.conn.execute(
                "INSERT OR IGNORE INTO transaction_tags(transaction_id, tag_id) VALUES(?,?)",
                (transaction_id, tag_id)
            )

    def get_transaction_count_for_tag(self, tag_id):
        """The transactions with the tag, or with a part that has it."""
        return self.conn.execute("""
            SELECT COUNT(*) FROM (SELECT transaction_id FROM transaction_tags WHERE tag_id = ?
                                  UNION
                                  SELECT sp.transaction_id FROM split_tags st
                                  JOIN transaction_splits sp ON sp.id = st.split_id WHERE st.tag_id = ?)""",
            (tag_id, tag_id)).fetchone()[0]