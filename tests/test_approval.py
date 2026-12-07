"""Offline approval policy regression tests."""
from qman.approval import Approval, ApprovalState, Proposal, authorized, requires_approval


def test_same_model_no_new_cost():
    p = Proposal("task", "codex", "m1", "codex", "m1", False)
    assert not requires_approval(p)
    assert authorized(p, None)


def test_free_switch_still_requires_approval():
    p = Proposal("task", "opencode", "free-a", "opencode", "free-b", False)
    assert requires_approval(p)
    assert not authorized(p, None)
    assert not authorized(p, Approval("task", "opencode", "free-b", False, ApprovalState.DENIED, "owner"))
    assert authorized(p, Approval("task", "opencode", "free-b", False, ApprovalState.APPROVED, "owner"))


def test_paid_same_model_requires_approval():
    p = Proposal("task", "vertex", "m1", "vertex", "m1", True, 1.5)
    assert requires_approval(p)
    assert not authorized(p, None)
    assert not authorized(p, Approval("task", "vertex", "m1", False, ApprovalState.APPROVED, "owner"))
    assert not authorized(p, Approval("other", "vertex", "m1", True, ApprovalState.APPROVED, "owner"))
    assert authorized(p, Approval("task", "vertex", "m1", True, ApprovalState.APPROVED, "owner"))
