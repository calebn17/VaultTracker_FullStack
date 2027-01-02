"""
S3 tests added after review cycle 3 of PR #37.

Each case runs on SQLite and, when a scratch URL is set, on Postgres. Helpers
and the client fixture come from `test_s3_review.py`.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.models.asset import Asset
from app.models.transaction import Transaction
from app.services.asset_sync import maybe_update_last_price
from app.services.positions import as_of_timestamp, utc_calendar_date
from tests.test_s3_review import (
    DEBUG_AUTH,
    QTY_EPS,
    STATEMENT_AS_OF,
    _apply_activity,
    _apply_statement,
    _asset_by_id,
    _asset_by_symbol,
    _asset_with_balance,
    _create_account,
    _get,
    _insert_tx,
    _list_tx,
    _pin_clock,
    _plain_create,
    _prime_user,
    _qty_as_of,
    _smart_buy,
    _statement,
    _user,
    review_http,  # noqa: F401 - pytest fixture
)

VOO_NAME = "Vanguard S&P 500 ETF"


def _line(quantity: float, price: float | None = 500.0, **overrides) -> dict:
    line = {
        "symbol": "VOO",
        "name": VOO_NAME,
        "category": "stocks",
        "quantity": quantity,
    }
    if price is not None:
        line["price"] = price
    line.update(overrides)
    return line


def _cash_line(quantity: float, name: str = "Cash") -> dict:
    return _line(quantity, 1.0, symbol=None, name=name, category="cash")


def _import_statement(sessions, account_id: str, *lines: dict, **overrides):
    return _apply_statement(
        sessions,
        account_id,
        _statement(account_id, positions=list(lines), **overrides),
    )


def _adjustments(sessions, account_id: str) -> list[tuple[str, str, float, float]]:
    """(UTC date, side, quantity, price) for each adjustment, oldest first."""
    session = sessions()
    try:
        rows = (
            session.query(Transaction)
            .filter(
                Transaction.account_id == account_id,
                Transaction.source == "adjustment",
            )
            .all()
        )
        return sorted(
            (
                utc_calendar_date(row.date).isoformat(),
                row.transaction_type,
                round(row.quantity, 6),
                row.price_per_unit,
            )
            for row in rows
        )
    finally:
        session.close()


def _delete_tx(client, transaction_id: str) -> None:
    response = client.delete(
        f"/api/v1/transactions/{transaction_id}", headers=DEBUG_AUTH
    )
    assert response.status_code == 204, response.text


def _refresh_at(client, monkeypatch, price: float) -> None:
    async def fake_stock(self, symbol: str, *, use_cache: bool = True):
        return price

    monkeypatch.setattr(
        "app.services.price_service.PriceService.get_stock_price", fake_stock
    )
    response = client.post("/api/v1/prices/refresh", headers=DEBUG_AUTH)
    assert response.status_code == 200, response.text


# --- Finding 1: Asset.quantity moves by the account's net change ---


def test_statement_and_manual_write_keep_cash_starting_balance(review_http):  # noqa: F811
    client, sessions = review_http
    _prime_user(client)
    account = _create_account(client, name="Bank")
    cash = _asset_with_balance(
        client, name="Cash", category="cash", quantity=2000.0, current_value=2000.0
    )
    _plain_create(
        client,
        asset_id=cash["id"],
        account_id=account["id"],
        quantity=100.0,
        price_per_unit=1.0,
    )
    assert _asset_by_id(client, cash["id"])["quantity"] == pytest.approx(2100.0)

    _import_statement(sessions, account["id"], _cash_line(100.0))
    after_match = _asset_by_id(client, cash["id"])
    assert after_match["quantity"] == pytest.approx(2100.0)
    assert after_match["current_value"] == pytest.approx(2100.0)

    # Dated before the checkpoint, so the adjustment absorbs it.
    _plain_create(
        client,
        asset_id=cash["id"],
        account_id=account["id"],
        quantity=5.0,
        price_per_unit=1.0,
        date="2027-01-12T15:00:00Z",
    )
    assert _asset_by_id(client, cash["id"])["quantity"] == pytest.approx(2100.0)

    # Dated after the checkpoint, so it counts.
    _plain_create(
        client,
        asset_id=cash["id"],
        account_id=account["id"],
        quantity=5.0,
        price_per_unit=1.0,
        date="2027-02-05T15:00:00Z",
    )
    after = _asset_by_id(client, cash["id"])
    assert after["quantity"] == pytest.approx(2105.0)
    assert _get(client, "/api/v1/dashboard")["totalNetWorth"] == pytest.approx(2105.0)


def test_net_change_applies_on_top_of_starting_shares(review_http):  # noqa: F811
    client, sessions = review_http
    _prime_user(client)
    account = _create_account(client)
    voo = _asset_with_balance(
        client,
        name=VOO_NAME,
        symbol="VOO",
        category="stocks",
        quantity=10.0,
        current_value=5000.0,
    )
    bought = _smart_buy(client, quantity=1.0, date="2027-01-10T15:00:00Z")
    assert bought["asset_id"] == voo["id"]

    _import_statement(sessions, account["id"], _line(1.5, 510.0))
    asset = _asset_by_id(client, voo["id"])
    assert asset["quantity"] == pytest.approx(11.5)
    assert asset["current_value"] == pytest.approx(11.5 * 510.0)

    # Replaying the same checkpoint must not apply the change twice.
    _import_statement(sessions, account["id"], _line(1.5, 510.0))
    assert _asset_by_id(client, voo["id"])["quantity"] == pytest.approx(11.5)

    _delete_tx(client, bought["id"])
    assert _asset_by_id(client, voo["id"])["quantity"] == pytest.approx(11.5)


def test_activity_import_keeps_starting_balance(review_http):  # noqa: F811
    client, sessions = review_http
    _prime_user(client)
    user = _user(sessions)
    account = _create_account(client)
    voo = _asset_with_balance(
        client,
        name=VOO_NAME,
        symbol="VOO",
        category="stocks",
        quantity=10.0,
        current_value=5000.0,
    )
    _insert_tx(
        sessions,
        user_id=user.id,
        account_id=account["id"],
        asset_id=voo["id"],
        quantity=1.0,
        price=500.0,
        when="2027-01-12T15:00:00Z",
        source="estimate",
    )
    _apply_activity(
        sessions,
        account["id"],
        {
            "account_id": account["id"],
            "kind": "activity",
            "period_start": "2027-01-10",
            "as_of": "2027-01-20",
            "transactions": [],
        },
    )
    asset = _asset_by_id(client, voo["id"])
    # No trade or quote is left, so the starting value per share still applies.
    assert asset["quantity"] == pytest.approx(10.0)
    assert asset["current_value"] == pytest.approx(5000.0)


# --- Finding 2: a trade on the statement date beats the statement price ---


@pytest.mark.parametrize("route", ["smart", "plain"])
@pytest.mark.parametrize("trade_first", [True, False])
@pytest.mark.parametrize(
    "traded_at",
    ["2027-01-31T00:00:00Z", "2027-01-31T15:59:59Z", "2027-01-31T23:59:30Z"],
)
def test_same_day_trade_price_wins_in_either_order(
    review_http,  # noqa: F811
    route,
    trade_first,
    traded_at,
):
    client, sessions = review_http
    _prime_user(client)
    first = _smart_buy(client, quantity=2.0, date="2027-01-10T15:00:00Z")

    def trade():
        values = {"quantity": 1.0, "price_per_unit": 580.0, "date": traded_at}
        if route == "smart":
            _smart_buy(client, **values)
        else:
            _plain_create(
                client,
                asset_id=first["asset_id"],
                account_id=first["account_id"],
                **values,
            )

    def statement():
        _import_statement(sessions, first["account_id"], _line(3.0, 550.0))

    for step in (trade, statement) if trade_first else (statement, trade):
        step()

    asset = _asset_by_id(client, first["asset_id"])
    assert asset["last_price"] == pytest.approx(580.0)
    assert asset["quantity"] == pytest.approx(3.0)
    assert asset["current_value"] == pytest.approx(1740.0)


def test_undated_trade_after_todays_statement_sets_price(review_http):  # noqa: F811
    client, sessions = review_http
    _prime_user(client)
    first = _smart_buy(client, quantity=2.0, date="2026-06-10T15:00:00Z")
    today = datetime.now(timezone.utc).date().isoformat()
    _import_statement(sessions, first["account_id"], _line(2.0, 550.0), as_of=today)
    _smart_buy(client, quantity=1.0, price_per_unit=580.0)
    assert _asset_by_id(client, first["asset_id"])["last_price"] == pytest.approx(580.0)


@pytest.mark.parametrize(
    ("current_at", "expected"),
    [
        # 23:30 at UTC-5 is Feb 1 in UTC, newer than a Jan 31 statement.
        (datetime(2027, 1, 31, 23, 30, tzinfo=timezone(timedelta(hours=-5))), 500.0),
        # 02:00 at UTC+5 on Jan 31 is Jan 30 in UTC, older than the statement.
        (datetime(2027, 1, 31, 2, 0, tzinfo=timezone(timedelta(hours=5))), 550.0),
    ],
)
def test_statement_price_compares_utc_days(current_at, expected):
    asset = Asset(quantity=1.0, last_price=500.0, last_price_at=current_at)
    maybe_update_last_price(
        asset, 550.0, as_of_timestamp("2027-01-31"), from_statement=True
    )
    assert asset.last_price == expected


# --- Finding 3: mutation survivors ---


def test_import_prices_adjustments_the_same_as_a_later_replay(
    review_http,  # noqa: F811
    monkeypatch,
):
    """M17: statement prices are stored before any checkpoint is replayed."""
    client, sessions = review_http
    _prime_user(client)
    account = _create_account(client)
    _pin_clock(monkeypatch, datetime(2027, 1, 10, 15, 0, tzinfo=timezone.utc))
    _smart_buy(client, quantity=2.0, date="2027-01-05T15:00:00Z")
    _refresh_at(client, monkeypatch, 650.0)
    _import_statement(sessions, account["id"], _cash_line(10.0), as_of="2027-01-15")
    _import_statement(sessions, account["id"], _line(1.0, 700.0))
    imported = _adjustments(sessions, account["id"])

    trade = _smart_buy(client, quantity=1.0, date="2027-01-04T15:00:00Z")
    _delete_tx(client, trade["id"])
    assert _adjustments(sessions, account["id"]) == imported


def test_write_before_two_checkpoints_rebuilds_both_once(review_http):  # noqa: F811
    """M29 and M32: every affected checkpoint is rebuilt, with no stale rows."""
    client, sessions = review_http
    _prime_user(client)
    account = _create_account(client)
    _smart_buy(client, quantity=1.0, date="2027-01-05T15:00:00Z")
    _import_statement(sessions, account["id"], _line(2.0), as_of="2027-01-15")
    _import_statement(sessions, account["id"], _line(5.0))
    assert _adjustments(sessions, account["id"]) == [
        ("2027-01-15", "buy", 1.0, 500.0),
        ("2027-01-31", "buy", 3.0, 500.0),
    ]

    _smart_buy(client, quantity=0.25, date="2027-01-06T15:00:00Z")
    assert _adjustments(sessions, account["id"]) == [
        ("2027-01-15", "buy", 0.75, 500.0),
        ("2027-01-31", "buy", 3.0, 500.0),
    ]
    rows = _list_tx(client)
    for as_of, expected in (("2027-01-15", 2.0), (STATEMENT_AS_OF, 5.0)):
        assert _qty_as_of(
            rows, account_id=account["id"], as_of=as_of, symbol="VOO"
        ) == pytest.approx(expected, abs=QTY_EPS)


@pytest.mark.parametrize("path", ["", "/smart"])
def test_moving_a_row_after_the_checkpoint_rebuilds_it(review_http, path):  # noqa: F811
    """M79: the old date decides whether a checkpoint is affected."""
    client, sessions = review_http
    _prime_user(client)
    created = _smart_buy(client, quantity=1.0, date="2027-01-10T15:00:00Z")
    _import_statement(sessions, created["account_id"], _line(2.0))
    body = {"date": "2027-02-10T15:00:00Z"}
    if path:
        body.update(
            transaction_type="buy",
            category="stocks",
            asset_name=VOO_NAME,
            symbol="VOO",
            quantity=1.0,
            price_per_unit=500.0,
            account_name="Schwab",
            account_type="brokerage",
        )
    updated = client.put(
        f"/api/v1/transactions/{created['id']}{path}", headers=DEBUG_AUTH, json=body
    )
    assert updated.status_code == 200, updated.text
    assert _qty_as_of(
        _list_tx(client),
        account_id=created["account_id"],
        as_of=STATEMENT_AS_OF,
        symbol="VOO",
    ) == pytest.approx(2.0, abs=QTY_EPS)
    assert _asset_by_id(client, created["asset_id"])["quantity"] == pytest.approx(3.0)


def test_delete_rebuilds_a_checkpoint_dated_in_the_past(review_http):  # noqa: F811
    """K24: the hook gets the deleted row's date, not the current time."""
    client, sessions = review_http
    _prime_user(client)
    _smart_buy(client, quantity=1.0, date="2026-06-05T15:00:00Z")
    second = _smart_buy(client, quantity=1.0, date="2026-06-10T15:00:00Z")
    _import_statement(sessions, second["account_id"], _line(2.0), as_of="2026-06-30")
    _delete_tx(client, second["id"])
    assert _adjustments(sessions, second["account_id"]) == [
        ("2026-06-30", "buy", 1.0, 500.0)
    ]
    assert _asset_by_id(client, second["asset_id"])["quantity"] == pytest.approx(2.0)


def test_reconcile_fills_empty_last_price_from_ledger(review_http):  # noqa: F811
    """N30."""
    client, sessions = review_http
    _prime_user(client)
    user = _user(sessions)
    account = _create_account(client)
    voo = _asset_with_balance(
        client,
        name=VOO_NAME,
        symbol="VOO",
        category="stocks",
        quantity=0.0,
        current_value=0.0,
    )
    _insert_tx(
        sessions,
        user_id=user.id,
        account_id=account["id"],
        asset_id=voo["id"],
        quantity=2.0,
        price=480.0,
        when="2027-01-10T15:00:00Z",
        source="manual",
    )
    _import_statement(sessions, account["id"], _line(2.0, None))
    asset = _asset_by_id(client, voo["id"])
    assert asset["last_price"] == pytest.approx(480.0)
    assert asset["current_value"] == pytest.approx(960.0)


def test_absent_holding_adjustment_uses_live_price(review_http, monkeypatch):  # noqa: F811
    """N37: a live quote beats the last trade for a holding with no line."""
    client, sessions = review_http
    _prime_user(client)
    _pin_clock(monkeypatch, datetime(2027, 1, 20, 15, 0, tzinfo=timezone.utc))
    created = _smart_buy(client, quantity=2.0, date="2027-01-10T15:00:00Z")
    _refresh_at(client, monkeypatch, 650.0)
    _import_statement(sessions, created["account_id"], _cash_line(10.0))
    assert (STATEMENT_AS_OF, "sell", 2.0, 650.0) in _adjustments(
        sessions, created["account_id"]
    )


@pytest.mark.parametrize("second_price", [None, 0.0])
def test_unpriced_duplicate_line_uses_the_priced_line(
    review_http,  # noqa: F811
    monkeypatch,
    second_price,
):
    """K07: the live quote is newer, so only the statement line says 510."""
    client, sessions = review_http
    _prime_user(client)
    _pin_clock(monkeypatch, datetime(2027, 2, 2, 15, 0, tzinfo=timezone.utc))
    created = _smart_buy(client, quantity=1.0, date="2027-01-10T15:00:00Z")
    _refresh_at(client, monkeypatch, 600.0)
    _import_statement(
        sessions, created["account_id"], _line(1.0, 510.0), _line(2.0, second_price)
    )
    assert _adjustments(sessions, created["account_id"]) == [
        (STATEMENT_AS_OF, "buy", 2.0, 510.0)
    ]


@pytest.mark.parametrize("price", [None, 0.0])
def test_unpriced_line_for_existing_holding_uses_known_price(review_http, price):  # noqa: F811
    """K08 and K22."""
    client, sessions = review_http
    _prime_user(client)
    created = _smart_buy(client, quantity=1.0, date="2027-01-10T15:00:00Z")
    _import_statement(sessions, created["account_id"], _line(3.0, price))
    assert _adjustments(sessions, created["account_id"]) == [
        (STATEMENT_AS_OF, "buy", 2.0, 500.0)
    ]
    asset = _asset_by_id(client, created["asset_id"])
    assert asset["last_price"] == pytest.approx(500.0)
    assert asset["current_value"] == pytest.approx(1500.0)


def test_warnings_follow_the_asset_a_line_resolves_to(review_http):  # noqa: F811
    """N36 and K23, plus same symbol under two names."""
    client, sessions = review_http
    _prime_user(client)
    account = _create_account(client)
    distinct = _import_statement(
        sessions,
        account["id"],
        _line(1.0),
        _line(1.0, category="retirement"),
        _cash_line(5.0),
        _cash_line(6.0, name="Money market"),
    )
    assert distinct.warnings == []

    renamed = _import_statement(
        sessions,
        account["id"],
        _line(1.0),
        _line(2.0, name="VANGUARD S&P 500"),
        as_of="2027-02-28",
    )
    assert renamed.warnings == ["summed 2 statement lines for VOO"]
    assert _asset_by_symbol(client, "VOO")["quantity"] == pytest.approx(3.0)


# --- Finding 4: replay assertion restored ---


def test_activity_replays_a_checkpoint_after_its_range(review_http):  # noqa: F811
    client, sessions = review_http
    _prime_user(client)
    user = _user(sessions)
    account = _create_account(client)
    voo = _smart_buy(client, quantity=2.0, date="2027-01-05T15:00:00Z")
    _insert_tx(
        sessions,
        user_id=user.id,
        account_id=account["id"],
        asset_id=voo["asset_id"],
        quantity=1.0,
        price=500.0,
        when="2027-01-10T15:00:00Z",
        source="manual",
    )
    _import_statement(sessions, account["id"], _line(4.0))

    def position() -> float:
        return _qty_as_of(
            _list_tx(client),
            account_id=account["id"],
            as_of=STATEMENT_AS_OF,
            symbol="VOO",
        )

    assert position() == pytest.approx(4.0, abs=QTY_EPS)
    _apply_activity(
        sessions,
        account["id"],
        {
            "account_id": account["id"],
            "kind": "activity",
            "period_start": "2027-01-10",
            "as_of": "2027-01-20",
            "transactions": [
                {
                    "symbol": "VOO",
                    "name": VOO_NAME,
                    "category": "stocks",
                    "transaction_type": "buy",
                    "quantity": 0.5,
                    "price_per_unit": 500.0,
                    "date": "2027-01-12T15:00:00Z",
                }
            ],
        },
    )
    assert position() == pytest.approx(4.0, abs=QTY_EPS)
    assert _adjustments(sessions, account["id"]) == [
        (STATEMENT_AS_OF, "buy", 0.5, 500.0)
    ]
    assert _asset_by_id(client, voo["asset_id"])["quantity"] == pytest.approx(4.0)


# --- Minor findings ---


def test_new_holding_without_price_is_flagged_not_valued_at_one(review_http):  # noqa: F811
    client, sessions = review_http
    _prime_user(client)
    account = _create_account(client)
    result = _import_statement(sessions, account["id"], _line(10.0, None))
    assert result.warnings == ["no price known for VOO; valued at 0"]
    voo = _asset_by_symbol(client, "VOO")
    assert voo["quantity"] == pytest.approx(10.0)
    assert voo["last_price"] is None
    assert voo["current_value"] == pytest.approx(0.0)

    # An older statement with a real price can still fill it in.
    _import_statement(sessions, account["id"], _line(8.0, 500.0), as_of="2026-12-31")
    voo = _asset_by_symbol(client, "VOO")
    assert voo["last_price"] == pytest.approx(500.0)
    assert voo["current_value"] == pytest.approx(5000.0)


def test_new_cash_without_price_is_valued_at_one(review_http):  # noqa: F811
    client, sessions = review_http
    _prime_user(client)
    account = _create_account(client)
    result = _import_statement(
        sessions,
        account["id"],
        _line(25.0, None, symbol=None, name="Cash", category="cash"),
    )
    assert result.warnings == []
    assert _get(client, "/api/v1/dashboard")["totalNetWorth"] == pytest.approx(25.0)


def test_repeated_external_id_in_one_payload_is_added_once(review_http):  # noqa: F811
    client, sessions = review_http
    _prime_user(client)
    account = _create_account(client)
    item = {
        "symbol": "VOO",
        "name": VOO_NAME,
        "category": "stocks",
        "transaction_type": "buy",
        "quantity": 1.0,
        "price_per_unit": 500.0,
        "date": "2027-01-12T15:00:00Z",
        "external_id": "same-row",
    }
    result = _apply_activity(
        sessions,
        account["id"],
        {
            "account_id": account["id"],
            "kind": "activity",
            "period_start": "2027-01-10",
            "as_of": "2027-01-20",
            "transactions": [item, dict(item)],
        },
    )
    assert result.transactions_added == 1
    assert _asset_by_symbol(client, "VOO")["quantity"] == pytest.approx(1.0)


# --- Findings from the re-review of the cycle 4 fixes ---

AAPL = {"symbol": "AAPL", "name": "Apple"}


def _trade(quantity: float, price: float, when: str, **overrides) -> dict:
    return _line(
        quantity,
        None,
        transaction_type="buy",
        price_per_unit=price,
        date=when,
        **overrides,
    )


def _import_activity(sessions, account_id: str, *trades: dict, **overrides):
    payload = {
        "account_id": account_id,
        "kind": "activity",
        "period_start": "2027-01-10",
        "as_of": "2027-01-20",
        "transactions": list(trades),
    }
    payload.update(overrides)
    return _apply_activity(sessions, account_id, payload)


@pytest.mark.parametrize("when", ["2027-01-12T15:00:00Z", "2027-01-12"])
def test_imported_trade_updates_last_price(review_http, when):  # noqa: F811
    client, sessions = review_http
    _prime_user(client)
    first = _smart_buy(client, quantity=1.0, date="2027-01-05T15:00:00Z")
    _import_activity(sessions, first["account_id"], _trade(1.0, 700.0, when))
    asset = _asset_by_id(client, first["asset_id"])
    assert asset["last_price"] == pytest.approx(700.0)
    assert asset["current_value"] == pytest.approx(1400.0)

    # A date-only trade is still a trade: it beats that day's statement.
    _import_statement(
        sessions, first["account_id"], _line(2.0, 690.0), as_of="2027-01-12"
    )
    assert _asset_by_id(client, first["asset_id"])["last_price"] == pytest.approx(700.0)


def test_older_imported_trade_keeps_newer_price(review_http):  # noqa: F811
    client, sessions = review_http
    _prime_user(client)
    first = _smart_buy(
        client, quantity=1.0, price_per_unit=600.0, date="2027-01-25T15:00:00Z"
    )
    _import_activity(
        sessions, first["account_id"], _trade(1.0, 450.0, "2027-01-12T15:00:00Z")
    )
    asset = _asset_by_id(client, first["asset_id"])
    assert asset["last_price"] == pytest.approx(600.0)
    assert asset["current_value"] == pytest.approx(1200.0)


@pytest.mark.parametrize("trigger", ["activity", "manual"])
def test_other_assets_keep_value_from_before_last_price_existed(
    review_http,  # noqa: F811
    trigger,
):
    client, sessions = review_http
    _prime_user(client)
    voo = _smart_buy(
        client, quantity=10.0, price_per_unit=400.0, date="2026-06-10T15:00:00Z"
    )
    _import_statement(
        sessions, voo["account_id"], _line(10.0, 400.0), as_of="2026-06-30"
    )
    # An upgraded row: refreshed to 600 a share before last_price was added.
    session = sessions()
    try:
        row = session.query(Asset).filter(Asset.id == voo["asset_id"]).one()
        row.last_price = None
        row.last_price_at = None
        row.current_value = 6000.0
        session.commit()
    finally:
        session.close()

    if trigger == "activity":
        _import_activity(
            sessions, voo["account_id"], _trade(1.0, 180.0, "2027-01-12", **AAPL)
        )
    else:
        _smart_buy(
            client,
            asset_name="Apple",
            symbol="AAPL",
            price_per_unit=180.0,
            date="2026-06-12T15:00:00Z",
        )
    asset = _asset_by_id(client, voo["asset_id"])
    assert asset["quantity"] == pytest.approx(10.0)
    assert asset["current_value"] == pytest.approx(6000.0)


def test_adjustments_cannot_be_edited_or_deleted(review_http):  # noqa: F811
    client, sessions = review_http
    _prime_user(client)
    bought = _smart_buy(client, quantity=1.0, date="2027-01-10T15:00:00Z")
    _import_statement(sessions, bought["account_id"], _line(3.0))
    before = _list_tx(client)
    adjustment = next(row for row in before if row["source"] == "adjustment")
    url = f"/api/v1/transactions/{adjustment['id']}"
    smart = {
        "transaction_type": "buy",
        "category": "stocks",
        "asset_name": VOO_NAME,
        "symbol": "VOO",
        "quantity": 5.0,
        "price_per_unit": 500.0,
        "account_name": "Schwab",
        "account_type": "brokerage",
    }
    for response in (
        client.put(url, headers=DEBUG_AUTH, json={"quantity": 5.0}),
        client.put(f"{url}/smart", headers=DEBUG_AUTH, json=smart),
        client.delete(url, headers=DEBUG_AUTH),
    ):
        assert response.status_code == 409, response.text
        assert "statement" in response.json()["detail"]
    assert _list_tx(client) == before
    assert _asset_by_id(client, bought["asset_id"])["quantity"] == pytest.approx(3.0)


def test_resending_a_replaced_statement_keeps_the_correction(review_http):  # noqa: F811
    client, sessions = review_http
    _prime_user(client)
    account = _create_account(client)
    _import_statement(sessions, account["id"], _line(2.0, 500.0))
    _import_statement(sessions, account["id"], _line(3.0, 550.0))
    _import_statement(sessions, account["id"], _line(2.0, 500.0))
    voo = _asset_by_symbol(client, "VOO")
    assert voo["quantity"] == pytest.approx(3.0)
    assert voo["last_price"] == pytest.approx(550.0)
    assert voo["current_value"] == pytest.approx(1650.0)


def test_rebuilt_adjustment_ignores_prices_after_its_date(review_http, monkeypatch):  # noqa: F811
    client, sessions = review_http
    _prime_user(client)
    _pin_clock(monkeypatch, datetime(2027, 2, 10, 15, 0, tzinfo=timezone.utc))
    created = _smart_buy(client, quantity=2.0, date="2027-01-10T15:00:00Z")
    _import_statement(sessions, created["account_id"], _cash_line(10.0))
    original = _adjustments(sessions, created["account_id"])
    assert (STATEMENT_AS_OF, "sell", 2.0, 500.0) in original

    _smart_buy(client, quantity=1.0, price_per_unit=800.0, date="2027-02-05T15:00:00Z")
    _refresh_at(client, monkeypatch, 900.0)
    other = _smart_buy(
        client, asset_name="Apple", symbol="AAPL", date="2027-01-06T15:00:00Z"
    )
    _delete_tx(client, other["id"])
    assert _adjustments(sessions, created["account_id"]) == original


def test_activity_rows_before_the_period_rebuild_checkpoints(review_http):  # noqa: F811
    client, sessions = review_http
    _prime_user(client)
    account = _create_account(client)
    _import_statement(sessions, account["id"], _line(2.0), as_of="2027-01-05")
    _import_activity(
        sessions, account["id"], _trade(1.0, 500.0, "2027-01-03T15:00:00Z")
    )
    assert _asset_by_symbol(client, "VOO")["quantity"] == pytest.approx(2.0)


def test_unpriced_imported_trade_does_not_hide_a_real_price(review_http):  # noqa: F811
    client, sessions = review_http
    _prime_user(client)
    user = _user(sessions)
    account = _create_account(client)
    voo = _asset_with_balance(
        client,
        name=VOO_NAME,
        symbol="VOO",
        category="stocks",
        quantity=0.0,
        current_value=0.0,
    )
    for price, when in ((500.0, "2027-01-12"), (0.0, "2027-01-13")):
        _insert_tx(
            sessions,
            user_id=user.id,
            account_id=account["id"],
            asset_id=voo["id"],
            quantity=1.0,
            price=price,
            when=f"{when}T15:00:00Z",
            source="import",
        )
    _import_activity(sessions, account["id"])
    asset = _asset_by_id(client, voo["id"])
    assert asset["last_price"] == pytest.approx(500.0)
    assert asset["current_value"] == pytest.approx(1000.0)


def test_last_price_orders_same_day_trades_by_time():
    asset = Asset(quantity=1.0)
    maybe_update_last_price(asset, 600.0, datetime(2027, 1, 5, 15, tzinfo=timezone.utc))
    maybe_update_last_price(asset, 590.0, datetime(2027, 1, 5, 9, tzinfo=timezone.utc))
    assert asset.last_price == 600.0


def test_duplicate_lines_price_the_adjustment_from_the_last_line(review_http):  # noqa: F811
    client, sessions = review_http
    _prime_user(client)
    account = _create_account(client)
    _import_statement(sessions, account["id"], _line(1.0, 500.0), _line(2.0, 510.0))
    assert _adjustments(sessions, account["id"]) == [
        (STATEMENT_AS_OF, "buy", 3.0, 510.0)
    ]


def test_unpriced_cash_line_keeps_a_known_price(review_http):  # noqa: F811
    client, sessions = review_http
    _prime_user(client)
    account = _create_account(client)
    euros = {"symbol": None, "name": "Euros", "category": "cash"}
    _import_statement(
        sessions, account["id"], _line(100.0, 1.1, **euros), as_of="2027-01-15"
    )
    _import_statement(sessions, account["id"], _line(100.0, None, **euros))
    assert _get(client, "/api/v1/dashboard")["totalNetWorth"] == pytest.approx(110.0)


# --- Upgraded assets and rebuilt adjustment prices ---


def _upgraded_voo(client, sessions, *, traded: float, value: float) -> dict:
    """10 shares from before last_price existed, last updated on 2026-12-30."""
    voo = _smart_buy(
        client, quantity=10.0, price_per_unit=traded, date="2026-06-01T15:00:00Z"
    )
    session = sessions()
    try:
        row = session.query(Asset).filter(Asset.id == voo["asset_id"]).one()
        row.last_price = None
        row.last_price_at = None
        row.current_value = value
        row.last_updated = datetime(2026, 12, 30, 15, tzinfo=timezone.utc)
        session.commit()
    finally:
        session.close()
    return voo


@pytest.mark.parametrize(
    ("as_of", "expected"), [("2026-07-31", 6000.0), ("2026-12-31", 4500.0)]
)
def test_upgraded_value_yields_only_to_a_newer_statement(
    review_http,  # noqa: F811
    as_of,
    expected,
):
    client, sessions = review_http
    _prime_user(client)
    voo = _upgraded_voo(client, sessions, traded=400.0, value=6000.0)
    _import_statement(sessions, voo["account_id"], _line(10.0, 450.0), as_of=as_of)
    asset = _asset_by_id(client, voo["asset_id"])
    assert asset["current_value"] == pytest.approx(expected)


@pytest.mark.parametrize("trigger", ["activity", "manual"])
def test_upgraded_value_beats_an_older_trade_of_the_same_asset(
    review_http,  # noqa: F811
    trigger,
):
    client, sessions = review_http
    _prime_user(client)
    voo = _upgraded_voo(client, sessions, traded=400.0, value=6000.0)
    if trigger == "activity":
        _import_activity(
            sessions,
            voo["account_id"],
            _trade(1.0, 450.0, "2026-07-12T15:00:00Z"),
            period_start="2026-07-01",
            as_of="2026-07-31",
        )
    else:
        _smart_buy(
            client, quantity=1.0, price_per_unit=450.0, date="2026-07-12T15:00:00Z"
        )
    asset = _asset_by_id(client, voo["asset_id"])
    assert asset["current_value"] == pytest.approx(6600.0)


def test_upgraded_value_from_a_trade_is_dated_by_that_trade(review_http):  # noqa: F811
    """last_updated is when the trade was typed in, not when it was priced."""
    client, sessions = review_http
    _prime_user(client)
    voo = _upgraded_voo(client, sessions, traded=400.0, value=4000.0)
    _import_activity(
        sessions, voo["account_id"], _trade(1.0, 180.0, "2027-01-12", **AAPL)
    )
    _import_statement(
        sessions, voo["account_id"], _line(10.0, 505.0), as_of="2026-12-29"
    )
    asset = _asset_by_id(client, voo["asset_id"])
    assert asset["last_price"] == pytest.approx(505.0)
    assert asset["current_value"] == pytest.approx(5050.0)


def _rebuild(client, account_name: str = "Schwab") -> None:
    other = _smart_buy(
        client,
        asset_name="Apple",
        symbol="AAPL",
        account_name=account_name,
        date="2026-06-06T15:00:00Z",
    )
    _delete_tx(client, other["id"])


def test_rebuilt_adjustment_keeps_an_earlier_statement_price(
    review_http,  # noqa: F811
    monkeypatch,
):
    client, sessions = review_http
    _prime_user(client)
    _pin_clock(monkeypatch, datetime(2027, 2, 10, 15, 0, tzinfo=timezone.utc))
    voo = _smart_buy(
        client, quantity=2.0, price_per_unit=400.0, date="2026-06-01T15:00:00Z"
    )
    _import_statement(
        sessions, voo["account_id"], _line(2.0, 700.0), as_of="2026-12-31"
    )
    _import_statement(sessions, voo["account_id"], _cash_line(10.0))
    sold = (STATEMENT_AS_OF, "sell", 2.0, 700.0)
    assert sold in _adjustments(sessions, voo["account_id"])
    _refresh_at(client, monkeypatch, 900.0)
    _rebuild(client)
    assert sold in _adjustments(sessions, voo["account_id"])


def test_unpriced_holding_settles_on_its_first_known_price(
    review_http,  # noqa: F811
    monkeypatch,
):
    client, sessions = review_http
    _prime_user(client)
    _pin_clock(monkeypatch, datetime(2027, 2, 10, 15, 0, tzinfo=timezone.utc))
    account = _create_account(client)
    _import_statement(sessions, account["id"], _line(10.0, None))
    for quote in (500.0, 900.0):
        _refresh_at(client, monkeypatch, quote)
        _rebuild(client)
        assert _adjustments(sessions, account["id"]) == [
            (STATEMENT_AS_OF, "buy", 10.0, 500.0)
        ]


def test_resending_a_replaced_statement_warns(review_http):  # noqa: F811
    client, sessions = review_http
    _prime_user(client)
    account = _create_account(client)
    first = _import_statement(sessions, account["id"], _line(2.0))
    second = _import_statement(sessions, account["id"], _line(3.0))
    assert first.warnings == second.warnings == []
    resent = _import_statement(sessions, account["id"], _line(2.0))
    assert resent.warnings == ["a later correction for 2027-01-31 still applies"]


def test_late_statement_prices_an_absent_holding_as_of_its_date(
    review_http,  # noqa: F811
    monkeypatch,
):
    """Neither a later trade (800) nor a later quote (900) prices the sale."""
    client, sessions = review_http
    _prime_user(client)
    _pin_clock(monkeypatch, datetime(2027, 2, 10, 15, 0, tzinfo=timezone.utc))
    voo = _smart_buy(client, quantity=2.0, date="2027-01-10T15:00:00Z")
    _smart_buy(client, quantity=1.0, price_per_unit=800.0, date="2027-02-05T15:00:00Z")
    _refresh_at(client, monkeypatch, 900.0)
    _import_statement(sessions, voo["account_id"], _cash_line(10.0))
    assert (STATEMENT_AS_OF, "sell", 2.0, 500.0) in _adjustments(
        sessions, voo["account_id"]
    )


def test_correction_replaces_the_first_adjustment(review_http):  # noqa: F811
    """M32: a full replay leaves no stale adjustment behind."""
    client, sessions = review_http
    _prime_user(client)
    voo = _smart_buy(client, quantity=1.0, date="2027-01-10T15:00:00Z")
    _import_statement(sessions, voo["account_id"], _line(2.0))
    _import_statement(sessions, voo["account_id"], _line(5.0))
    assert _adjustments(sessions, voo["account_id"]) == [
        (STATEMENT_AS_OF, "buy", 4.0, 500.0)
    ]


def test_correcting_a_trade_corrects_the_adjustment_built_from_it(review_http):  # noqa: F811
    client, sessions = review_http
    _prime_user(client)
    voo = _smart_buy(
        client, quantity=2.0, price_per_unit=5000.0, date="2027-01-05T15:00:00Z"
    )
    _import_statement(sessions, voo["account_id"], _cash_line(10.0))
    fixed = client.put(
        f"/api/v1/transactions/{voo['id']}",
        headers=DEBUG_AUTH,
        json={"price_per_unit": 500.0},
    )
    assert fixed.status_code == 200, fixed.text
    assert (STATEMENT_AS_OF, "sell", 2.0, 500.0) in _adjustments(
        sessions, voo["account_id"]
    )


@pytest.mark.parametrize("in_order", [True, False])
def test_absent_holding_price_does_not_depend_on_import_order(
    review_http,  # noqa: F811
    in_order,
):
    client, sessions = review_http
    _prime_user(client)
    voo = _smart_buy(
        client, quantity=2.0, price_per_unit=400.0, date="2026-06-01T15:00:00Z"
    )
    imports = [
        ("2026-11-30", _line(2.0, 650.0)),
        ("2026-12-31", _line(2.0, 700.0)),
        (STATEMENT_AS_OF, _cash_line(10.0)),
    ]
    for as_of, line in imports if in_order else reversed(imports):
        _import_statement(sessions, voo["account_id"], line, as_of=as_of)
    assert (STATEMENT_AS_OF, "sell", 2.0, 700.0) in _adjustments(
        sessions, voo["account_id"]
    )


def test_trade_after_a_statement_prices_a_later_absence(review_http, monkeypatch):  # noqa: F811
    client, sessions = review_http
    _prime_user(client)
    _pin_clock(monkeypatch, datetime(2027, 2, 10, 15, 0, tzinfo=timezone.utc))
    voo = _smart_buy(client, quantity=2.0, date="2027-01-05T15:00:00Z")
    _import_statement(
        sessions, voo["account_id"], _line(2.0, 510.0), as_of="2027-01-10"
    )
    _smart_buy(client, quantity=1.0, price_per_unit=530.0, date="2027-01-20T15:00:00Z")
    _refresh_at(client, monkeypatch, 900.0)
    _import_statement(sessions, voo["account_id"], _cash_line(10.0))
    assert (STATEMENT_AS_OF, "sell", 3.0, 530.0) in _adjustments(
        sessions, voo["account_id"]
    )


def test_unpriced_cash_on_an_upgraded_lump_sum_counts_dollars(review_http):  # noqa: F811
    client, sessions = review_http
    _prime_user(client)
    account = _create_account(client)
    cash = _asset_with_balance(
        client, name="Cash", category="cash", quantity=0.0, current_value=0.0
    )
    _insert_tx(
        sessions,
        user_id=_user(sessions).id,
        account_id=account["id"],
        asset_id=cash["id"],
        quantity=1.0,
        price=2000.0,
        when="2027-01-05T15:00:00Z",
        source="manual",
    )
    line = _cash_line(2000.0)
    del line["price"]
    _import_statement(sessions, account["id"], line)
    assert _asset_by_id(client, cash["id"])["current_value"] == pytest.approx(2000.0)


def test_statement_price_beats_an_upgraded_estimate_it_removes(review_http):  # noqa: F811
    """The estimate dates the old value, so it is read before it is deleted."""
    client, sessions = review_http
    _prime_user(client)
    account = _create_account(client)
    voo = _asset_with_balance(
        client,
        name=VOO_NAME,
        symbol="VOO",
        category="stocks",
        quantity=0.0,
        current_value=0.0,
    )
    _insert_tx(
        sessions,
        user_id=_user(sessions).id,
        account_id=account["id"],
        asset_id=voo["id"],
        quantity=4.0,
        price=500.0,
        when="2027-01-10T15:00:00Z",
        source="estimate",
    )
    session = sessions()
    try:
        row = session.query(Asset).filter(Asset.id == voo["id"]).one()
        row.last_updated = datetime(2027, 2, 10, 15, tzinfo=timezone.utc)
        session.commit()
    finally:
        session.close()
    _import_statement(sessions, account["id"], _line(4.0, 505.0))
    assert _asset_by_id(client, voo["id"])["current_value"] == pytest.approx(2020.0)


def test_date_only_trade_outranks_that_days_statement_on_rebuild(
    review_http,  # noqa: F811
    monkeypatch,
):
    client, sessions = review_http
    _prime_user(client)
    _pin_clock(monkeypatch, datetime(2027, 2, 10, 15, 0, tzinfo=timezone.utc))
    voo = _smart_buy(client, quantity=2.0, date="2026-06-01T15:00:00Z")
    _import_statement(
        sessions, voo["account_id"], _line(2.0, 700.0), as_of="2026-12-31"
    )
    _import_activity(
        sessions,
        voo["account_id"],
        _trade(1.0, 720.0, "2026-12-31"),
        period_start="2026-12-31",
        as_of="2026-12-31",
    )
    _refresh_at(client, monkeypatch, 900.0)
    _import_statement(sessions, voo["account_id"], _cash_line(10.0))
    sells = [row for row in _adjustments(sessions, voo["account_id"]) if row[3] == 720]
    assert sells == [(STATEMENT_AS_OF, "sell", 2.0, 720.0)]


def test_line_price_beats_a_same_day_trade_in_the_adjustment(review_http):  # noqa: F811
    client, sessions = review_http
    _prime_user(client)
    voo = _smart_buy(
        client, quantity=1.0, price_per_unit=580.0, date="2027-01-31T15:00:00Z"
    )
    _import_statement(sessions, voo["account_id"], _line(3.0, 550.0))
    assert _adjustments(sessions, voo["account_id"]) == [
        (STATEMENT_AS_OF, "buy", 2.0, 550.0)
    ]


def test_upgraded_value_survives_an_older_statement_for_another_account(
    review_http,  # noqa: F811
):
    client, sessions = review_http
    _prime_user(client)
    voo = _upgraded_voo(client, sessions, traded=400.0, value=6000.0)
    other = _create_account(client, name="Robinhood")
    _import_statement(sessions, other["id"], _line(1.0, 450.0), as_of="2026-07-31")
    asset = _asset_by_id(client, voo["asset_id"])
    assert asset["quantity"] == pytest.approx(11.0)
    assert asset["current_value"] == pytest.approx(6600.0)
