"""Rules that hold for any input, through the real API and a throwaway PostgreSQL.

Every example uses a new workspace, so examples never see each other's rows.
"""

from __future__ import annotations

import json
import uuid
from decimal import Decimal
from typing import Any

import pytest
from cellkit.testing import FakePlatform
from hypothesis import given, settings
from hypothesis import strategies as st
from transactions_helpers import TRANSACTIONS, create

# The largest value numeric(19,4) holds, in ten-thousandths.
TOP = 10**19 - 1


def money(units: int) -> Decimal:
    return Decimal(units).scaleb(-4)


amounts = st.one_of(
    st.integers(0, TOP), st.integers(0, 10**7), st.just(0), st.just(TOP)
).map(money)


def forget(harness, workspaces: list[uuid.UUID]) -> None:
    """Remove these workspaces' rows: other tests count what is left in the outbox."""
    with harness.cluster.connect("postgres") as conn:
        for table in ("transactions", "create_keys", "outbox"):
            conn.execute(
                f"DELETE FROM transactions.{table} WHERE workspace_id = ANY(%s)",
                (workspaces,),
            )


@pytest.fixture(scope="module")
def api(harness):
    """One client for the module, and a maker of callers in new workspaces."""
    platform = FakePlatform()
    made: list[uuid.UUID] = []

    def caller() -> tuple[uuid.UUID, dict[str, str]]:
        actor, workspace = uuid.uuid4(), uuid.uuid4()
        platform.grants[actor] = set(harness.cell.permissions())
        made.append(workspace)
        return workspace, harness.token(actor, workspace)

    with harness.client(platform) as client:
        yield client, caller, harness
    forget(harness, made)


def stored(harness, workspace: uuid.UUID) -> tuple[int, Decimal]:
    """Rows and the sum of their amounts, read past the API."""
    [(rows, total)] = harness.superuser(
        "SELECT count(*), coalesce(sum(amount), 0) FROM transactions.transactions"
        " WHERE workspace_id = %s",
        (workspace,),
    )
    return rows, total


def records(client, owner) -> list[dict[str, Any]]:
    return client.get(TRANSACTIONS, headers=owner).json()["items"]


@settings(max_examples=150, deadline=None)
@given(st.lists(amounts, min_size=1, max_size=4))
def test_money_is_stored_exactly_and_adds_up(api, values):
    client, caller, harness = api
    workspace, owner = caller()
    for value in values:
        made = create(client, owner, amount=str(value))
        assert made.status_code == 201, made.text
        assert made.json()["amount"] == f"{value:.4f}"
    assert sorted(Decimal(r["amount"]) for r in records(client, owner)) == sorted(
        values
    )
    assert stored(harness, workspace) == (len(values), sum(values))


refused = st.one_of(
    # a fifth (or later) decimal place that the column would have to round away
    st.tuples(st.integers(0, 10**9), st.integers(1, 9), st.integers(5, 12)).map(
        lambda t: money(t[0]) + Decimal(t[1]).scaleb(-t[2])
    ),
    st.integers(1, TOP).map(lambda n: -money(n)),
    st.integers(TOP + 1, 10**24).map(money),
    st.sampled_from(["NaN", "Infinity", "-Infinity", "", "12,50"]),
)


@settings(max_examples=200, deadline=None)
@given(refused)
def test_an_amount_that_would_change_on_the_way_in_is_refused(api, value):
    client, caller, harness = api
    workspace, owner = caller()
    answer = create(client, owner, amount=str(value))
    assert answer.status_code == 422, f"{value!r}: {answer.status_code} {answer.text}"
    assert stored(harness, workspace) == (0, 0)


@settings(max_examples=100, deadline=None)
@given(st.lists(st.integers(0, 3), min_size=1, max_size=8))
def test_a_repeated_idempotency_key_never_adds_a_second_record(api, keys):
    client, caller, harness = api
    workspace, owner = caller()
    run = uuid.uuid4().hex
    first: dict[int, int] = {}
    for key in keys:
        answer = client.post(
            TRANSACTIONS,
            headers={**owner, "Idempotency-Key": f"{run}-{key}"},
            json={
                "transaction_date": "2026-10-01",
                "transaction_type": "expense",
                "amount": str(money(key + 1)),
            },
        )
        assert answer.status_code == 201, answer.text
        assert answer.json()["id"] == first.setdefault(key, answer.json()["id"])
    assert len(set(first.values())) == len(first)
    assert stored(harness, workspace) == (
        len(first),
        sum(money(key + 1) for key in first),
    )


@settings(max_examples=100, deadline=None)
@given(st.lists(st.tuples(amounts, st.booleans()), min_size=1, max_size=8))
def test_no_change_of_an_amount_is_lost(api, changes):
    """A change made from the current version applies; one from an older version does not."""
    client, caller, _ = api
    _, owner = caller()
    made = create(client, owner, amount="1").json()
    path = f"{TRANSACTIONS}/{made['id']}"
    amount, version = Decimal(1), 1
    for value, stale in changes:
        seen = version - 1 if stale and version > 1 else version
        answer = client.patch(
            path, headers=owner, json={"amount": str(value), "expected_version": seen}
        )
        if seen == version:
            assert answer.status_code == 200, answer.text
            version += value != amount
            amount = value
        else:
            assert answer.status_code == 409, answer.text
    now = client.get(path, headers=owner).json()
    assert (Decimal(now["amount"]), now["version"]) == (amount, version)


@settings(max_examples=100, deadline=None)
@given(st.lists(amounts, min_size=1, max_size=4), amounts)
def test_another_workspace_sees_and_changes_nothing(api, values, other_value):
    client, caller, harness = api
    workspace, owner = caller()
    _, stranger = caller()
    ids = [create(client, owner, amount=str(v)).json()["id"] for v in values]
    create(client, stranger, amount=str(other_value))
    assert len(records(client, stranger)) == 1
    for record_id in ids:
        path = f"{TRANSACTIONS}/{record_id}"
        change = {"amount": str(other_value), "expected_version": 1}
        assert client.get(path, headers=stranger).status_code == 404
        assert client.patch(path, headers=stranger, json=change).status_code == 404
        assert client.delete(path, headers=stranger).status_code == 404
    assert stored(harness, workspace) == (len(values), sum(values))


# Any text PostgreSQL can hold: no NUL and no lone surrogate (see the test below).
texts = st.text(
    st.characters(exclude_categories=["Cs"], exclude_characters="\x00"), max_size=300
)


@settings(max_examples=150, deadline=None)
@given(texts, texts, texts)
def test_text_and_metadata_come_back_as_they_were_sent(api, merchant, note, key):
    client, caller, _ = api
    _, owner = caller()
    sent = {"merchant": merchant, "description": note, "metadata": {key: [note, 1]}}
    made = create(client, owner, **sent)
    assert made.status_code == 201, made.text
    read = client.get(f"{TRANSACTIONS}/{made.json()['id']}", headers=owner).json()
    assert {name: read[name] for name in sent} == sent


@pytest.mark.xfail(
    strict=True,
    reason="bug in platform-cellkit 2.0.2: a NUL or a lone surrogate in a text field"
    " reaches the database driver and answers 500 instead of 422",
)
@pytest.mark.parametrize("value", ["a\x00b", "\ud800"])
def test_text_the_database_cannot_hold_is_refused(api, value):
    client, caller, _ = api
    _, owner = caller()
    answer = client.post(
        TRANSACTIONS,
        # json.dumps escapes the value, as a caller's JSON library would
        headers={**owner, "Content-Type": "application/json"},
        content=json.dumps(
            {
                "transaction_date": "2026-10-01",
                "transaction_type": "fee",
                "amount": 1,
                "merchant": value,
            }
        ),
    )
    assert answer.status_code == 422, answer.text
