from types import SimpleNamespace

import pytest
from test_engine import candidate
from test_web import client as client  # noqa: PLC0414 (pytest fixture)
from test_web import post

from skelbiu_mcp.client import NotFoundError


@pytest.mark.parametrize("error", [None, NotFoundError("gone"), RuntimeError("fetch failed"), ValueError("parse failed")])
def test_profile_client_closed_on_success_or_failure(client, monkeypatch, error):
    c, board = client
    card_id = candidate(board)
    instances = []

    class FakeClient:
        def __init__(self):
            self.closed = False
            instances.append(self)

        async def get(self, url):
            if error and not isinstance(error, ValueError):
                raise error
            return SimpleNamespace(html="test")

        async def close(self):
            self.closed = True

    def parse(*args):
        if isinstance(error, ValueError):
            raise error
        return {"seller": {"name": "Seller"}, "location": "Vilnius"}

    monkeypatch.setattr("skelbiu_mcp.client.SkelbiuClient", FakeClient)
    monkeypatch.setattr("skelbiu_mcp.parser.parse_detail", parse)
    r = post(c, f"/card/{card_id}/profile")
    assert r.status_code == (404 if isinstance(error, NotFoundError) else 502 if error else 200)
    assert len(instances) == 1 and instances[0].closed
