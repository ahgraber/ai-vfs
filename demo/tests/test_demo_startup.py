"""Smoke test of the demo's startup: `serve` runs end to end with its outside services replaced.

The model endpoint, the web server, and MLflow tracing are stand-ins; the world, the agent,
and the app are real, so a startup call that binds its arguments wrongly fails here instead
of when the demo starts.
"""

from __future__ import annotations

import inspect
import os
import pathlib
from types import SimpleNamespace

import demo.backend.__main__ as main_mod
from demo.backend.config import Settings
import demo.backend.model_info as model_info_mod
import demo.backend.tracing as tracing_mod
import httpx
from pyleak import no_task_leaks
import pytest

from fastapi import FastAPI

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]


@pytest.mark.asyncio
async def test_serve_starts_and_tears_down_with_stand_in_services(monkeypatch, capsys):
    settings = Settings(
        AIVFS_MODEL="smoke-model",
        OPENAI_BASE_URL="http://endpoint.test/v1",
        OPENAI_API_KEY="smoke-key",
        AIVFS_API_STYLE="chat",
        AIVFS_TOOLS="all",
        AIVFS_CONTEXT_TOKENS=32_768,
        AIVFS_COMPACT_FRACTION=0.6,
        AIVFS_HOST="127.0.0.1",
        AIVFS_PORT=7999,
        AIVFS_REPO_ROOT=REPO_ROOT,
        AIVFS_MLFLOW=True,
        AIVFS_MLFLOW_PORT=5999,
        AIVFS_MLFLOW_EXPERIMENT="smoke",
    )
    calls: dict[str, object] = {}

    def fake_get(url, *, headers=None, timeout=None):
        calls["probe"] = (url, headers)
        payload = {"data": [{"id": "smoke-model", "max_model_len": 65_536}]}
        return httpx.Response(200, json=payload, request=httpx.Request("GET", url))

    tracing = SimpleNamespace(url="http://127.0.0.1:5999")

    # Each tracing stand-in binds its arguments against the real function, so a call that
    # no longer fits the real signature fails here as it would at startup.
    start_signature = inspect.signature(tracing_mod.start_tracing)
    stop_signature = inspect.signature(tracing_mod.stop_tracing)

    async def fake_start_tracing(*args, **kwargs):
        start_signature.bind(*args, **kwargs)
        calls["start_tracing"] = (args, kwargs)
        return tracing

    def fake_stop_tracing(*args, **kwargs):
        stop_signature.bind(*args, **kwargs)
        calls["stop_tracing"] = (args, kwargs)

    class FakeServer:
        def __init__(self, config):
            self.config = config

        async def serve(self):
            calls["server"] = self.config
            calls["world_dir_during_serve"] = calls["start_tracing"][0][0]
            assert os.path.isdir(calls["world_dir_during_serve"])

    monkeypatch.setattr(model_info_mod.httpx, "get", fake_get)
    monkeypatch.setattr(tracing_mod, "start_tracing", fake_start_tracing)
    monkeypatch.setattr(tracing_mod, "stop_tracing", fake_stop_tracing)
    monkeypatch.setattr(main_mod.uvicorn, "Server", FakeServer)

    async with no_task_leaks(action="raise"):
        await main_mod.serve(settings)

    assert calls["probe"] == ("http://endpoint.test/v1/models", {"Authorization": "Bearer smoke-key"})
    world_dir = calls["world_dir_during_serve"]
    assert calls["start_tracing"] == ((world_dir,), {"host": "127.0.0.1", "port": 5999, "experiment": "smoke"})
    config = calls["server"]
    assert (type(config.app), config.host, config.port) == (FastAPI, "127.0.0.1", 7999)
    assert calls["stop_tracing"] == ((tracing,), {})
    assert not os.path.exists(world_dir)
    assert "context   : 65536 tokens (endpoint:max_model_len)" in capsys.readouterr().out
