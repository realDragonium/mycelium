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
    from mycelium import embed
    from mycelium.http import create_app

    with (
        socket.socket() as sock,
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
