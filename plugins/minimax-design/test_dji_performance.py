"""Regressions for local camera metadata, rough-cut indexing, and MCP admission."""

import hashlib
import io
import json
import os
from queue import Queue
from pathlib import Path
import shutil
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

import controller
import media_tools
import server
import tool_registry


def test_probe_calls_current_interpreter_without_subprocess(tmp_path, monkeypatch):
    pytest.importorskip("av")
    source = tmp_path / "synthetic.mp4"
    source.write_bytes(b"not a camera recording")

    def forbidden(*args, **kwargs):
        pytest.fail("The native PyAV probe must not start another Python")

    monkeypatch.setattr(media_tools, "run_media_tool", forbidden)
    monkeypatch.setattr(media_tools, "python_for", forbidden)
    assert media_tools.probe_edit_color(str(source))["profile"] == "unknown"


def test_probe_keeps_unknown_when_no_media_interpreter(tmp_path, monkeypatch):
    from media_index import cached_capture

    source = tmp_path / "synthetic.mp4"
    source.touch()
    monkeypatch.setitem(sys.modules, "av", None)
    assert cached_capture(source)["evidence"]["reason"] == "pyav_unavailable"

    def unavailable(*args):
        raise ValueError("test interpreter has no PyAV")

    monkeypatch.setattr(media_tools, "python_for", unavailable)
    assert media_tools.probe_edit_color(str(source))["evidence"]["reason"] == "pyav_unavailable"


def test_media_mcp_exposes_import_progress_and_two_edit_requests(monkeypatch):
    channel = io.BytesIO()
    writes = threading.Barrier(2)

    def preview(**kwargs):
        writes.wait(timeout=3)
        return {"source": kwargs["source"]}

    def ingest(**kwargs):
        assert kwargs["allowed_paths"] == ["a.mp4"]
        kwargs["on_item"]({"path": "a.mp4", "status": "copied"}, {"copied": 1})
        return {"copied": 1}

    calls = [
        ("preview_rough_cut", {"source": f"{n}.mp4", "edit_directory": "edit", "start": 0, "end": 1})
        for n in (1, 2)
    ] + [("import_device_media", {"source": "card", "destination": "archive", "allowed_paths": ["a.mp4"]})]
    packets = [{"jsonrpc": "2.0", "id": n, "method": "tools/call", "params": {
        "name": name, "arguments": args, "_meta": {"progressToken": 133} if n == 2 else {},
    }} for n, (name, args) in enumerate(calls)]
    inbound = io.BytesIO(b"".join(json.dumps(packet).encode() + b"\n" for packet in packets))
    for name, handler in (("preview_rough_cut", preview), ("import_device_media", ingest)):
        monkeypatch.setitem(tool_registry.TOOLS, name, (handler, tool_registry.TOOLS[name][1]))
    monkeypatch.setattr(controller, "check_cli_update_on_startup", lambda: None)
    monkeypatch.setattr(server.sys, "stdin", SimpleNamespace(buffer=inbound))
    monkeypatch.setattr(server.sys, "stdout", SimpleNamespace(buffer=channel))
    server.main()
    replies = [json.loads(line) for line in channel.getvalue().splitlines()]
    assert {reply["id"] for reply in replies if "result" in reply} == {0, 1, 2}
    assert all(not reply["result"].get("isError") for reply in replies if "result" in reply)
    progress = next(reply for reply in replies if reply.get("method") == "notifications/progress")
    assert progress["params"]["progressToken"] == 133
    assert progress["params"]["progress"] == 1
    assert replies.index(progress) < next(i for i, reply in enumerate(replies) if reply.get("id") == 2)


@pytest.fixture
def hevc(tmp_path):
    pytest.importorskip("av")
    pytest.importorskip("PIL")
    from fast_media import ffmpeg

    def encode(b_frames=0, tag="hvc1"):
        path = tmp_path / f"{b_frames}-{tag}.mp4"
        proc = subprocess.run([
            ffmpeg(), "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
            "testsrc2=size=160x96:rate=25", "-t", "1", "-vf", "format=yuv420p10le",
            "-c:v", "libx265", "-x265-params", f"bframes={b_frames}:pools=1:log-level=error",
            "-tag:v", tag, str(path),
        ], capture_output=True)
        assert proc.returncode == 0, proc.stderr.decode(errors="replace")
        return path
    return encode


def test_mcp_preview_returns_while_windows_input_pipe_stays_open(hevc, tmp_path):
    if os.name != "nt":
        pytest.skip("Windows inherited-stdin regression")
    source = hevc()
    output = tmp_path / "edit"
    launch = "import controller; controller.check_cli_update_on_startup=lambda:None; import server; server.main()"
    environment = {**os.environ, "MINIMAX_MEDIA_PYTHON": sys.executable,
                   "MINIMAX_SOURCE_CACHE": str(tmp_path / "source-index")}
    with subprocess.Popen(
        [sys.executable, "-B", "-c", launch], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, cwd=Path(media_tools.__file__).parent, env=environment,
        creationflags=subprocess.CREATE_NO_WINDOW,
    ) as process:
        replies = Queue()
        worker = threading.Thread(target=lambda: replies.put(process.stdout.readline()), daemon=True)
        worker.start()
        packet = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "preview_rough_cut",
            "arguments": {"source": str(source), "edit_directory": str(output), "start": 0.2, "end": 0.7},
        }}
        try:
            process.stdin.write(json.dumps(packet, ensure_ascii=True).encode() + b"\n")
            process.stdin.flush()
            reply = json.loads(replies.get(timeout=20))
            assert not reply["result"].get("isError"), reply
            assert Path(reply["result"]["structuredContent"]["receipt"]).is_file()
        finally:
            process.stdin.close()
            if process.poll() is None:
                process.terminate()
            worker.join(timeout=5)


def test_progressive_hevc_timestamps_match_decoding_and_reordered_falls_back(hevc):
    import av
    from media_index import packet_index

    simple = hevc()
    scale, stamps = packet_index(simple)
    with av.open(str(simple)) as container:
        frames = list(container.decode(video=0))
    assert len(stamps) == 25
    assert [n * scale for n in stamps] == [f.pts * f.time_base for f in frames]
    assert frames[0].format.name == "yuv420p10le"
    reordered = hevc(b_frames=3)
    b_scale, b_stamps = packet_index(reordered)
    with av.open(str(reordered)) as container:
        b_frames = list(container.decode(video=0))
    assert [n * b_scale for n in b_stamps] == [f.pts * f.time_base for f in b_frames]
    assert packet_index(hevc(tag="hev1")) is None


def test_rough_cut_reuses_index_and_fingerprint_at_long_path(hevc, tmp_path, monkeypatch):
    # Keep temp state isolated from the user's source cache.
    monkeypatch.setenv("MINIMAX_SOURCE_CACHE", str(tmp_path / "source-cache"))
    pytest.importorskip("av")
    pytest.importorskip("PIL")
    import fast_media
    import media_index
    import rough_cut

    old = hevc()
    directory = tmp_path / ("edit-" + "d" * (206 - len(str(tmp_path))))
    directory.mkdir()
    assert len(str(directory)) > 200
    source_parent = tmp_path / ("src-" + "s" * (202 - len(str(tmp_path))))
    source_parent.mkdir()
    source = source_parent / "original.mp4"
    shutil.move(old, source)
    with source.open("ab") as stream:
        count = 9 * 1024 ** 2
        stream.write(count.to_bytes(4, "big") + b"free" + bytes(count - 8))
    if media_index.source_cache(source) is None:
        pytest.skip("This machine's temp files do not qualify for local fingerprint reuse")
    lut = tmp_path / "identity.cube"
    lut.write_text("LUT_3D_SIZE 2\n" + "\n".join(
        f"{red} {green} {blue}"
        for blue in range(2) for green in range(2) for red in range(2)
    ) + "\n", encoding="ascii")
    first = rough_cut.preview(str(source), str(directory), 0.2, 0.7, width=100, dlog_lut=str(lut))
    assert first["color_action"] == "explicit"
    assert first["sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
    index = directory / media_index.PROJECT_INDEX
    entries = list(index.glob("*.pts.z"))
    assert len(entries) == 1 and entries[0].name.startswith("f-")

    def forbidden(*args, **kwargs):
        pytest.fail("A warm rough cut must reuse its source hash and timestamp index")

    real_digest = media_index.hashlib.file_digest

    def guard_original(stream, *args):
        if Path(stream.name) == source:
            return forbidden()
        return real_digest(stream, *args)

    monkeypatch.setattr(media_index.hashlib, "file_digest", guard_original)
    monkeypatch.setattr(fast_media, "packet_index", forbidden)
    second = rough_cut.preview(str(source), str(directory), 0.2, 0.7, width=100, dlog_lut=str(lut))
    assert first["sha256"] == second["sha256"]
    assert [f["source_pts"] for f in first["windows"]["start"]] == [
        f["source_pts"] for f in second["windows"]["start"]
    ]

    start = second["windows"]["start"][len(second["windows"]["start"]) // 2]["frame"]
    end = second["windows"]["end"][len(second["windows"]["end"]) // 2]["frame"]
    exported = rough_cut.confirm(second["receipt"], start, end, "Use these two frames")
    assert Path(exported["output"]).is_file()
    assert Path(exported["project"]).is_file()
    assert exported["source_sha256"] == first["sha256"]
    assert exported["dlog_lut"]["sha256"] == first["dlog_lut"]["sha256"]



def test_trusted_fingerprint_preserves_legacy_memo_and_strict_reads_bytes(tmp_path, monkeypatch):
    import media_index

    monkeypatch.setenv("MINIMAX_SOURCE_CACHE", str(tmp_path / "new"))
    source = tmp_path / "source"
    source.write_bytes(b"z" * (8 * 1024 ** 2))
    common = media_index.source_cache(source)
    if common is None:
        pytest.skip("This machine's temp files do not qualify for local fingerprint reuse")
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    with source.open("rb") as stream:
        stamp = media_index._file_stamp(stream, os.fstat(stream.fileno()))
        signature = media_index._signature(stream, stamp)
    sha = hashlib.sha256(source.read_bytes()).hexdigest()
    key = hashlib.sha256(os.fsencode(source.resolve())).hexdigest()
    (legacy / f"source-{key}.json").write_text(json.dumps({"signature": signature, "sha256": sha}))
    real = hashlib.file_digest
    calls = []

    def checked(*args):
        calls.append(1)
        return real(*args)

    monkeypatch.setattr(media_index.hashlib, "file_digest", checked)
    assert media_index.digest(source, legacy, "trusted-local") == sha
    assert media_index.digest(source, legacy, "trusted-local") == sha
    assert not calls
    assert len(list(common.glob("d-*.json"))) == 1
    assert media_index.digest(source, legacy, "strict") == sha
    assert calls == [1]


def test_episode_cleanup_only_removes_its_generated_index(tmp_path):
    from episode_cleanup import run
    from media_index import PROJECT_INDEX

    final = tmp_path / "final.mp4"
    final.write_bytes(b"confirmed")
    project = tmp_path / "edit-project.json"
    original = tmp_path / "original.mp4"
    original.write_bytes(b"source")
    project.write_text(json.dumps({"sources": {"camera": {"path": original.name}},
                                   "output": {"path": final.name}}), encoding="utf-8")
    cache = tmp_path / PROJECT_INDEX
    cache.mkdir()
    index = cache / ("f-" + "a" * 24 + ".pts.z")
    index.write_bytes(b"generated index")
    graded = cache / ("g-" + "b" * 24 + ".pngc")
    graded.write_bytes(b"generated preview")
    unknown = cache / "notes.txt"
    unknown.write_bytes(b"user notes")
    preview = run(project, final.name, False)
    assert {row["path"] for row in preview["files"]} == {
        f"{PROJECT_INDEX}/{index.name}", f"{PROJECT_INDEX}/{graded.name}",
    }
    run(project, final.name, True, preview["preview_id"])
    assert not index.exists() and not graded.exists()
    assert final.read_bytes() == b"confirmed"
    assert unknown.read_bytes() == b"user notes"


def test_encoder_calibration_lock_allows_one_process(tmp_path):
    from media_acceleration import _try_lock

    code = ("from pathlib import Path; import sys; "
            "sys.path.insert(0, sys.argv[1]); from media_acceleration import _try_lock; "
            "\nwith _try_lock(Path(sys.argv[2])) as acquired: print(acquired)")
    argv = [sys.executable, "-B", "-c", code, str(media_tools.SCRIPTS), str(tmp_path)]
    with _try_lock(tmp_path) as acquired:
        assert acquired
        assert subprocess.check_output(argv, text=True, timeout=10).strip() == "False"
    assert subprocess.check_output(argv, text=True, timeout=10).strip() == "True"
