import pytest

from gmap.domain.context import ContextPolicy
from gmap.handlers.config import policy_from_env


def test_with_nothing_set_the_built_in_limits_apply():
    assert policy_from_env({}) == ContextPolicy()


def test_a_deployment_can_lower_the_limits_to_try_compaction_on_a_small_chat():
    env = {"COMPACT_AT_TOKENS": "4000", "KEEP_RECENT_TOKENS": "800", "HARD_LIMIT_TOKENS": "9000"}
    policy = policy_from_env(env)
    assert (policy.compact_at, policy.keep_recent, policy.hard_limit) == (4_000, 800, 9_000)
    assert policy.reply_max == ContextPolicy().reply_max


def test_limits_that_cannot_work_together_stop_the_function_from_starting():
    with pytest.raises(ValueError):
        policy_from_env({"COMPACT_AT_TOKENS": "100", "KEEP_RECENT_TOKENS": "200"})


def test_a_limit_that_is_not_a_number_stops_the_function_from_starting():
    with pytest.raises(ValueError):
        policy_from_env({"COMPACT_AT_TOKENS": "lots"})


def test_what_is_remembered_about_the_user_can_be_tuned_per_deployment():
    policy = policy_from_env(
        {"MEMORY_TOKENS": "1000", "LEARN_EVERY_MESSAGES": "4", "LEARN_MAX_TOKENS": "2000"}
    )
    assert (policy.memory_tokens, policy.learn_every, policy.learn_max) == (1_000, 4, 2_000)
