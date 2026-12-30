import time

from gmap.domain.model.ids import is_chat_id, is_run_id, new_id


def test_ids_have_a_prefix_and_a_fixed_shape():
    assert is_chat_id(new_id("c"))
    assert is_run_id(new_id("r"))
    assert not is_chat_id(new_id("r"))


def test_a_later_id_sorts_after_an_earlier_one():
    first = new_id("c")
    time.sleep(0.01)
    assert new_id("c") > first


def test_two_ids_made_in_the_same_millisecond_differ():
    assert len({new_id("c") for _ in range(1_000)}) == 1_000


def test_anything_else_is_not_an_id():
    for bad in ["", "c-", "c-XYZ", "../c-" + "a" * 22, "c-" + "a" * 21, "c-" + "a" * 23, None, 7]:
        assert not is_chat_id(bad)
