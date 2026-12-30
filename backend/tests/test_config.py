import pytest

from gmap.domain.model.context import ContextPolicy
from gmap.entrypoints.agent.config import policy_from_env

WINDOW = 1_000_000


def test_with_nothing_set_the_built_in_limits_apply():
    assert policy_from_env({}, WINDOW) == ContextPolicy()


def test_a_deployment_can_lower_the_limits_to_try_compaction_on_a_small_chat():
    env = {"COMPACT_AT_TOKENS": "4000", "KEEP_RECENT_TOKENS": "800", "HARD_LIMIT_TOKENS": "9000"}
    policy = policy_from_env(env, WINDOW)
    assert (policy.compact_at, policy.keep_recent, policy.hard_limit) == (4_000, 800, 9_000)
    assert policy.reply_max == ContextPolicy().reply_max


def test_a_deployment_can_lower_the_limits_on_a_run():
    policy = policy_from_env({"MAX_ROUNDS": "2", "MAX_RUN_SECONDS": "30"}, WINDOW)
    assert (policy.max_rounds, policy.max_run_seconds) == (2, 30)


def test_limits_that_cannot_work_together_stop_the_function_from_starting():
    with pytest.raises(ValueError):
        policy_from_env({"COMPACT_AT_TOKENS": "100", "KEEP_RECENT_TOKENS": "200"}, WINDOW)


def test_a_limit_past_the_models_window_stops_the_function_from_starting():
    policy = policy_from_env({"HARD_LIMIT_TOKENS": "1000000"}, WINDOW)
    assert policy.hard_limit == WINDOW
    with pytest.raises(ValueError, match="window"):
        policy_from_env({"HARD_LIMIT_TOKENS": "1000001"}, WINDOW)


def test_a_limit_that_is_not_a_number_stops_the_function_from_starting():
    with pytest.raises(ValueError):
        policy_from_env({"COMPACT_AT_TOKENS": "lots"}, WINDOW)


def test_what_is_remembered_about_the_user_can_be_tuned_per_deployment():
    policy = policy_from_env(
        {"MEMORY_TOKENS": "1000", "LEARN_EVERY_MESSAGES": "4", "LEARN_MAX_TOKENS": "2000"}, WINDOW
    )
    assert (policy.memory_tokens, policy.learn_every, policy.learn_max) == (1_000, 4, 2_000)
