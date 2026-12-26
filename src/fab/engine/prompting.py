"""Rendering goose stage prompts from the Jinja2 templates in ``fab/engine/prompts/``."""

from __future__ import annotations

from functools import cache
from typing import Any

from jinja2 import Environment, PackageLoader, StrictUndefined, select_autoescape


@cache
def _env() -> Environment:
    return Environment(
        loader=PackageLoader("fab.engine", "prompts"),
        # Prompts are markdown for a model, not HTML: escaping would corrupt them.
        autoescape=select_autoescape(enabled_extensions=(), default=False),
        undefined=StrictUndefined,  # a missing variable is a bug, not an empty string
        keep_trailing_newline=True,
        trim_blocks=False,
    )


def render(template: str, **variables: Any) -> str:
    text = _env().get_template(template).render(**variables)
    return text.strip() + "\n"
