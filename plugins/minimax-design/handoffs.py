"""Read local Colab job handoffs from the shared local state directory."""

import heapq
import os
from pathlib import Path

import controller
from controller import read_json


def list_handoffs(limit=20):
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Limit must be an integer from 1 to 100")

    def candidates():
        for provider, folder_name in (("colab", "jobs"),):
            try:
                entries = os.scandir(controller.ROOT / folder_name)
            except FileNotFoundError:
                continue
            with entries:
                for entry in entries:
                    if not entry.name.startswith("h3-"):
                        continue
                    path = os.path.join(entry.path, "status.json")
                    try:
                        stamp = os.stat(path).st_mtime_ns
                    except (FileNotFoundError, NotADirectoryError):
                        continue
                    yield stamp, path, provider

    recent = heapq.nlargest(limit, candidates())
    items = []
    for _, filename, provider in recent:
        path = Path(filename)
        try:
            record = read_json(path)
            if not isinstance(record, dict):
                raise ValueError("Expected a JSON object")
            record = {
                "provider": provider,
                "task_id": path.parent.name,
                "status": record["phase"],
                "runtime_released": record.get("runtime_released"),
            }
        except (OSError, ValueError, KeyError) as error:
            record = {"provider": provider, "task_id": path.parent.name, "path": str(path), "error": str(error)}
        items.append(record)
    return {"items": items}
