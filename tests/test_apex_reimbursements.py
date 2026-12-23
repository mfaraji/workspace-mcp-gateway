"""Reimbursement reads must use the reimbursement scope and capability."""

from unittest.mock import Mock
from uuid import uuid4

from gateway.providers.apex import reimbursements
from gateway.providers.base import CallContext


def test_reimbursement_reads_use_workspace_scoped_credentials(monkeypatch):
    settings = Mock()
    credentials = Mock()
    response = {"total": 42, "items": [{"transactionId": "expense"}]}
    resolve = Mock(return_value=credentials)
    call = Mock(return_value=response)
    monkeypatch.setattr(reimbursements, "get_settings", lambda: settings)
    monkeypatch.setattr(reimbursements, "apex_credentials", resolve)
    monkeypatch.setattr(reimbursements, "apex_call", call)
    ctx = CallContext(user_id=uuid4(), external_user_id="user", request_id="request")
    reimbursement_id = uuid4()

    assert (
        reimbursements.list_reimbursements(
            reimbursements.ListInput(workspace_id="business"), ctx, None
        )
        == response
    )
    resolve.assert_called_once_with(
        settings,
        ctx,
        scopes=["apex:reimbursements.read"],
        workspace_id="business",
        capability="reimbursements",
    )
    call.assert_called_once_with(settings, credentials, "GET", "/api/reimbursements")
    resolve.reset_mock()
    call.reset_mock()

    assert (
        reimbursements.get_reimbursement(
            reimbursements.GetInput(workspace_id="business", reimbursement_id=reimbursement_id),
            ctx,
            None,
        )
        == response
    )
    resolve.assert_called_once_with(
        settings,
        ctx,
        scopes=["apex:reimbursements.read"],
        workspace_id="business",
        capability="reimbursements",
    )
    call.assert_called_once_with(
        settings, credentials, "GET", f"/api/reimbursements/{reimbursement_id}"
    )
