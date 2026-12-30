"""Advance a series editing cursor and apply previously approved intermediate cleanup."""

import re

from cleanup_tools import episode_cleanup
from controller import save
from episode_index import read_series, resolve_episode, series_entries, series_lock, timeline_entries
from model_cards import read_json


QUEUE_NAME = ".series-cleanup-queue.json"
PREVIEW_ID = re.compile(r"[0-9a-f]{64}")


def _queue(path):
    if path.is_symlink():
        raise ValueError("The series cleanup queue must be a local file")
    if not path.exists():
        return {"furthest_episode": None, "scheduled": {}}
    value = read_json(path)
    if (not isinstance(value, dict) or not isinstance(value.get("scheduled"), dict)
            or (value.get("furthest_episode") is not None and not isinstance(value["furthest_episode"], str))):
        raise ValueError("Invalid series cleanup queue")
    for record in value["scheduled"].values():
        if (not isinstance(record, dict) or record.get("state") not in {"scheduled", "completed", "needs_review", "cancelled"}
                or type(record.get("after_episodes")) is not int or record["after_episodes"] < 1
                or not all(isinstance(record.get(key), str) and record[key].strip()
                           for key in ("project", "final", "user_request", "preview_id"))
                or not PREVIEW_ID.fullmatch(record["preview_id"])):
            raise ValueError("A scheduled episode has an invalid approval record")
    return value


def _delay(document):
    value = document.get("cleanup_after_episodes", 3)
    if type(value) is not int or value < 1:
        raise ValueError("cleanup_after_episodes must be a positive number of later regular episodes")
    return value


def _select(index, entries, selector):
    if not isinstance(selector, str) or not selector.strip():
        raise ValueError("Supply the exact episode ID, title or registered path")
    found = resolve_episode(index, entries, selector)
    if len(found) != 1:
        raise ValueError("Choose one exact episode from the series index")
    return found[0]


def _cleanup(index, project, action, *, final, preview_id=None):
    return episode_cleanup(project, action=action, final=final, preview_id=preview_id,
                           confirm=action == "apply", intermediates_only=True, series_index=index)


def _age(positions, current, episode_id):
    return positions[current] - positions[episode_id] if current in positions and episode_id in positions else None


def _summary(index, timeline, state, delay, at=None):
    current = state.get("furthest_episode") if at is None else at
    positions = {item["id"]: offset for offset, item in enumerate(timeline)}
    queue = state["scheduled"]
    entries = []
    for item in timeline:
        identity = item["id"]
        record = queue.get(identity, {})
        after = record.get("after_episodes", delay)
        distance = _age(positions, current, identity)
        due = distance is not None and distance >= after
        entries.append({"episode": identity, "title": item["title"], "later_regular_episodes": distance,
                        "cleanup_after_episodes": after, "due": due,
                        "state": record.get("state", "not_scheduled" if item.get("project") else "no_edit_project"),
                        **{key: record[key] for key in ("final", "preview_id", "removed_bytes", "error") if key in record}})
    return {"index": str(index), "furthest_episode": state.get("furthest_episode"), "as_of_episode": current,
            "cleanup_after_episodes": delay, "episodes": entries}


def series_cleanup(index, action="status", episode=None, final=None, preview_id=None, user_request=None, confirm=False):
    """A schedule requires precise approval. Advancing never picks or changes a final."""
    if action not in {"status", "preview", "schedule", "advance", "cancel"}:
        raise ValueError("Choose status, preview, schedule, advance or cancel")
    if action != "schedule" and (preview_id is not None or user_request is not None or confirm is not False):
        raise ValueError("Confirmation and preview ID are used only when scheduling")
    if action not in {"preview", "schedule"} and final is not None:
        raise ValueError("Select a final when previewing or scheduling cleanup")
    path, doc = read_series(index)
    queue_path = path.with_name(QUEUE_NAME)
    if action in {"status", "preview"}:
        entries = series_entries(path, doc)
        timeline = timeline_entries(entries)
        selected = _select(path, entries, episode) if episode is not None or action == "preview" else None
        if action == "status":
            return _summary(path, timeline, _queue(queue_path), _delay(doc), selected["id"] if selected else None)
        if not selected.get("project"):
            raise ValueError("Register this episode's edit-project.json before previewing cleanup")
        return {**_cleanup(path, selected["project"], "preview", final=final), "episode": selected["id"],
                "cleanup_after_episodes": _delay(doc)}

    with series_lock(path):
        path, doc = read_series(path)
        entries = series_entries(path, doc)
        timeline = timeline_entries(entries)
        selected = _select(path, entries, episode)
        identity = selected["id"]
        positions = {item["id"]: offset for offset, item in enumerate(timeline)}
        state = _queue(queue_path)
        queue = state["scheduled"]
        delay = _delay(doc)
        if action == "cancel":
            record = queue.get(identity)
            if record and record["state"] != "completed":
                record["state"] = "cancelled"
                save(queue_path, state)
            return {"episode": identity, "state": record["state"] if record else "not_scheduled"}
        if identity not in positions:
            if action == "advance":
                return {**_summary(path, timeline, state, delay), "state": "not_in_regular_timeline", "applied": []}
            raise ValueError("Only a regular episode with confirmed series order can be scheduled")
        if action == "schedule":
            if (confirm is not True or not isinstance(preview_id, str) or not PREVIEW_ID.fullmatch(preview_id)
                    or not isinstance(user_request, str) or not user_request.strip()):
                raise ValueError("Scheduling requires the user's exact approval and the reviewed preview ID")
            if not selected.get("project"):
                raise ValueError("Register the edit project before scheduling cleanup")
            plan = _cleanup(path, selected["project"], "preview", final=final)
            if plan.get("preview_id") != preview_id:
                raise ValueError("The cleanup preview changed; show the current files before scheduling")
            if not plan.get("files"):
                return {"episode": identity, "state": "nothing_to_schedule"}
            queue[identity] = {"state": "scheduled", "project": selected["project"], "final": plan["final"],
                               "preview_id": preview_id, "after_episodes": delay, "user_request": user_request}
            save(queue_path, state)
            return {"episode": identity, "state": "scheduled", "cleanup_after_episodes": delay,
                    "final": plan["final"], "preview_id": preview_id, "bytes": plan["bytes"]}

        previous = state.get("furthest_episode")
        if previous is not None and previous not in positions:
            raise ValueError("The recorded editing cursor is missing from the confirmed series order")
        if previous is not None and positions[identity] < positions[previous]:
            return {**_summary(path, timeline, state, delay), "state": "earlier_episode", "applied": []}
        state["furthest_episode"] = identity
        save(queue_path, state)
        results = []
        for item in timeline:
            record = queue.get(item["id"])
            if not record or record.get("state") != "scheduled" or (
                    positions[identity] - positions[item["id"]] < record["after_episodes"]):
                continue
            try:
                if item.get("project") != record["project"]:
                    raise ValueError("Registered edit project changed after the user approved cleanup")
                report = _cleanup(path, record["project"], "apply", final=record["final"], preview_id=record["preview_id"])
                if report.get("status") != "completed":
                    raise ValueError("Cleanup did not confirm completion")
                record.update(state="completed", removed_bytes=report.get("removed_bytes", 0))
                results.append({"episode": item["id"], "state": "completed", "removed": report.get("removed", [])})
            except (OSError, ValueError, RuntimeError) as error:
                record.update(state="needs_review", error=str(error))
                results.append({"episode": item["id"], "state": "needs_review", "error": str(error)})
            save(queue_path, state)
        return {**_summary(path, timeline, state, delay), "state": "advanced", "applied": results}
