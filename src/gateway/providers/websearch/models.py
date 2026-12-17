"""Tool input models and the provider-neutral result shapes."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from pydantic import AnyHttpUrl, BaseModel, Field


class SearchInput(BaseModel):
    query: str = Field(..., min_length=1, max_length=400, description="What to search the web for.")
    max_results: int = Field(
        5, ge=1, le=10, description="How many results to return (1-10, default 5)."
    )
    depth: Literal["basic", "deep"] = Field(
        "basic",
        description=(
            "'basic' is a fast general search. 'deep' searches more thoroughly and is slower "
            "and costlier: use it for research questions, not for simple lookups."
        ),
    )
    include_images: bool = Field(
        False,
        description=(
            "Also return pictures related to the query (url + description), for when seeing the "
            "thing helps: a part, a plant, a pill, a button, a place. Show only these urls."
        ),
    )


class FetchInput(BaseModel):
    url: AnyHttpUrl = Field(..., description="The http(s) page to read.")
    max_chars: int = Field(
        20000,
        ge=500,
        le=100000,
        description="Cut the returned markdown to this many characters (default 20000).",
    )


@dataclass(frozen=True)
class SearchHit:
    title: str
    url: str
    snippet: str
    published_date: str | None = None

    def as_dict(self) -> dict:
        return {
            "title": self.title,
            "url": self.url,
            "snippet": self.snippet,
            "published_date": self.published_date,
        }


@dataclass(frozen=True)
class SearchImage:
    url: str
    description: str = ""

    def as_dict(self) -> dict:
        return {"url": self.url, "description": self.description}


@dataclass(frozen=True)
class PageResult:
    url: str
    title: str | None
    markdown: str
