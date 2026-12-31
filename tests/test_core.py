import sqlite3

import pytest
from azrael.core.models import normalize_target_id
from azrael.sqlite.dialect import SqliteDialect
from azrael.sqlite.store import (
    create_and_get_key,
    get_by_lookup,
    get_key,
    get_or_create_by_lookup,
    null_if_blank,
)

_dialect = SqliteDialect()


@pytest.fixture
def db_conn():
    """Provides an in-memory sqlite3 connection with row_factory set."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    yield conn
    conn.close()


@pytest.fixture
def setup_table(db_conn):
    """Sets up a standard users table for testing."""
    db_conn.execute("""
        CREATE TABLE users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE,
            email TEXT
        )
    """)
    db_conn.commit()
    return db_conn


def test_null_if_blank():
    assert null_if_blank(None) is None
    assert null_if_blank("") is None
    assert null_if_blank("   ") is None
    assert null_if_blank("hello") == "hello"
    assert null_if_blank("  world  ") == "world"


def test_get_key(setup_table):
    setup_table.execute(
        "INSERT INTO users (username, email) VALUES (?, ?)",
        ("alice", "alice@example.com"),
    )
    setup_table.commit()

    key = get_key(setup_table, _dialect, "users", ("id",), ("username",), ("alice",))
    assert key == (1,)

    key_none = get_key(setup_table, _dialect, "users", ("id",), ("username",), ("bob",))
    assert key_none is None

    with pytest.raises(ValueError, match="Invalid characters detected"):
        get_key(setup_table, _dialect, "users; DROP TABLE users;--", ("id",), (), ())


def test_get_key_rejects_malicious_column(setup_table):
    # A malicious column name must be rejected in the SELECT list (key_columns)
    # just as a malicious table name is.
    with pytest.raises(ValueError, match="Invalid characters detected"):
        get_key(
            setup_table,
            _dialect,
            "users",
            ("id); DROP TABLE users;--",),
            ("username",),
            ("alice",),
        )

    # ...and in the WHERE clause (where_columns).
    with pytest.raises(ValueError, match="Invalid characters detected"):
        get_key(
            setup_table,
            _dialect,
            "users",
            ("id",),
            ("username; DROP TABLE users;--",),
            ("alice",),
        )


def test_create_and_get_key(setup_table):
    res1 = create_and_get_key(
        setup_table, "users", ("username", "email"), ("charlie", "charlie@example.com")
    )
    assert isinstance(res1, int)
    assert res1 == 1

    res2 = create_and_get_key(
        setup_table,
        "users",
        ("username", "email"),
        ("dan", "dan@example.com"),
        key_columns=("username",),
    )
    assert res2 == "dan"


def test_create_and_get_key_raises_when_composite_key_cannot_be_resolved():
    """Finding #12: composite key_columns absent from columns must raise instead of returning lastrowid."""
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE pair_table (a TEXT, b TEXT, val TEXT)")
    with pytest.raises(ValueError, match="Cannot resolve key_columns"):
        create_and_get_key(
            conn,
            "pair_table",
            ("val",),
            ("only_val",),
            key_columns=("a", "b"),
        )
    conn.close()


def test_get_by_lookup(setup_table):
    setup_table.execute("INSERT INTO users (id, username) VALUES (10, 'frank')")
    setup_table.commit()

    key = get_by_lookup(setup_table, _dialect, "users", ("id",), ("username",), ("frank",))
    assert key == 10


def test_get_or_create_by_lookup(setup_table):
    setup_table.execute("INSERT INTO users (id, username) VALUES (100, 'grace')")
    setup_table.commit()

    res1 = get_or_create_by_lookup(
        setup_table,
        "users",
        ("id",),
        ("username",),
        ("grace",),
        ("username",),
        ("grace",),
    )
    assert res1 == 100

    res2 = get_or_create_by_lookup(
        setup_table,
        "users",
        ("id",),
        ("username",),
        ("heidi",),
        ("username",),
        ("heidi",),
    )
    assert res2 == 101

    row = setup_table.execute("SELECT username FROM users WHERE id=101").fetchone()
    assert row["username"] == "heidi"


# ---------------------------------------------------------------------------
# normalize_target_id hardening (Finding 13)
# ---------------------------------------------------------------------------


class TestNormalizeTargetId:
    """Verify normalize_target_id handles non-string inputs without crashing."""

    def test_none_returns_empty_string(self):
        assert normalize_target_id(None) == ""

    def test_bool_true_returns_empty_string(self):
        assert normalize_target_id(True) == ""

    def test_bool_false_returns_empty_string(self):
        assert normalize_target_id(False) == ""

    def test_integer_coerced_to_string(self):
        assert normalize_target_id(123456) == "123456"

    def test_negative_integer_coerced_to_string(self):
        assert normalize_target_id(-42) == "-42"

    def test_zero_integer_coerced_to_string(self):
        assert normalize_target_id(0) == "0"

    def test_float_coerced_via_str(self):
        assert normalize_target_id(3.14) == "3.14"

    def test_string_stripped(self):
        assert normalize_target_id("  abc  ") == "abc"

    def test_empty_string(self):
        assert normalize_target_id("") == ""

    def test_whitespace_only_string(self):
        assert normalize_target_id("   ") == ""

    def test_normal_string_passthrough(self):
        assert normalize_target_id("ABC123") == "ABC123"

    def test_no_attribute_error_on_int(self):
        """Regression: int TargetID must not raise AttributeError."""
        # The old implementation called (value or "").strip() which would
        # crash on int.  Verify it now returns a clean string instead.
        result = normalize_target_id(99999)
        assert isinstance(result, str)
        assert result == "99999"
