"""Run the built UI against a disposable local instance with no provider calls."""

import os
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

import uvicorn


def run(data_dir: str) -> None:
    for key in list(os.environ):
        if key.startswith(("MYCELIUM_", "ANTHROPIC_", "OPENAI_")):
            del os.environ[key]
    os.environ.update(
        MYCELIUM_DATA_DIR=data_dir,
        MYCELIUM_AUTH="off",
        MYCELIUM_DISABLE_BACKGROUND_WORK="1",
    )
    from docgen_helpers import written_document
    from mycelium import (
        agent_tasks,
        docgen,
        embed,
        ingest,
        model_settings,
        runtime,
        store,
    )
    from mycelium.http import create_app
    from mycelium.ingest.draft import DraftEmitter
    from settings_helpers import save_model

    ingestion_attempts = 0

    def extract(
        text: str, *, emitter: DraftEmitter, **_kwargs: object
    ) -> ingest.IngestResult:
        nonlocal ingestion_attempts
        assert text == "Workspace export has changed."
        ingestion_attempts += 1
        if ingestion_attempts == 1:
            return ingest.NothingToIngest(reason="degraded provider unavailable")
        draft, _ = emitter.create(
            title="Change description",
            kind="upsert_entity",
            payload={"name": "Workspace export", "description": "Updated export."},
        )
        return ingest.DraftCreated(
            draft_id=draft,
            ops=[ingest.ProposedOp(op="upsert_entity", payload={}, rationale="update")],
            flagged=["edge dropped: incorrect direction"],
            skipped_duplicates=["already known"],
        )

    attempts = 0

    def write_document(prompt: str, **_kwargs: object) -> docgen.DocumentWritten:
        nonlocal attempts
        assert prompt in ("Write an invoice export guide.", "Translate this guide.")
        attempts += 1
        if attempts == 1:
            raise RuntimeError("The writer was unavailable")
        [source] = store.substrate_connection().execute(
            "SELECT id, text FROM statements"
        )
        if prompt == "Translate this guide.":
            assert _kwargs["locale"] == "nl-NL"
            return written_document(
                title="Facturen exporteren",
                body="# Facturen exporteren\n\nDe export bevat facturen.",
                statement_ids=[source["id"]],
                cited_statements={source["id"]: source["text"]},
            )
        return written_document(
            title="Invoice export guide",
            body="# Invoice export guide\n\nExports include invoices.",
            statement_ids=[source["id"]],
            cited_statements={source["id"]: source["text"]},
        )

    with (
        socket.socket() as sock,
        patch.object(model_settings, "claude_configuration_error", return_value=None),
        patch.object(ingest, "run_ingest", side_effect=extract),
        patch.object(docgen, "run_docgen", side_effect=write_document),
        patch.object(embed, "embed", return_value=[1.0] + [0.0] * 767),
        patch.object(
            embed,
            "embed_many",
            side_effect=lambda texts: [embed.embed(t) for t in texts],
        ),
    ):
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(create_app(), log_level="error"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]})
        thread.start()
        try:
            while not server.started:
                if not thread.is_alive():
                    raise RuntimeError("Browser test server failed to start")
                time.sleep(0.05)
            save_model("ingest", provider="claude", claude_model="claude-sonnet-5-5")
            save_model("docgen", provider="claude", claude_model="claude-sonnet-5-5")
            agent_tasks.create(
                runtime.drafts_db(), "alias_discovery", subject_id=None, state={}
            )
            subprocess.run(
                ["node", "tests/browser.mjs", url],
                cwd=Path(__file__).resolve().parents[1] / "frontend",
                check=True,
                timeout=120,
            )
        finally:
            server.should_exit = True
            thread.join()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        run(directory)
