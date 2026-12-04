"""Recovery and batch reads through a scoped Design MCP session."""

from contextlib import contextmanager

import pytest

import controller
import design_bridge


@pytest.fixture
def scoped_design(monkeypatch, tmp_path):
    def configure(fn):
        requests = []

        @contextmanager
        def connect(**_options):
            def invoke(name, **arguments):
                requests.append((name, arguments))
                if name in {"list_projects", "open_project"}:
                    return {}
                return fn(name, **arguments)
            yield invoke

        monkeypatch.setattr(controller, "ROOT", tmp_path)
        monkeypatch.setattr(design_bridge, "connect", connect)
        monkeypatch.setattr(design_bridge, "READS", design_bridge.ReadSession())
        return requests

    yield configure
    design_bridge.READS.close()


def test_recovers_only_a_unique_exact_provenance_match_and_records_the_native_task(tmp_path, scoped_design):
    def reply(name, **query):
        assert name == "task_query"
        if query["mode"] == "list":
            assert query["query"] == {
                "sessionId": "session-id", "toolUseId": "call-id", "userMessageId": "msg-id", "limit": 2,
            }
            return {"items": [{"id": "task-id"}], "nextCursor": None}
        assert query == {"mode": "get", "taskId": "task-id"}
        return {"task": {"id": "task-id", "status": "running", "revision": 4}}

    requests = scoped_design(reply)
    result = design_bridge.recover_design_task(
        "project-id", session_id="session-id", tool_use_id="call-id", user_message_id="msg-id",
    )
    assert result["task"]["id"] == "task-id"
    [binding] = (tmp_path / "design-task-handoffs").glob("*.json")
    assert controller.read_json(binding) == {
        "provider": "design", "project_id": "project-id", "task_id": "task-id", "status": "running", "revision": 4,
    }
    assert requests[0:2] == [("list_projects", {}), ("open_project", {"projectId": "project-id"})]


@pytest.mark.parametrize(("items", "cursor", "status"), [
    ([], None, "not_found"),
    ([{"id": "candidate-a"}, {"id": "candidate-b"}], None, "ambiguous"),
    ([{"id": "candidate-a"}], "another-page", "ambiguous"),
])
def test_unresolved_candidates_do_not_persist_a_handoff(tmp_path, scoped_design, items, cursor, status):
    def reply(name, **query):
        assert name == "task_query" and query["mode"] == "list"
        return {"items": items, "nextCursor": cursor}

    scoped_design(reply)
    result = design_bridge.recover_design_task("project-id", session_id="session-id", tool_use_id="call-id")
    assert result["status"] == status and result["candidates"] == items
    assert not (tmp_path / "design-task-handoffs").exists()


def test_never_records_a_mismatched_native_task(tmp_path, scoped_design):
    requests = scoped_design(lambda *_a, **_k: {"task": {"id": "other-id"}})
    with pytest.raises(ValueError, match="requested task ID"):
        design_bridge.recover_design_task("project-id", task_id="known-id")
    with pytest.raises(ValueError, match="requested task ID"):
        design_bridge.continue_task("project-id", "known-id")
    with pytest.raises(ValueError, match="tool call or user message"):
        design_bridge.recover_design_task("project-id", session_id="session-id")
    assert requests[-1] == ("task_query", {"mode": "get", "taskId": "known-id"})
    assert not (tmp_path / "design-task-handoffs").exists()


def test_interrupted_legacy_wait_keeps_the_previously_verified_task(tmp_path, scoped_design):
    def reply(name, **query):
        if name == "task_query":
            assert query == {"mode": "get", "taskId": "known-id"}
            return {"task": {"id": "known-id", "status": "running", "revision": 5}}
        assert name == "task_wait" and query == {"taskId": "known-id"}
        raise TimeoutError("design session closed during wait")

    scoped_design(reply)
    with pytest.raises(TimeoutError, match="closed during wait"):
        design_bridge.continue_task("project-id", "known-id", wait=True)
    [binding] = (tmp_path / "design-task-handoffs").glob("*.json")
    assert controller.read_json(binding) == {
        "provider": "design", "project_id": "project-id", "task_id": "known-id", "status": "running", "revision": 5,
    }


def test_member_read_batches_stably_and_recovers_a_stale_cursor(scoped_design):
    ids = [f"composition-{index}" for index in range(21)]
    omitted = ids[0]
    missing = ids[19]
    cursor_offsets = []

    def reply(name, **query):
        assert name == "composition_get"
        if "compositionIds" in query:
            results = []
            for identifier in query["compositionIds"]:
                if identifier == omitted:
                    results.append({"id": identifier, "revision": 4, "membersOmitted": True})
                elif identifier == missing:
                    results.append({"id": identifier, "error": {"code": "NOT_FOUND", "message": "Missing"}})
                else:
                    results.append({"id": identifier, "revision": 4, "members": []})
            return {"items": results}
        assert query["compositionId"] == omitted and query["limit"] == 50
        token = query.get("cursor")
        cursor_offsets.append(token)
        if token == "stale":
            raise RuntimeError("CURSOR_STALE")
        if len(cursor_offsets) == 1:
            return {"id": omitted, "revision": 4, "items": [{"id": "ignore"}], "nextCursor": "stale"}
        if token is None:
            return {"id": omitted, "revision": 5, "items": [{"id": "member-a"}], "nextCursor": "page-2"}
        return {"id": omitted, "revision": 5, "items": [{"id": "member-b"}], "nextCursor": None}

    requests = scoped_design(reply)
    items = design_bridge.design_asset_members("project-id", [*ids, omitted])["items"]
    assert [arguments["compositionIds"] for _, arguments in requests if "compositionIds" in arguments] == [ids[:20], ids[20:]]
    assert cursor_offsets == [None, "stale", None, "page-2"]
    assert [item["id"] for item in items] == [*ids, omitted]
    assert items[0] == {"id": omitted, "revision": 5, "members": [{"id": "member-a"}, {"id": "member-b"}]}
    assert items[0] == items[-1]
    assert items[19]["error"]["code"] == "NOT_FOUND"


def test_member_read_never_treats_incomplete_pagination_as_an_empty_composition(scoped_design):
    def reply(_name, **query):
        if "compositionIds" in query:
            return {"items": [{"id": "broken", "membersOmitted": True}, {"id": "empty", "members": []}]}
        return {"id": "broken", "items": [{"id": "unknown"}], "nextCursor": "loop"}

    scoped_design(reply)
    broken, empty = design_bridge.design_asset_members("project-id", ["broken", "empty"])["items"]
    assert broken["membersOmitted"] is True
    assert broken["error"]["code"] == "MEMBER_READ_FAILED" and "members" not in broken
    assert empty["members"] == []
