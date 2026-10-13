"""Local quota decision prototype. No network, panel writes or service control."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Decision:
    status: str
    block_new_connections: bool
    terminate_existing_required: bool
    affected_connections: tuple[str, ...]
    reason: str


def decide(*, used_bytes: int, limit_bytes: int, observation_age_ms: int,
           max_age_ms: int, issues: tuple[str, ...] = (),
           generation_stable: bool = True, exhaustion_latched: bool = False,
           enabled: bool = True, expired: bool = False) -> Decision:
    """A latch belongs to an account/period, never to a selected inbound.

    UNKNOWN requires operator policy; this prototype cannot allow traffic on
    missing evidence. A known exhausted account stays blocked through errors,
    restarts, extension and connection selection. Only a separately verified
    new period may clear the external latch. No byte-exact enforcement claim.
    """
    for value in (used_bytes, limit_bytes, observation_age_ms, max_age_ms):
        if type(value) is not int or value < 0:
            raise ValueError('NONNEGATIVE_INTEGER_REQUIRED')
    if max_age_ms == 0:
        raise ValueError('POSITIVE_FRESHNESS_REQUIRED')
    if not isinstance(issues, tuple) or not all(isinstance(i, str) for i in issues):
        raise ValueError('ISSUES_TUPLE_REQUIRED')
    for value in (generation_stable, exhaustion_latched, enabled, expired):
        if type(value) is not bool:
            raise ValueError('BOOLEAN_REQUIRED')
    both = ('primary', 'reserve')
    if not enabled or expired:
        return Decision('BLOCKED', True, True, both,
                        'disabled' if not enabled else 'expired')
    if exhaustion_latched or (limit_bytes > 0 and used_bytes >= limit_bytes):
        return Decision('EXHAUSTED', True, True, both, 'shared_quota_exhausted')
    if observation_age_ms > max_age_ms:
        return Decision('ACCOUNTING_STALE', True, False, both,
                        'valid_observation_timeout')
    if issues or not generation_stable:
        return Decision('UNKNOWN', False, False, (), 'accounting_policy_required')
    return Decision('BELOW_LIMIT', False, False, (),
                    'unlimited' if limit_bytes == 0 else 'observed_below_limit')
