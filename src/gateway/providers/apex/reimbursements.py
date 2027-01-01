"""Read recorded reimbursement payments and their linked expense transactions."""

from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from gateway.config import get_settings
from gateway.providers.apex.client import (
    CAP_REIMBURSEMENTS,
    SCOPE_REIMBURSEMENTS_READ,
    TRANSACTIONS_PROVIDER,
    WORKSPACE_ID_DESC,
    apex_call,
    apex_credentials,
)
from gateway.providers.base import CallContext, RiskLevel, ToolSpec


class ListInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str = Field(..., description=WORKSPACE_ID_DESC)


class GetInput(ListInput):
    reimbursement_id: UUID = Field(
        ..., description="Reimbursement id from apex_reimbursements_list."
    )


def _read(ctx: CallContext, workspace_id: str, path: str) -> Any:
    settings = get_settings()
    credentials = apex_credentials(
        settings,
        ctx,
        scopes=[SCOPE_REIMBURSEMENTS_READ],
        workspace_id=workspace_id,
        capability=CAP_REIMBURSEMENTS,
    )
    return apex_call(settings, credentials, "GET", path)


def list_reimbursements(args: ListInput, ctx: CallContext, session: Session) -> Any:
    return _read(ctx, args.workspace_id, "/api/reimbursements")


def get_reimbursement(args: GetInput, ctx: CallContext, session: Session) -> Any:
    return _read(ctx, args.workspace_id, f"/api/reimbursements/{args.reimbursement_id}")


def register(registry) -> None:
    common = {
        "provider": TRANSACTIONS_PROVIDER,
        "required_capability": CAP_REIMBURSEMENTS,
        "risk": RiskLevel.READ,
        "read_only_hint": True,
    }
    registry.add(
        ToolSpec(
            name="apex_reimbursements_list",
            description=(
                "List recorded reimbursement payments in a Business workspace, newest first, "
                "with payment dates, amounts, payment account ids and linked expenses. "
                "Use the recorded total and item amounts from Apex."
            ),
            input_model=ListInput,
            handler=list_reimbursements,
            **common,
        )
    )
    registry.add(
        ToolSpec(
            name="apex_reimbursements_get",
            description=(
                "Retrieve one recorded reimbursement, including its payment date, total, note, "
                "payment account id and the associated expense bank transactions. The payment "
                "account id identifies the recorded account; Apex does not store a link to a "
                "bank transaction for the reimbursement payment itself."
            ),
            input_model=GetInput,
            handler=get_reimbursement,
            **common,
        )
    )
