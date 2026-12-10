"""Failure/recovery contract: immutable targets, live output and no launch replay."""

import asyncio
import json
from unittest.mock import Mock
from uuid import UUID, uuid4

import httpx
from fastapi.testclient import TestClient

from pathlib import Path
from tempfile import gettempdir
import os
from portal.mcp import guest
from portal.storage import MCPConfiguration
from test_mcp import access, call_client, fixture_app
from test_portal import OTHER, OWNER, SETTINGS


def test_every_targeted_result_and_error_retains_both_ids():
    async def scenario():
        app, _, _, identity, _ = fixture_app()
        async with app.router.lifespan_context(app):

            async def workflow(client):
                await client.initialize()
                for name, args in [
                    ("get_sandbox", {}),
                    ("run_command", {"command": ""}),
                    (
                        "run_command",
                        {"command": "echo wrong", "timeout_seconds": 100000},
                    ),
                    ("read_execution", {"session_id": "missing"}),
                    ("read_execution", {"session_id": "missing", "cursor": -1}),
                    ("cancel_execution", {"session_id": "missing"}),
                ]:
                    response = await client.call_tool(
                        name, {"sandbox_id": identity, **args}
                    )
                    assert response.structured_content is not None, (
                        name,
                        response.content,
                    )
                    assert response.structured_content["sandbox_id"] == identity
                    assert (
                        json.loads(response.content[0].text)
                        == response.structured_content
                    )
                    if "session_id" in args:
                        assert (
                            response.structured_content["session_id"]
                            == args["session_id"]
                        )
                    if name != "get_sandbox":
                        assert (
                            response.is_error
                            and response.structured_content["next_action"]
                        )
                for target in (str(uuid4()), "not-an-id"):
                    response = await client.call_tool(
                        "get_sandbox", {"sandbox_id": target}
                    )
                    assert (
                        response.is_error
                        and response.structured_content["sandbox_id"] == target
                    )

            await call_client(app, access(), workflow)

    asyncio.run(scenario())


def test_guest_preserves_fractional_deadline_at_dispatch(tmp_path, monkeypatch):
    monkeypatch.setattr(guest.time, "time", lambda: 100.25)
    supervisor = Mock()
    monkeypatch.setattr(guest.subprocess, "Popen", supervisor)
    body = {"deadline": 101, "command": {"timeout_seconds": 1}, "retention": 60, "source": ""}
    assert guest.operate("start", tmp_path / str(uuid4()), body) == {"state": "running"}
    dispatched = json.loads(supervisor.return_value.stdin.write.call_args.args[0])
    assert dispatched["command"]["timeout_seconds"] == 0.75
    supervisor.reset_mock()
    assert guest.operate("start", tmp_path / str(uuid4()), {"deadline": 100})["state"] == "unknown"
    supervisor.assert_not_called()


def test_foreground_handoff_stdin_cwd_deadline_and_bounded_output(tmp_path):
    async def scenario():
        app, _, _, identity, created = fixture_app(output_bytes=4096)
        async with app.router.lifespan_context(app):

            async def workflow(client):
                await client.initialize()
                response = await client.call_tool(
                    "run_command",
                    {
                        "sandbox_id": identity,
                        "command": "pwd; cat; sleep 2; printf done",
                        "cwd": str(tmp_path),
                        "stdin": "héllo\n",
                    },
                )
                data = response.structured_content
                assert data["state"] in {"starting", "running"}
                output = data["stdout"]
                while data["state"] in {"starting", "running"}:
                    response = await client.call_tool(
                        "read_execution",
                        {
                            "sandbox_id": identity,
                            "session_id": data["session_id"],
                            "cursor": data["next_cursor"],
                        },
                    )
                    data = response.structured_content
                    output += data["stdout"]
                assert str(tmp_path) in output
                assert (
                    "héllo" in output and output.endswith("done") and len(created) == 1
                )
                for _ in range(2):
                    reread = await client.call_tool(
                        "read_execution",
                        {
                            "sandbox_id": identity,
                            "session_id": data["session_id"],
                            "cursor": 0,
                        },
                    )
                    assert reread.structured_content["stdout"] == output
                large = await client.call_tool(
                    "run_command",
                    {
                        "sandbox_id": identity,
                        "command": "python3 -c 'print(\"x\"*15000)'",
                    },
                )
                assert large.structured_content["truncated"]
                assert len(large.structured_content["stdout"].encode()) <= 4096
                timeout = await client.call_tool(
                    "run_command",
                    {
                        "sandbox_id": identity,
                        "command": "sleep 10",
                        "timeout_seconds": 1,
                    },
                )
                data = timeout.structured_content
                while data["state"] in {"starting", "running"}:
                    timeout = await client.call_tool(
                        "read_execution",
                        {
                            "sandbox_id": identity,
                            "session_id": data["session_id"],
                            "cursor": data["next_cursor"],
                        },
                    )
                    data = timeout.structured_content
                assert data["exit_code"] == 124

            await call_client(app, access(), workflow)

    asyncio.run(scenario())


def test_capacity_rejection_no_replay_and_opt_out_ends_active_attachment():
    async def scenario():
        app, store, _, identity, created = fixture_app(max_sessions=1)
        async with app.router.lifespan_context(app):

            async def workflow(client):
                await client.initialize()
                first = await client.call_tool(
                    "run_command",
                    {
                        "sandbox_id": identity,
                        "command": "sleep 30",
                        "run_in_background": True,
                    },
                )
                second = await client.call_tool(
                    "run_command",
                    {"sandbox_id": identity, "command": "echo must-not-run"},
                )
                assert (
                    second.is_error
                    and second.structured_content["code"] == "CAPACITY_EXCEEDED"
                )
                assert (
                    second.structured_content["sandbox_id"] == identity
                    and len(created) <= 1
                )
                record = store.metadata.get_sandbox(UUID(identity))
                store.configure_mcp(
                    identity, OWNER, MCPConfiguration(enabled=False), record.revision
                )
                sessions = app.state.mcp.sessions
                key = sessions.decode(first.structured_content["session_id"])[
                    "execution"
                ]
                for _ in range(150):
                    record = sessions.records.get(key)
                    if record["state"] == "completed":
                        break
                    await asyncio.sleep(0.05)
                assert (
                    len(created) == 1
                    and record["exit_code"] == 143
                    and record["cancel_requested"]
                )
                response = await client.call_tool(
                    "read_execution",
                    {
                        "sandbox_id": identity,
                        "session_id": first.structured_content["session_id"],
                    },
                )
                assert (
                    response.is_error
                    and response.structured_content["sandbox_id"] == identity
                )

            await call_client(app, access(), workflow)

    asyncio.run(scenario())


def test_peer_authentication_wrong_caller_and_restart_never_replay():
    app, store, _, identity, _ = fixture_app()
    with TestClient(app) as browser:
        sessions = app.state.mcp.sessions
        row = browser.portal.call(
            sessions.start, OWNER, OWNER, identity, "printf retained", None, None, 5
        )
        handle = sessions.handle(row)
        url = SETTINGS.base_path + "/api/mcp-session/read"
        body = {"sandbox_id": identity, "session_id": handle}
        assert browser.post(url, json=body).status_code == 401
        response = browser.post(
            url, json=body, headers={"Authorization": "Bearer " + access()}
        )
        assert (
            response.json()["stdout"] == "retained"
            and response.json()["sandbox_id"] == identity
        )
        record = store.metadata.get_sandbox(UUID(identity))
        store.metadata.set_scope_grants(
            record.id, {OTHER: "shell"}, expected_revision=record.revision
        )
        forbidden = browser.post(
            url, json=body, headers={"Authorization": "Bearer " + access(OTHER)}
        )
        assert forbidden.json()["code"] == "SESSION_UNAVAILABLE"
        legacy_handle = sessions.signer.dumps(
            {"instance": sessions.instance, "address": "", "key": str(uuid4())}
        )
        lost = browser.post(
            url,
            json={**body, "session_id": legacy_handle},
            headers={"Authorization": "Bearer " + access()},
        )
        assert lost.json()["code"] == "SESSION_LOST"


def test_output_loss_and_state_loss(tmp_path):
    async def scenario():
        app, store, _, identity, _ = fixture_app(output_bytes=4096)
        async with app.router.lifespan_context(app):
            sessions = app.state.mcp.sessions
            row = await sessions.start(
                OWNER,
                OWNER,
                identity,
                "python3 -c 'print(chr(128578)*15000)'; exit 23",
                None,
                None,
                10,
            )
            handle = sessions.handle(row)
            result = await sessions.follow(row, handle, "read", wait=3, foreground=True)
            assert (
                result["truncated"]
                and len(result["stdout"].encode()) <= 4096
                and result["exit_code"] == 23
            )
            root = Path(gettempdir()) / f"caipe-mcp-{os.getuid()}" / row["id"]
            (root / "output").unlink()
            lost = await sessions.follow(row, handle, "read")
            assert not lost["output_available"] and lost["exit_code"] == 23
            (root / "identity").unlink()
            assert (await sessions.follow(row, handle, "read"))["exit_code"] == 23
            running = await sessions.start(
                OWNER, OWNER, identity, "sleep 1", None, None, 5
            )
            root = root.parent / running["id"]
            (root / "identity").unlink()
            unknown = await sessions.follow(running, sessions.handle(running), "cancel")
            assert (
                unknown["state"] == "unknown"
                and unknown["exit_code"] is None
                and not (root / "cancel").exists()
            )

    asyncio.run(scenario())


def test_replica_forwarding_only_uses_signed_peer_and_never_replays_launch(monkeypatch):
    async def scenario():
        app, _, _, identity, created = fixture_app()
        async with app.router.lifespan_context(app):
            sessions = app.state.mcp.sessions
            handle = sessions.signer.dumps(
                {
                    "instance": "other-replica",
                    "address": "127.0.0.2",
                    "key": str(uuid4()),
                }
            )
            captured = []

            async def peer(request):
                captured.append(request)
                return httpx.Response(
                    200,
                    json={
                        "sandbox_id": identity,
                        "session_id": handle,
                        "state": "completed",
                        "stdout": "from-owning-replica",
                        "stderr": "",
                        "exit_code": 0,
                    },
                )

            real_client = httpx.AsyncClient
            monkeypatch.setattr(
                "portal.mcp.sessions.httpx.AsyncClient",
                lambda **kwargs: real_client(
                    transport=httpx.MockTransport(peer), **kwargs
                ),
            )

            async def workflow(client):
                await client.initialize()
                result = await client.call_tool(
                    "read_execution", {"sandbox_id": identity, "session_id": handle}
                )
                assert result.structured_content["stdout"] == "from-owning-replica"
                assert (
                    str(captured[0].url)
                    == "http://127.0.0.2:8000/agent-sandbox-portal/api/mcp-session/read"
                )
                assert captured[0].headers["authorization"].startswith("Bearer ")
                assert not created
                tampered = await client.call_tool(
                    "cancel_execution",
                    {"sandbox_id": identity, "session_id": handle + "tampered"},
                )
                assert (
                    tampered.is_error
                    and tampered.structured_content["sandbox_id"] == identity
                )
                assert len(captured) == 1

            await call_client(app, access(), workflow)

    asyncio.run(scenario())


def test_replacement_worker_discovers_revoked_execution_without_client_reads(tmp_path):
    from portal.mcp.sessions import Sessions

    async def scenario():
        app, store, _, identity, launches = fixture_app()

        def role(value):
            record = store.metadata.get_sandbox(UUID(identity))
            store.metadata.set_scope_grants(
                record.id, {OTHER: value}, expected_revision=record.revision
            )

        async with app.router.lifespan_context(app):
            original = app.state.mcp.sessions
            role("shell")
            row = await original.start(OTHER, OTHER, identity, "sleep 40", None, "", 45)
            await original.close()
            role("view")
            # A brief re-grant cannot undo a revocation already committed to metadata.
            assert store.metadata.executions.get(row["id"])["cancel_requested"]
            role("shell")
            replacement = Sessions(
                app.state.mcp.settings, original.policy, store, original.drain
            )
            try:
                for _ in range(150):
                    record = store.metadata.executions.get(row["id"])
                    if record["state"] == "completed":
                        break
                    await asyncio.sleep(0.1)
                assert record["exit_code"] == 143 and len(launches) == 1
            finally:
                await replacement.close()

    asyncio.run(scenario())


def test_unlinked_output_during_execution_preserves_exit(tmp_path):
    async def scenario():
        app, _, _, identity, _ = fixture_app()
        async with app.router.lifespan_context(app):
            sessions = app.state.mcp.sessions
            cmd = (
                "while [ ! -e finish ]; do sleep 0.1; done; printf late-output; exit 23"
            )
            row = await sessions.start(
                OWNER, OWNER, identity, cmd, str(tmp_path), "", 10
            )
            handle = sessions.handle(row)
            spool = Path(gettempdir()) / f"caipe-mcp-{os.getuid()}" / row["id"]
            (spool / "output").unlink()
            (tmp_path / "finish").touch()
            result = await sessions.follow(row, handle, "read", wait=4, foreground=True)
            assert result["exit_code"] == 23 and not result["output_available"]

    asyncio.run(scenario())
