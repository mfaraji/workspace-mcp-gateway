"""Fitness coaching tools: strategy, plan batches, rebalancing and context, on wger + Capella.

wger keeps everything it models (routines, logs, body weight, nutrition). Capella keeps what wger
has no place for: the personal assessment (encrypted), strategy versions, plan revisions,
recovery check-ins and idempotency records. See ``docs/wger.md``.
"""


def register(registry) -> None:
    """Register the five coaching tools (imports are local: the modules import this package)."""
    from gateway.providers.wger.coaching import (
        checkins,
        context,
        plan_create,
        plan_rebalance,
        strategy,
    )

    for module in (context, strategy, checkins, plan_create, plan_rebalance):
        module.register(registry)
