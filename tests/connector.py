"""Call the MCP connector from a test as a signed-in account (it requires one since 2026-12-23)."""
import pytest

from app import mcp, mcp_oauth, mcp_store

USER = {"id": 0, "email": "pytest@example.org", "status": "active"}


def post(client, **kw):
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(mcp_oauth, "bearer_user", lambda request: (USER, "pytest"))
        mp.setattr(mcp_store, "check_call", lambda uid: None)
        mp.setattr(mcp_store, "record", lambda *a: None)
        mp.setattr(mcp_store, "over", lambda *a: False)
        mp.setattr(mcp_store, "overloaded", lambda: False)
        mp.setattr(mcp.mcp_cache, "get", lambda *a: None)
        mp.setattr(mcp.mcp_cache, "put", lambda *a: None)
        kw["headers"] = {**kw.get("headers", {}), "host": "mcp.furp.org"}
        return client.post("/mcp", **kw)
