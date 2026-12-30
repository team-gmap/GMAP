from collections.abc import Mapping

from gmap.domain.model.context import ContextPolicy


def policy_from_env(env: Mapping[str, str], model_window: int) -> ContextPolicy:
    """The built-in limits, unless the deployment overrides them. The overrides exist so that
    compaction and the limits on a run can be tried on a small chat in a test deployment.

    `model_window` is the most the model in use can read: a larger request would be refused."""
    base = ContextPolicy()
    policy = ContextPolicy(
        compact_at=int(env.get("COMPACT_AT_TOKENS", base.compact_at)),
        keep_recent=int(env.get("KEEP_RECENT_TOKENS", base.keep_recent)),
        hard_limit=int(env.get("HARD_LIMIT_TOKENS", base.hard_limit)),
        summary_max=int(env.get("SUMMARY_MAX_TOKENS", base.summary_max)),
        reply_max=int(env.get("REPLY_MAX_TOKENS", base.reply_max)),
        max_messages=int(env.get("MAX_CONTEXT_MESSAGES", base.max_messages)),
        memory_tokens=int(env.get("MEMORY_TOKENS", base.memory_tokens)),
        learn_every=int(env.get("LEARN_EVERY_MESSAGES", base.learn_every)),
        learn_max=int(env.get("LEARN_MAX_TOKENS", base.learn_max)),
        max_rounds=int(env.get("MAX_ROUNDS", base.max_rounds)),
        max_run_seconds=int(env.get("MAX_RUN_SECONDS", base.max_run_seconds)),
    )
    if policy.hard_limit > model_window:
        raise ValueError("hard_limit must fit the model's window")
    return policy
