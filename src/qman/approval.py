"""Deterministic model-switch and spend authorization; no provider execution.

Legacy in-memory policy helper, not a durable execution authorization. Offline
persistent proposals use qman.workflow instead. Neither authenticates operators
or authorizes production execution; see docs/APPROVALS.md.
"""
from dataclasses import dataclass
from enum import StrEnum


class ApprovalState(StrEnum):
    WAITING = "awaiting_approval"
    APPROVED = "approved"
    DENIED = "denied"


@dataclass(frozen=True)
class Proposal:
    task_id: str
    current_provider: str
    current_model: str
    target_provider: str
    target_model: str
    paid: bool
    estimated_cost_usd: float | None = None

    def __post_init__(self):
        from math import isfinite
        if not all((self.task_id, self.current_provider, self.current_model,
                    self.target_provider, self.target_model)):
            raise ValueError("proposal identity is required")
        if self.estimated_cost_usd is not None and (
                not isfinite(self.estimated_cost_usd) or self.estimated_cost_usd < 0):
            raise ValueError("invalid cost estimate")


@dataclass(frozen=True)
class Approval:
    task_id: str
    target_provider: str
    target_model: str
    paid: bool
    state: ApprovalState
    operator_id: str

    def __post_init__(self):
        object.__setattr__(self, "state", ApprovalState(self.state))


def requires_approval(proposal: Proposal) -> bool:
    return (proposal.paid or
            (proposal.current_provider, proposal.current_model) !=
            (proposal.target_provider, proposal.target_model))


def authorized(proposal: Proposal, approval: Approval | None) -> bool:
    """Fail closed on absent, denied, or mismatched approvals.

    Trusted upstream code must verify operator identity and bind approvals
    to a single immutable request; this function never authenticates operators.
    """
    if not requires_approval(proposal):
        return True
    return bool(
        approval is not None
        and approval.state == ApprovalState.APPROVED
        and approval.operator_id
        and approval.task_id == proposal.task_id
        and approval.target_provider == proposal.target_provider
        and approval.target_model == proposal.target_model
        and approval.paid == proposal.paid
    )
