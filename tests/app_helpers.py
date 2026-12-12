"""HTTP test clients on a fresh data dir, and the two writes most tests seed with."""

import zlib

import numpy as np
from fastapi.testclient import TestClient

from mycelium import auth_store, embed, prompt_store, runtime, store


def _reset_server() -> None:
    store.reset_substrate()
    auth_store.reset()
    prompt_store.reset()
    runtime.ctx = None


def _app(tmp_path, monkeypatch, *, auth_mode: str = "off"):
    monkeypatch.setenv("MYCELIUM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("MYCELIUM_AUTH", auth_mode)
    monkeypatch.setenv("MYCELIUM_SESSION_SECRET", "test-session-secret")
    _reset_server()
    monkeypatch.setattr(embed, "embed", lambda t: [0.0] * 768)
    from mycelium.http import create_app

    return TestClient(create_app())


def _embed(text: str) -> list[float]:
    rng = np.random.default_rng(zlib.crc32(text.encode()) & 0xFFFFFFFF)
    return rng.standard_normal(768).astype(np.float32).tolist()


def _client(tmp_path, monkeypatch):
    monkeypatch.setattr(embed, "embed", _embed)
    monkeypatch.setenv("MYCELIUM_DATA_DIR", str(tmp_path))
    store.reset_substrate()
    runtime.ctx = None
    from mycelium.http import create_app

    return TestClient(create_app())


def _stmt(client, text):
    return client.post(
        "/upsert-statement",
        json={
            "kind": "event",
            "text": text,
            "mentions": [],
            "links": [],
            "allow_phrasing_violations": True,
        },
    ).json()["statement_id"]


def _entity(client, name):
    return client.post("/upsert-entity", json={"name": name, "description": ""}).json()[
        "entity_id"
    ]
