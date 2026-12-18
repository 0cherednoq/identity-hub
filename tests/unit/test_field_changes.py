"""Классификация строк журнала и точная сверка числового остатка."""

from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from identity_hub.domain.field_changes import choose_kind, field_change
from identity_hub.domain.fields import FieldInfo

FIELD = FieldInfo("data.wallet.coins", "data", "wallet", ("coins",), "decimal", "Монеты", history=True)


@pytest.mark.parametrize(
    ("old", "new", "explicit", "history", "default", "correction", "kind"),
    [
        (None, 5, True, False, 0, False, "initial"),
        (None, 0, False, False, 0, False, None),
        (0, 5, True, False, 0, False, "initial"),
        (0, 5, True, True, 0, False, "change"),
        (3, 5, True, False, 0, False, "change"),
        (3, 5, True, True, 0, True, "correction"),
        (3, None, True, True, 0, False, "removed"),
        (None, None, True, False, None, False, None),
        (5, 5, True, True, 0, False, None),
    ],
)
def test_choose_kind(old, new, explicit, history, default, correction, kind) -> None:
    assert (
        choose_kind(old, new, explicit=explicit, has_history=history, default=default, correction=correction)
        == kind
    )


def test_numeric_equality_and_precision() -> None:
    assert field_change(FIELD, 1, "1.0", explicit=True, has_history=True, actor="test") is None
    change = field_change(
        FIELD,
        "10000000000000000000000000000.001",
        "10000000000000000000000000000.002",
        explicit=True,
        has_history=True,
        actor="test",
    )
    assert change is not None and change.delta == Decimal("0.001")


@given(
    st.lists(
        st.tuples(
            st.one_of(st.none(), st.decimals(places=3, min_value=-1000, max_value=1000)), st.booleans()
        ),
        min_size=1,
        max_size=100,
    )
)
def test_numeric_history_reconstructs_value(steps) -> None:
    old = None
    balance = None
    has_history = False
    for new, correction in steps:
        change = field_change(
            FIELD, old, new, explicit=True, has_history=has_history, correction=correction, actor="test"
        )
        if change is not None:
            has_history = True
            if change.kind == "initial":
                balance = change.new_num
            elif change.kind == "removed":
                balance = None
            else:
                assert balance is not None and change.delta is not None
                balance += change.delta
        assert balance == new
        old = new
