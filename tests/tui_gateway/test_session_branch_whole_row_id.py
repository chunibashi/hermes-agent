"""``session.branch_whole`` must accept the bubble-branch ``row_id`` param.

LOCAL regression pin (kept out of the upstream test files, which upstream keeps
restructuring): upstream declared ``SessionBranchWholeParams`` with only
``name`` while the desktop bubble branch still sends ``row_id`` (the handler
``_branch_live`` has always read it). With ``extra="forbid"`` the request then
answered ``4000 invalid params for session.branch_whole: row_id: Extra inputs
are not permitted`` and the branch button died.
"""

from tui_gateway.contracts.sessions import SessionBranchWholeParams


def test_branch_whole_params_accept_row_id():
    params = SessionBranchWholeParams.model_validate({"session_id": "parent", "row_id": 7})
    assert params.row_id == 7
    assert params.count is None


def test_branch_whole_params_accept_count():
    params = SessionBranchWholeParams.model_validate({"session_id": "parent", "count": 3})
    assert params.count == 3
    assert params.row_id is None


def test_branch_whole_params_still_reject_unknown_fields():
    """The contract keeps ``extra="forbid"`` — only the fields the handler reads are allowed."""
    import pytest

    with pytest.raises(Exception):
        SessionBranchWholeParams.model_validate({"session_id": "parent", "not_a_param": 1})
