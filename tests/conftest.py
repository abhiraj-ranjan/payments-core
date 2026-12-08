from __future__ import annotations

from collections.abc import AsyncIterator

import pytest

from .helpers import TestEnv, close_test_env, create_test_env


@pytest.fixture(scope="module")
async def env() -> AsyncIterator[TestEnv]:
    """A fresh database + app for each test file. Test files that need special
    settings define their own `env` fixture with overrides."""
    e = await create_test_env()
    yield e
    await close_test_env(e)


@pytest.fixture(autouse=True)
async def _ledger_audit_after_each_test(request: pytest.FixtureRequest) -> AsyncIterator[None]:
    """After EVERY test that uses a database, the full ledger audit must pass and
    no fault injection may stay armed."""
    yield
    if "env" in request.fixturenames:
        e: TestEnv = request.getfixturevalue("env")
        e.ctx.faults.clear()
        await e.assert_ledger_ok()
