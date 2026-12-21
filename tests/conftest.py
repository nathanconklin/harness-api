import asyncio
from contextlib import contextmanager

import httpx
import pytest

from harness_api.app import create_app
from harness_api.config import Settings
from harness_api.security import Auth, init_secret
from harness_api.storage import Store


class FakeClock:
    value = 1800000000.0

    def now(self):
        return self.value

    def mono(self):
        return self.value


class Headers(dict):
    def __repr__(self):
        return "<redacted headers>"


@pytest.fixture
def deployment(tmp_path):
    cfg = Settings(
        project_root=tmp_path / "project",
        data_root=tmp_path / "data",
        runtime_root=tmp_path / "runtime",
        verifier_secret=tmp_path / "verifier",
    )
    cfg.project_root.mkdir()
    clock = FakeClock()
    init_secret(cfg.verifier_secret)
    db = Store(cfg, clock)
    auth = Auth(db)
    db.sql("INSERT INTO owners VALUES('alice','Alice'),('bob','Bob')")
    tokens = [auth.issue(owner, "test") for owner in ("alice", "alice", "bob")]
    db.close()
    return cfg, clock, [Headers(Authorization="Bearer " + t) for t in tokens]


class Local:
    def __init__(self, runner, client):
        self.runner = runner
        self.client = client

    def __getattr__(self, verb):
        return lambda *args, **kwargs: self.runner.run(getattr(self.client, verb)(*args, **kwargs))


@contextmanager
def gateway(deployment, *, enrollment=None):
    cfg, clock, auth = deployment
    app = create_app(cfg, simulation=True, testing=True, clock=clock, enrollment=enrollment)
    with asyncio.Runner() as runner:
        # Keep cross-thread completion callbacks moving even in socketpair-denying CI.
        loop = runner.get_loop()

        def wake():
            loop.call_later(0.02, wake)

        wake()
        lifespan = app.router.lifespan_context(app)
        runner.run(lifespan.__aenter__())
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://localhost", headers=auth[0]
        )
        try:
            yield Local(runner, client), app.state.runs, auth, clock
        finally:
            runner.run(client.aclose())
            runner.run(lifespan.__aexit__(None, None, None))


@pytest.fixture
def env(deployment):
    with gateway(deployment) as state:
        yield state
