"""Explicit saved product configuration for isolated tests."""

import tempfile
from pathlib import Path

from mycelium import github_credentials, product_settings, prompt_store

_directories: list[tempfile.TemporaryDirectory] = []


def connection():
    if not prompt_store.is_configured():
        directory = tempfile.TemporaryDirectory(prefix="mycelium-product-test-")
        _directories.append(directory)
        prompt_store.configure(Path(directory.name) / "prompts.db")
        conn = prompt_store.connection()
        prompt_store.migrate(conn)
        prompt_store.use_connection(conn)
    return prompt_store.connection()


def set_product(body: product_settings.Body) -> None:
    conn = connection()
    conn.execute(
        "INSERT INTO product_settings VALUES (?, 1, ?) ON CONFLICT(section) DO UPDATE SET body_json=excluded.body_json",
        (body.kind, body.model_dump_json()),
    )


def set_destination(
    name: str,
    *,
    owner: str,
    repo: str,
    base_branch: str,
    token_env: str,
    path_template: str = "docs/{slug}.md",
) -> None:
    """Save one GitHub documentation destination whose credential is the
    token in the environment variable `token_env`."""
    conn = connection()
    conn.execute(
        "INSERT OR REPLACE INTO github_credential_bindings VALUES (?, ?)",
        (name, github_credentials.Binding(token_env=token_env).model_dump_json()),
    )
    set_product(
        product_settings.DocumentationSettings(
            destinations=(
                product_settings.DestinationSettings(
                    name=name,
                    path_template=path_template,
                    owner=owner,
                    repo=repo,
                    base_branch=base_branch,
                    binding=name,
                ),
            )
        )
    )
