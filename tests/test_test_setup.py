"""What ``conftest.py`` promises every test."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest


class TestTheDownstreamMock:
    @pytest.mark.parametrize("turn", ["first", "second"])
    def test_it_is_new_for_every_test(self, client, turn):
        """The second turn finds nothing of what the first did to it. One mock
        for the whole run carried a replaced method into the next file's tests,
        which then passed or failed by the order they ran in."""
        mock = client.__httpx_mock__
        assert isinstance(mock.send, AsyncMock) and mock.send.side_effect is None
        assert isinstance(mock.post, AsyncMock) and not mock.post.called

        async def replaced(*args, **kwargs):
            raise AssertionError("a downstream of another test")

        mock.post = replaced
        mock.send.side_effect = replaced


class TestTheRequestTimer:
    @pytest.mark.parametrize("turn", ["first", "second"])
    def test_no_test_starts_inside_another_ones_request(self, turn):
        """The second turn is not in the request the first began. The marker used
        to stay for the rest of the run, so a test two minutes later saw its own
        fast request logged as a slow one."""
        from app.services import observability

        assert observability.request_latency_ms() is None
        observability.set_request_meta(user_agent="another test's client")
        assert observability.request_latency_ms() is not None
