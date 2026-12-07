"""Pure deterministic selection: no clock, database, network, or provider calls."""

from collections.abc import Mapping, Sequence

from .models import Account, Auth, Decision, Location, Observation, Pool, Quality, Quota, Request, quota_state, valid_nonnegative_number


def select(request: Request, accounts: Sequence[Account], locations: Sequence[Location],
           pools: Sequence[Pool], observations: Mapping[str, Observation],
           active_counts: Mapping[str, int], *, now: float) -> Decision:
    def deny(reason):
        return Decision(request.provider, request.model, None, reason, Quality.UNKNOWN)

    if (request.provider, request.model) not in request.approved:
        return deny("upstream_model_not_approved")
    if not valid_nonnegative_number(now):
        return deny("invalid_clock")
    if not valid_nonnegative_number(request.auth_max_age) or request.auth_max_age == 0:
        return deny("invalid_auth_freshness")
    eligible, rejected = [], []
    for account in sorted(accounts, key=lambda a: a.id):
        reason = None
        quality = Quality.AUTHORITATIVE
        if account.provider != request.provider or request.model not in account.models:
            reason = "provider_or_model_mismatch"
        elif not account.enabled or not account.authorized:
            reason = "disabled_or_unauthorized"
        elif request.machine not in account.machines or request.client not in account.clients:
            reason = "machine_or_client_forbidden"
        else:
            location = next((l for l in locations if (l.account_id, l.machine, l.client)
                             == (account.id, request.machine, request.client)), None)
            if location is None or location.auth not in (Auth.READY, Auth.EXPIRING):
                reason = "login_required_or_unverified"
            elif (location.checked_at > now or now - location.checked_at >= request.auth_max_age
                  or (location.expires_at is not None and location.expires_at <= now)):
                reason = "auth_stale_or_expired"
            elif active_counts.get(account.id, 0) >= account.max_concurrency:
                reason = "concurrency_limit"
            else:
                applicable = [p for p in pools if p.account_id == account.id
                              and request.model in p.models]
                states = [quota_state(observations.get(p.id), now) for p in applicable]
                if Quota.EXHAUSTED in states:
                    reason = "quota_exhausted_wait_for_verified_reset"
                elif not states or Quota.UNKNOWN in states:
                    if request.allow_unknown:
                        quality = Quality.UNKNOWN
                    else:
                        reason = "quota_unknown_or_stale"
                elif any(observations[p.id].quality == Quality.ESTIMATED for p in applicable):
                    quality = Quality.ESTIMATED
        if reason:
            rejected.append((account.id, reason))
        else:
            eligible.append((account, quality))
    eligible.sort(key=lambda item: (item[0].id != request.preferred_account,
                                   active_counts.get(item[0].id, 0), item[0].id))
    if not eligible:
        return Decision(request.provider, request.model, None, "no_eligible_account",
                        Quality.UNKNOWN, rejected=tuple(rejected))
    account, quality = eligible[0]
    return Decision(request.provider, request.model, account.id, "eligible_with_unknown_quota"
                    if quality == Quality.UNKNOWN else "eligible", quality,
                    tuple(a.id for a, _ in eligible[1:]), tuple(rejected))
