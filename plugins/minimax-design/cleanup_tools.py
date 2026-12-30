"""Expose the edit project's existing cleanup planner under an explicit consent gate."""

from pathlib import Path
import re

from media_tools import run_media_tool


def episode_cleanup(project, action="list", final=None, preview_id=None, confirm=False,
                    *, intermediates_only=False, series_index=None):
    if action not in {"list", "preview", "apply"}:
        raise ValueError("Choose list, preview, or apply")
    if not isinstance(project, str) or not Path(project).is_absolute():
        raise ValueError("Provide the absolute episode directory or edit-project.json")
    if action != "list" and (not isinstance(final, str) or not final.strip()):
        raise ValueError("Select an existing final export first")
    if action != "apply" and (preview_id is not None or confirm is not False):
        raise ValueError("Use preview_id and confirm only to apply a reviewed cleanup")
    if action == "list" and final is not None:
        raise ValueError("Use preview to inspect a selected final")

    args = [project]
    if intermediates_only:
        args += ["--intermediates-only"]
    if series_index is not None:
        args += ["--series-index", str(series_index)]
    if final is not None:
        args += ["--final", final]
    if action == "apply":
        if confirm is not True or not isinstance(preview_id, str) or not re.fullmatch(r"[0-9a-f]{64}", preview_id):
            raise ValueError("Apply requires user approval and the reviewed preview_id")
        args += ["--apply", "--expect-preview", preview_id]
    return run_media_tool("episode_cleanup.py", args)
