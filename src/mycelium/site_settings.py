"""Administrative site destinations, separate from document pull requests."""

from __future__ import annotations

import os
import re
import sqlite3
from typing import TYPE_CHECKING, Annotated, Literal
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    model_validator,
)

if TYPE_CHECKING:
    from .docgen import site_publishers as publishers

SCHEMA = """
CREATE TABLE IF NOT EXISTS site_destinations (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    settings TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS site_uploads (
    target TEXT PRIMARY KEY,
    receipt TEXT NOT NULL,
    files TEXT NOT NULL
);
"""

AWS = "AWS workload identity"
Provider = Literal["aws", "s3"]
Name = Annotated[str, Field(min_length=1, max_length=100, pattern=r"^[^\x00-\x1f]+$")]
EnvName = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class Compatible(Model):
    endpoint: str
    access_key_env: EnvName
    secret_key_env: EnvName


class Connection(Model):
    name: Name
    provider: Provider


def services() -> dict[str, Compatible]:
    try:
        entries = TypeAdapter(dict[Name, Compatible]).validate_json(
            os.getenv("MYCELIUM_SITE_CONNECTIONS") or "{}"
        )
        if AWS not in entries:
            return entries
    except ValidationError:
        pass
    raise ValueError("Check MYCELIUM_SITE_CONNECTIONS on the server.")


def choices() -> list[Connection]:
    return [Connection(name=AWS, provider="aws")] + [
        Connection(name=name, provider="s3") for name in sorted(services())
    ]


class Destination(Model):
    name: Name
    # Older standalone destinations have no group. Named websites share their
    # rendering settings across targets, never their storage or public URL.
    website: str = Field(default="", max_length=100, pattern=r"^[^\x00-\x1f]*$")
    provider: Provider
    connection: Name
    bucket: str = Field(max_length=63)
    region: str = Field(max_length=63)
    prefix: str = Field(default="", max_length=500)
    distribution_id: str = Field(default="", max_length=64)
    selective_invalidation: bool = False
    public_url: str = Field(max_length=2000)
    profile: str = Field(min_length=1, max_length=200)
    renderer: Literal["native", "bundle", "astro"]
    title: str = Field(default="", max_length=200)
    repository: str = Field(default="", max_length=200)
    ref: str = Field(default="", max_length=200)
    site_module: str = Field(
        default="",
        max_length=200,
        pattern=r"^(?:src/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+\.ts)?$",
    )

    @model_validator(mode="after")
    def valid(self) -> Destination:
        if self.renderer == "astro":
            from .docgen import site_source

            site_source.validate(self.repository, self.ref)
        elif self.repository or self.site_module or self.ref:
            raise ValueError(
                "Only an Astro build uses a repository, ref or URL module."
            )
        try:
            url = urlsplit(self.public_url)
            valid = (
                url.scheme == "https"
                and url.hostname
                and url.username is None
                and url.port != 0
                and not re.search(r"[?#\\\s\x00-\x1f]", self.public_url)
            )
        except ValueError:
            valid = False
        if not valid:
            raise ValueError(
                "Use an HTTPS site address without credentials, query or fragment."
            )
        if self.selective_invalidation and (
            not self.distribution_id or self.prefix or url.path not in ("", "/")
        ):
            raise ValueError(
                "Refreshing individual paths requires CloudFront and a root site without a prefix."
            )
        return self

    def target(self) -> publishers.S3Target:
        from .docgen import (
            site_publishers as publishers,  # local import: docgen reads product settings
        )

        service = None
        if self.provider == "s3":
            service = services().get(self.connection)
            if not service or self.distribution_id:
                raise ValueError(
                    "Choose an S3-compatible connection and clear CloudFront."
                )
        elif self.connection != AWS:
            raise ValueError("Choose the AWS workload identity.")
        target = publishers.S3Target(
            bucket=self.bucket,
            region=self.region,
            prefix=self.prefix,
            distribution_id=self.distribution_id,
            endpoint=service.endpoint if service else "",
            access_key_env=service.access_key_env if service else "",
            secret_key_env=service.secret_key_env if service else "",
        )
        publishers.validate_target(target)
        private = urlsplit(os.getenv("MYCELIUM_MEDIA_STORE", "").strip())
        if self.bucket == private.netloc:
            raise ValueError(
                "Use a separate bucket for public sites and private media."
            )
        return target


class Settings(Model):
    revision: int = Field(default=0, ge=0)
    destinations: list[Destination] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def unique(self) -> Settings:
        names = {d.name.casefold() for d in self.destinations}
        if len(names) != len(self.destinations):
            raise ValueError("Site destination names must be unique.")
        websites: dict[str, tuple[str, ...]] = {}
        for d in self.destinations:
            if d.website:
                shared = (
                    d.website,
                    d.profile,
                    d.renderer,
                    d.title,
                    d.repository,
                    d.ref,
                    d.site_module,
                )
                if websites.setdefault(d.website.casefold(), shared) != shared:
                    raise ValueError(
                        "Use the same profile and builder for all destinations of a website."
                    )
        return self


def read(conn: sqlite3.Connection) -> Settings:
    row = conn.execute("SELECT settings FROM site_destinations").fetchone()
    return Settings.model_validate_json(row[0]) if row else Settings()


def write(conn: sqlite3.Connection, settings: Settings) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO site_destinations VALUES (1, ?)",
        (settings.model_dump_json(),),
    )
