"""Unit tests for Stage 1 T-1.5 test database safety guards and SQL setup."""

from __future__ import annotations

import pytest

from scripts import seed_cleaning_test_db as seeder

_DUMMY_SECRET = "local-unit-test-secret-token"


@pytest.mark.parametrize(
    "env_vars",
    [
        {},
        {"DATABASE_URL": ""},
    ],
)
def test_validate_seed_environment_rejects_missing_database_url(
    monkeypatch: pytest.MonkeyPatch,
    env_vars: dict[str, str],
) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("DIRECT_URL", raising=False)
    for key, value in env_vars.items():
        monkeypatch.setenv(key, value)

    with pytest.raises(seeder.SeedConfigurationError, match="DATABASE_URL"):
        seeder._validate_seed_environment()


@pytest.mark.parametrize(
    "bad_url",
    [
        "not-a-url",
        "mysql://localhost:5432/afaq_test",
        "postgresql:///afaq_test",
        "postgresql://localhost:badport/afaq_test",
        f"postgresql://tester:{_DUMMY_SECRET}@db.prod.example.com:5432/afaq_test",
        f"postgresql://tester:{_DUMMY_SECRET}@10.0.0.12:5432/afaq_test",
        f"postgresql://tester:{_DUMMY_SECRET}@localhost:5432/",
        f"postgresql://tester:{_DUMMY_SECRET}@localhost:5432/afaq/extra_test",
        f"postgresql://tester:{_DUMMY_SECRET}@localhost:5432/afaq",
        f"postgresql://tester:{_DUMMY_SECRET}@localhost:5432/afaq_prod",
        f"postgresql://tester:{_DUMMY_SECRET}@localhost:5432/afaq_test_staging",
    ],
)
def test_validate_seed_environment_rejects_unsafe_or_invalid_urls_without_leaking_credentials(
    monkeypatch: pytest.MonkeyPatch,
    bad_url: str,
) -> None:
    monkeypatch.setenv("DATABASE_URL", bad_url)
    monkeypatch.delenv("DIRECT_URL", raising=False)

    with pytest.raises(seeder.SeedConfigurationError) as exc_info:
        seeder._validate_seed_environment()

    assert _DUMMY_SECRET not in str(exc_info.value)


@pytest.mark.parametrize(
    "direct_url",
    [
        f"postgresql://tester:{_DUMMY_SECRET}@remote.example.com:5432/afaq_test",
        f"postgresql://tester:{_DUMMY_SECRET}@localhost:5432/other_test",
        f"postgresql://tester:{_DUMMY_SECRET}@localhost:5433/afaq_test",
        "postgresql://localhost:5432/afaq_prod",
    ],
)
def test_validate_seed_environment_rejects_remote_or_mismatched_direct_url(
    monkeypatch: pytest.MonkeyPatch,
    direct_url: str,
) -> None:
    monkeypatch.setenv(
        "DATABASE_URL", "postgresql://tester:pw@localhost:5432/afaq_test"
    )
    monkeypatch.setenv("DIRECT_URL", direct_url)

    with pytest.raises(seeder.SeedConfigurationError) as exc_info:
        seeder._validate_seed_environment()

    assert _DUMMY_SECRET not in str(exc_info.value)


@pytest.mark.parametrize(
    ("database_url", "expected_db"),
    [
        ("postgresql://tester:pw@localhost:5432/afaq_test", "afaq_test"),
        ("postgres://tester:pw@127.0.0.1:5432/cleaning_test", "cleaning_test"),
        ("postgresql://tester:pw@[::1]:5432/afaq-ci_test", "afaq-ci_test"),
    ],
)
def test_validate_seed_environment_accepts_loopback_hosts_for_test_databases(
    monkeypatch: pytest.MonkeyPatch,
    database_url: str,
    expected_db: str,
) -> None:
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.delenv("DIRECT_URL", raising=False)

    dsn, db_name = seeder._validate_seed_environment()

    assert db_name == expected_db
    assert dsn == database_url


def test_validate_seed_environment_strips_only_schema_public(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql://tester:pw@localhost:5432/afaq_test?schema=public&sslmode=disable",
    )
    monkeypatch.setenv(
        "DIRECT_URL",
        "postgresql://tester:pw@127.0.0.1:5432/afaq_test?schema=public",
    )

    dsn, db_name = seeder._validate_seed_environment()

    assert db_name == "afaq_test"
    assert dsn == "postgresql://tester:pw@localhost:5432/afaq_test?sslmode=disable"


def test_asyncpg_dsn_rejects_non_public_schema() -> None:
    with pytest.raises(seeder.SeedConfigurationError, match="Non-public"):
        seeder._asyncpg_dsn(
            "postgresql://tester:pw@localhost:5432/afaq_test?schema=custom"
        )


async def test_seed_fails_closed_before_connecting_to_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://tester:pw@remote.host:5432/afaq")

    async def fail_if_called(*args: object, **kwargs: object) -> None:
        raise AssertionError("asyncpg.connect must not be called for unsafe URLs")

    monkeypatch.setattr(seeder.asyncpg, "connect", fail_if_called)

    with pytest.raises(seeder.SeedConfigurationError):
        await seeder.seed()


def test_setup_sql_defines_idempotent_ddl_and_key_tables() -> None:
    sql_text = seeder.SETUP_SQL_PATH.read_text(encoding="utf-8")

    assert "BEGIN;" in sql_text
    assert "COMMIT;" in sql_text
    assert "EXCEPTION WHEN duplicate_object THEN NULL;" in sql_text
    for table_name in (
        "sources",
        "scrape_operations",
        "raw_listings",
        "raw_grant_details",
        "opportunity_cleaning_states",
        "opportunities",
        "cleaning_results",
    ):
        assert f"CREATE TABLE IF NOT EXISTS {table_name}" in sql_text


def test_setup_sql_has_fail_closed_test_database_guard_before_begin_and_ddl() -> None:
    sql_text = seeder.SETUP_SQL_PATH.read_text(encoding="utf-8")

    begin_idx = sql_text.index("BEGIN;")
    guard_preamble = sql_text[:begin_idx]

    assert "current_database()" in guard_preamble
    assert "right(lower(v_db_name), 5) IS DISTINCT FROM '_test'" in guard_preamble
    assert "RAISE EXCEPTION" in guard_preamble
    assert "ILIKE" not in guard_preamble

    for ddl_keyword in ("CREATE TABLE", "CREATE TYPE", "CREATE INDEX"):
        assert ddl_keyword not in guard_preamble


class _RecordingConnection:
    def __init__(self) -> None:
        self.executed: list[tuple[str, tuple[object, ...]]] = []
        self.fetched: list[tuple[str, tuple[object, ...]]] = []

    async def execute(self, query: str, *args: object) -> str:
        self.executed.append((query, args))
        return "INSERT 0 1"

    async def fetchval(self, query: str, *args: object) -> str:
        self.fetched.append((query, args))
        return "c3000000-0000-4000-8000-000000000099"


async def test_upsert_reference_data_and_fixtures_use_unambiguous_sql_parameter_casts() -> (
    None
):
    conn = _RecordingConnection()

    await seeder._upsert_reference_data(conn)  # type: ignore[arg-type]
    await seeder._upsert_cleaning_fixtures(conn)  # type: ignore[arg-type]

    city_queries = [q for q, _ in conn.executed if "INSERT INTO cities" in q]
    assert city_queries
    for query in city_queries:
        assert "$2::varchar" in query
        assert "name_en = $2::varchar" in query

    settings_queries = [
        q for q, _ in conn.executed if "INSERT INTO system_settings" in q
    ]
    assert len(settings_queries) == 1
    assert "$2::jsonb" in settings_queries[0]

    for table_name, expected_casts in (
        ("sources", ("$4::timestamptz",)),
        ("scrape_operations", ("$8::timestamptz", "$9::timestamptz")),
        ("raw_grant_details", ("$11::timestamptz",)),
    ):
        queries = [q for q, _ in conn.executed if f"INSERT INTO {table_name}" in q]
        assert queries
        for query in queries:
            for cast_expr in expected_casts:
                assert cast_expr in query
