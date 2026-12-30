"""Exercise the audio library through the production MCP dispatch."""

import hashlib
import json
import os
import wave

import pytest

from media_tools import python_for
from server import dispatch


@pytest.fixture(autouse=True)
def require_media_probe():
    try:
        python_for("fast_media.py")
    except ValueError as error:
        pytest.skip(str(error))


def _wav(path, sample):
    with wave.open(str(path), "wb") as stream:
        stream.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        stream.writeframes(sample * 2000)
    return path


def _tool(name, **args):
    response = dispatch(
        {"method": "tools/call", "params": {"name": name, "arguments": args}}
    )
    assert not response.get("isError"), response
    return response["structuredContent"]


def test_register_search_and_verify_local_audio(tmp_path):
    music = _wav(tmp_path / "原曲.wav", b"\x00\x00")
    effect = _wav(tmp_path / "开门.wav", b"\x01\x00")
    index = str(tmp_path / "edit-audio-library.json")
    assert _tool("find_audio_assets", index=index)["assets"] == []
    assert not os.path.exists(index)
    origin = "本地已取得的原曲"
    result = _tool(
        "upsert_audio_assets",
        index=index,
        assets=[
            {
                "path": str(music),
                "kind": "bgm",
                "title": "BACK ON TOP",
                "artist": "HONNE / Griff",
                "tags": ["片尾", "WARM", "warm"],
                "origin": origin,
            },
            {"path": str(effect), "kind": "sfx", "tags": ["开门"]},
        ],
    )
    bgm = result["assets"][0]
    query = _tool(
        "find_audio_assets",
        index=index,
        kind="bgm",
        query="back griff",
        tags=["ｗａｒｍ", "片尾"],
    )
    assert query["total"] == 1 and query["assets"][0]["id"] == bgm["id"]
    assert bgm["tags"] == ["片尾", "WARM"]
    assert bgm["origin"] == origin and bgm["duration"] == pytest.approx(0.25)
    effects = _tool("find_audio_assets", index=index, kind="sfx", query="开门")
    assert effects["total"] == 1 and effects["assets"][0]["stream"] == 0
    assert _tool("find_audio_assets", index=index, limit=1)["next_offset"] == 1
    assert (
        json.loads((tmp_path / "edit-audio-library.json").read_bytes())["assets"][0][
            "path"
        ]
        == music.name
    )
    resolved = _tool("find_audio_assets", index=index, asset_id=bgm["id"])["assets"][0]
    assert resolved["verified"]
    assert resolved["project_source"] == {
        "path": str(music),
        "sha256": hashlib.sha256(music.read_bytes()).hexdigest(),
    }

    stamp = music.stat()
    _wav(music, b"\x02\x00")
    os.utime(music, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    changed = _tool("find_audio_assets", index=index, asset_id=bgm["id"])["assets"][0]
    assert changed["status"] == "changed" and changed["project_source"] is None


def test_register_batch_is_atomic_and_relocation_preserves_metadata(tmp_path):
    music = _wav(tmp_path / "one.wav", b"\x00\x00")
    index = tmp_path / "edit-audio-library.json"
    item = {
        "path": str(music),
        "kind": "bgm",
        "title": "Theme",
        "origin": "project recording",
    }
    bgm = _tool("upsert_audio_assets", index=str(tmp_path), assets=[item])["assets"][0]
    before = index.read_bytes()
    renamed = music.rename(tmp_path / "renamed.wav")
    broken = tmp_path / "broken.wav"
    broken.write_text("not an audio file", encoding="utf-8")
    update = {"path": str(renamed), "kind": "bgm"}
    assert (
        _tool("find_audio_assets", index=str(index))["assets"][0]["status"] == "missing"
    )
    result = dispatch(
        {
            "method": "tools/call",
            "params": {
                "name": "upsert_audio_assets",
                "arguments": {
                    "index": str(index),
                    "assets": [update, {"path": str(broken), "kind": "sfx"}],
                },
            },
        }
    )
    assert result.get("isError") and index.read_bytes() == before
    registered = _tool("upsert_audio_assets", index=str(index), assets=[update])[
        "assets"
    ][0]
    assert (
        registered["id"],
        registered["path"],
        registered["title"],
        registered["origin"],
    ) == (bgm["id"], str(renamed), "Theme", "project recording")
    assert _tool("find_audio_assets", index=str(index))["total"] == 1
