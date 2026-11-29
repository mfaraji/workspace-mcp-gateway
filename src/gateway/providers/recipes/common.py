"""Shared plumbing for recipe tools: repository access and error mapping."""

from __future__ import annotations

from gateway.config import get_settings
from gateway.providers.recipes.models import DOC_TYPE
from gateway.storage.capella import tool_errors
from gateway.storage.capella.client import get_client
from gateway.storage.capella.repository import OwnedDocumentRepository

PROVIDER = "recipes"

RECIPES_UI = "ui://recipes/book"
UI_NOTE = (
    "Shows an interactive recipe book in the chat (browse, servings scaler, rate, edit, delete): "
    "do not repeat the recipe in text; summarise or answer follow-ups instead."
)

NOT_FOUND_MESSAGE = "Recipe not found."
classify_storage_error = tool_errors.classify_storage_error


def get_repository() -> OwnedDocumentRepository:
    """Owner-scoped repository over ``<bucket>.<recipes scope>.<recipes collection>``."""
    settings = get_settings()
    return OwnedDocumentRepository(
        get_client(settings),
        scope=settings.capella_recipes_scope,
        collection=settings.capella_recipes_collection,
        doc_type=DOC_TYPE,
    )


def storage_errors(not_found: str = NOT_FOUND_MESSAGE):
    """Storage errors as ``ToolError``; "not found" says it was a recipe."""
    return tool_errors.storage_errors(not_found)
