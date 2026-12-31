from collections.abc import Callable
from typing import Any

from aws_durable_execution_sdk_python import DurableContext
from aws_durable_execution_sdk_python.config import (
    Duration,
    JitterStrategy,
    StepConfig,
    StepSemantics,
)
from aws_durable_execution_sdk_python.exceptions import StepError
from aws_durable_execution_sdk_python.retries import (
    RetryPresets,
    RetryStrategyConfig,
    create_retry_strategy,
)

from gmap.domain.exceptions.agent_exceptions import StepFailed, Transient

# Left alone, the SDK tries a failed step 6 times, whatever went wrong. Always pass a config.
NO_RETRY = StepConfig(retry_strategy=RetryPresets.none())
TRANSIENT_RETRY = StepConfig(
    retry_strategy=create_retry_strategy(
        RetryStrategyConfig(
            max_attempts=3,  # the first try included
            initial_delay=Duration.from_seconds(2),
            max_delay=Duration.from_seconds(20),
            backoff_rate=2.0,
            jitter_strategy=JitterStrategy.FULL,
            retryable_error_types=[Transient],
        )
    )
)
# For a step that calls the model, which costs the user money. It retries like TRANSIENT_RETRY, but
# if the function dies inside it, it is not run again: the step fails instead.
PAID_RETRY = StepConfig(
    retry_strategy=TRANSIENT_RETRY.retry_strategy,
    step_semantics=StepSemantics.AT_MOST_ONCE,
)
# For a step that costs nothing to repeat and leaves the user stuck if it never happens. About
# 4 to 8 minutes of waiting in all; a waiting durable function is not billed for compute.
PATIENT_RETRY = StepConfig(
    retry_strategy=create_retry_strategy(
        RetryStrategyConfig(
            max_attempts=10,
            initial_delay=Duration.from_seconds(2),
            max_delay=Duration.from_seconds(120),
            backoff_rate=2.0,
            jitter_strategy=JitterStrategy.HALF,
            retryable_error_types=[Transient],
        )
    )
)


class DurableSteps:
    def __init__(self, context: DurableContext) -> None:
        self._context = context

    def run(
        self,
        name: str,
        fn: Callable[[], Any],
        *,
        retry: bool = False,
        patient: bool = False,
        paid: bool = False,
    ) -> Any:
        if paid:
            config = PAID_RETRY
        else:
            config = PATIENT_RETRY if patient else TRANSIENT_RETRY if retry else NO_RETRY
        try:
            return self._context.step(lambda _: fn(), name=name, config=config)
        except StepError as error:
            # The SDK names our own classes in full ("gmap.domain.exceptions...ModelUnavailable")
            # and builtins by their short name. The port promises the class name.
            # Not chained: the original message could carry something we must not log.
            raise StepFailed(name, error.error_type.rsplit(".", 1)[-1]) from None
