"""User profiles are fetched only on demand via get_user_profile, with no background
scraper or profiles table. Fake Discord only."""
from __future__ import annotations

import sqlite3

import httpx
import pytest

from conftest import T0, msg, sid, tick_dms
from discord_link import records, sync, tools
from discord_link.errors import NO_CTX
from discord_link.rest import Rest
from discord_link.state import State


def people(state: State) -> list[dict]:
    return [r["person"] for r in state.after(0, 10000) if r["kind"] == "person"]


def test_state_drops_legacy_profiles_table_and_never_creates_one(tmp_path):
    root = tmp_path / "legacy"
    root.mkdir()
    with sqlite3.connect(root / "state.db") as c:
        c.execute("CREATE TABLE profiles (user_id TEXT PRIMARY KEY, fetched_at INTEGER)")
        c.execute("INSERT INTO profiles (user_id, fetched_at) VALUES ('U2', 123)")
        c.execute("CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT)")
        c.execute("INSERT INTO kv (key, value) VALUES ('profile_read_at', '456'), ('keep', '1')")
    st = State(root)
    try:
        assert st.one("SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'profiles'") is None
        assert st.get("profile_read_at") is None
        assert st.get("keep") == 1
        st.journal([{"kind": "person", "person": {"key": "U2", "username": "u2"}}])
        assert st.one("SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'profiles'") is None
    finally:
        st.close()


@pytest.mark.anyio
async def test_tick_and_sync_never_request_profiles_in_the_background(link, discord, state):
    discord.add_channel(
        {"id": "D1", "type": 1, "recipients": [{"id": "U2", "username": "u2", "global_name": "U2"}]},
        [msg(sid(T0), "D1", "U2", "hello")],
    )
    tick_dms(link.rest, state)
    sync.sync(link.rest, NO_CTX)
    await link._tick()
    assert not any(p.endswith("/profile") for _, p, _ in discord.requests)
    assert "profile" not in link.jobs.all


@pytest.mark.anyio
async def test_get_user_profile_journals_on_demand_for_200_403_and_404(link, state):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v10")
        if path == "/users/200/profile":
            return httpx.Response(200, json={
                "user": {"id": "200", "username": "shiniloli", "global_name": "Moon"},
                "user_profile": {"bio": "sleepy", "pronouns": "she/her"},
                "mutual_guilds": [],
                "mutual_friends_count": 2,
                "connected_accounts": [],
            })
        if path == "/users/403/profile":
            return httpx.Response(403, json={})
        if path == "/users/403":
            return httpx.Response(200, json={
                "id": "403", "username": "private_u", "global_name": "Private",
            })
        return httpx.Response(404, json={})

    link.rest.close()
    link.rest = Rest(state, interval=0, transport=httpx.MockTransport(handler), sleep=lambda _: None)
    mcp = tools.build(link)

    r200 = await mcp.call_tool("get_user_profile", {"user_id": "200"})
    assert not r200.is_error
    assert people(state)[-1] == {
        "key": "200", "username": "shiniloli", "display_name": "Moon",
        "bio": "sleepy", "pronouns": "she/her", "deleted": False, "profile": True,
    }

    r403 = await mcp.call_tool("get_user_profile", {"user_id": "403"})
    assert not r403.is_error
    assert people(state)[-1] == {
        "key": "403", "username": "private_u", "display_name": "Private",
    }

    r404 = await mcp.call_tool("get_user_profile", {"user_id": "404"})
    assert r404.is_error
    assert people(state)[-1] == {"key": "404", "deleted": True, "profile": True}


def test_a_deleted_account_and_a_server_nickname_in_a_record():
    assert records.person({"id": "9", "username": "deleted_user_ab12", "global_name": None}
                          ) == {"key": "9", "deleted": True}
    assert records.profile_person("9", None) == {"key": "9", "deleted": True, "profile": True}
    assert records.person({"id": "9", "username": "moon"}, nick="Moony",
                          nick_scope="Chess") == {"key": "9", "username": "moon",
                                                  "nick": "Moony", "nick_scope": "Chess"}
    assert "nick_scope" not in records.person({"id": "9", "username": "moon"},
                                              nick_scope="Chess")
