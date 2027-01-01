"""Apex business settings (read-only): the configuration an agent checks before it drafts taxes.

Wraps ``GET /api/business-settings`` (scope ``apex:settings.read``, capability
``businessSettings``: Business and Rental workspaces; a Personal workspace is refused).
Apex returns the names, workspace kind, fiscal year end (month and day) with the current
fiscal year's range, GST/HST registration status, reporting frequency, method and the
current reporting period, home-office percentage and when the settings were last saved.
A field that is not stored comes back null. Business, GST/HST, payroll and other CRA
program account numbers and bank details are never selected by Apex, so they cannot appear.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from gateway.config import get_settings
from gateway.providers.apex.client import (
    CAP_BUSINESS_SETTINGS,
    SCOPE_SETTINGS_READ,
    TRANSACTIONS_PROVIDER,
    WORKSPACE_ID_DESC,
    apex_call,
    apex_credentials,
)
from gateway.providers.base import CallContext, RiskLevel, ToolSpec


class GetBusinessSettingsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str = Field(..., description=WORKSPACE_ID_DESC)


def get_business_settings(
    args: GetBusinessSettingsInput, ctx: CallContext, session: Session
) -> Any:
    creds = apex_credentials(
        get_settings(),
        ctx,
        scopes=[SCOPE_SETTINGS_READ],
        workspace_id=args.workspace_id,
        capability=CAP_BUSINESS_SETTINGS,
    )
    return apex_call(get_settings(), creds, "GET", "/api/business-settings")


def register(registry) -> None:
    registry.add(
        ToolSpec(
            name="apex_get_business_settings",
            provider=TRANSACTIONS_PROVIDER,
            risk=RiskLevel.READ,
            read_only_hint=True,
            required_capability=CAP_BUSINESS_SETTINGS,
            description=(
                "Read a Business or Rental workspace's configuration (read-only; a Personal "
                "workspace is not supported): display and legal name, workspace kind, entity "
                "type and province when known, the fiscal year end as month and day with the "
                "current fiscal year's start and end dates (a year is labelled by the calendar "
                "year it ends in), GST/HST registration status, reporting frequency, method "
                "(regular or quick, with the rate) and the current reporting period's dates, "
                "home-office percentage, default currency and when the settings were last "
                "updated. Fields that are not stored are null. Check it before generating tax "
                "drafts or filing expenses. Business and GST/HST account numbers, payroll or "
                "other CRA program accounts and bank details are never returned."
            ),
            input_model=GetBusinessSettingsInput,
            handler=get_business_settings,
        )
    )
