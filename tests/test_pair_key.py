"""pair_key: one key per pair of accounts, whatever the direction (#28, used by S2-04)."""

import pytest
from bson import ObjectId

from app.connections.store import ConnectionStatus, pair_key

ADA = "6b0b8e4c90f036645dc31e47"
ALAN = "6b0b8e4c90f036645dc31e48"


def test_the_key_is_the_two_ids_sorted_and_joined():
    assert pair_key(ALAN, ADA) == f"{ADA}:{ALAN}"


def test_the_direction_does_not_matter():
    assert pair_key(ADA, ALAN) == pair_key(ALAN, ADA)


def test_object_ids_and_strings_give_the_same_key():
    assert pair_key(ObjectId(ADA), ALAN) == pair_key(ADA, ObjectId(ALAN)) == f"{ADA}:{ALAN}"


def test_upper_case_hex_gives_the_same_key():
    assert pair_key(ADA.upper(), ALAN) == f"{ADA}:{ALAN}"


def test_an_account_cannot_be_paired_with_itself():
    with pytest.raises(ValueError, match="two different accounts"):
        pair_key(ADA, ObjectId(ADA))


@pytest.mark.parametrize("bad", ["", "not-an-id", ADA[:-1], f"{ADA}:{ALAN}", None])
def test_anything_but_an_account_id_is_refused(bad):
    with pytest.raises(ValueError, match="not an account id"):
        pair_key(bad, ALAN)


def test_statuses_match_the_data_model():
    assert [s.value for s in ConnectionStatus] == ["pending", "accepted", "rejected"]
