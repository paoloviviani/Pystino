"""A service that fails to stop must not skip the closes after it."""

from __future__ import annotations

import httpx
import pytest
from gateway.config import Settings
from gateway.main import create_app, init_app_state, shutdown_app_state


async def test_a_stop_that_raises_is_logged_and_the_later_closes_still_run(
    settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    app = create_app(settings)
    await init_app_state(app, settings, upstream_http=httpx.AsyncClient())

    async def broken_stop() -> None:
        raise RuntimeError("stop broke")

    app.state.quota_notifier.stop = broken_stop
    disposed: list[bool] = []
    real_engine = app.state.engine

    class RecordingEngine:
        """Stands in for the engine: `AsyncEngine.dispose` is read-only."""

        async def dispose(self) -> None:
            disposed.append(True)
            await real_engine.dispose()

        def __getattr__(self, name: str) -> object:
            return getattr(real_engine, name)

    app.state.engine = RecordingEngine()
    await shutdown_app_state(app)

    # The app's logging is configured to stdout (not propagated to caplog).
    out = capsys.readouterr().out
    assert "ERROR" in out and "stopping quota-notification-poll failed" in out
    assert app.state.upstream_http.is_closed
    assert app.state.control_http.is_closed
    assert disposed == [True]
