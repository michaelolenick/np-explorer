"""Cached MCP results: the second ask doesn't run the tool, figures expire with the gate's window."""
import time

from app import insights, mcp, mcp_cache, mcp_store


def test_second_call_is_served_from_the_bucket(monkeypatch, tmp_path):
    monkeypatch.setenv("SPACE_BLOB_DIR", str(tmp_path))
    monkeypatch.setattr(mcp_cache, "_removal_version", lambda: "t")
    monkeypatch.setattr(mcp_cache, "_store", lambda k, tool, args, body: mcp_cache.blobfiles.put(
        mcp_cache._path(k), __import__("io").BytesIO(body), "application/json", len(body)))
    ran = []
    monkeypatch.setitem(mcp._RUN, "list_datasets", lambda a, u: ran.append(1) or {"datasets": []})
    monkeypatch.setattr(mcp_store, "check_call", lambda u: None)
    monkeypatch.setattr(mcp_store, "record", lambda *a: None)
    monkeypatch.setattr(mcp_store, "overloaded", lambda: False)
    mcp_cache.clear_memory()
    user = {"id": 0}
    first = mcp._call("list_datasets", {}, user, "t")
    mcp_cache._writer.submit(lambda: None).result()
    mcp_cache.clear_memory()                                    # another process: only the bucket has it
    assert mcp._call("list_datasets", {}, user, "t") == first and ran == [1]


def test_figures_never_outlive_the_publishing_window():
    for tool in ("get_person", "get_organization", "get_entity", "follow_the_money", "get_leaderboard", "get_area"):
        assert mcp_cache.TTL[tool] <= insights.CLEAR_HOURS * 3600
    assert not {"ask", "deep_query_result", "deep_query_run"} & set(mcp_cache.TTL)
