"""wger profile tool: who the connected account is and how it is configured."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel
from sqlalchemy.orm import Session

from gateway.providers.base import CallContext
from gateway.providers.wger import common as c


class GetProfileInput(BaseModel):
    pass


def get_profile(_args: GetProfileInput, ctx: CallContext, session: Session) -> Any:
    profile = c.api(ctx, session).get("userprofile")
    if not isinstance(profile, dict):
        return {}
    # Contact details are not needed for any tool and are not handed to the model.
    return {k: v for k, v in profile.items() if "email" not in k}


def register(registry) -> None:
    c.add_tool(
        registry,
        "get_profile",
        "Get the connected wger account's profile: username, preferred weight unit (kg or "
        "lb), height, birthdate, gender, activity settings and daily calorie goal. Read "
        "this first to learn which unit the user's weights are in.",
        GetProfileInput,
        get_profile,
    )
