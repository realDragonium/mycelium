"""Language tags shared by documents, writing profiles and localized media."""

import re
from typing import Annotated, Literal

from pydantic import AfterValidator


def normalize(value: str) -> str:
    match = re.fullmatch(
        r"([a-zA-Z]{2,3})(?:-([a-zA-Z]{4}))?(?:-([a-zA-Z]{2}|[0-9]{3}))?",
        value.strip(),
    )
    if not match:
        raise ValueError("Use a language tag such as nl, en-GB or zh-Hant-TW.")
    language, script, region = match.groups("")
    return "-".join(filter(None, (language.lower(), script.title(), region.upper())))


def from_storage(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return normalize(value)
    except ValueError:
        return None


Locale = Annotated[str, AfterValidator(normalize)]
MediaLocale = Literal["neutral"] | Locale


def preferences(locale: str) -> list[str]:
    parts = locale.split("-")
    return ["-".join(parts[:n]) for n in range(len(parts), 0, -1)] + ["neutral"]
