"""Verify source timing, edited caption reuse, and the local ASR process boundary."""

import hashlib
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from editorial_tools import approve_dialogue_draft, review_dialogue_draft

SCRIPTS = Path(__file__).parent / "skills/edit-from-source/scripts"
sys.path.insert(0, str(SCRIPTS))

import dialogue_timeline as timeline  # noqa: E402
import transcribe_dialogue as asr  # noqa: E402


def write_json(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def write_project(path, sources, audio, subtitles=()):
    return write_json(
        path,
        {
            "sources": sources,
            "fps": 24,
            "timeline": {
                "audio": audio,
                "subtitles": list(subtitles),
            },
        },
    )


def cut(source, start, end, at, **kwargs):
    return {"source": source, "in": start, "out": end, "at": at, **kwargs}


def cli(path, *args):
    process = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "dialogue_timeline.py"),
            str(path),
            *map(str, args),
        ],
        capture_output=True,
        encoding="utf-8",
        timeout=15,
    )
    assert process.returncode == 0, process.stderr
    return json.loads(process.stdout)


def test_source_ass_and_srt_follow_audio_cuts_repeats_and_offsets(tmp_path):
    ass = tmp_path / "approved.ass"
    ass.write_text(
        "[Events]\nFormat: Layer, Start, End, Style, Text\n"
        r"Dialogue: 0,0:00:04.00,0:00:06.00,Default,我原谅你了。\N{\fs37}I forgive you."
        + "\n",
        encoding="utf-8",
    )
    srt = tmp_path / "second.srt"
    srt.write_text(
        "1\n00:00:01,000 --> 00:00:02,500\n早餐好了。\nBreakfast is ready.\n",
        encoding="utf-8",
    )
    source = write_project(
        tmp_path / "project.json",
        {key: {"path": f"{key}.mp4"} for key in ("a", "b", "unknown", "score")},
        [
            cut("a", 4.5, 5.5, 0),
            cut("a", 3, 7, 1),
            {"source": "b", "in_frame": 24, "out_frame": 72, "at_frame": 120},
            cut("unknown", 0, 1, 7),
            cut("score", 0, 7, 0, role="bgm"),
        ],
    )
    result = cli(source, "--captions", f"a={ass}", "--captions", f"b={srt}")
    assert result["unmapped_sources"] == ["unknown"]
    assert result["status"] == "approved"
    cues = result["subtitles"]
    assert [(sub["start"], sub["end"], sub["audio_source"]) for sub in cues] == [
        (0.0, 1.0, "a"),
        (2.0, 4.0, "a"),
        (5.0, 6.5, "b"),
    ]
    assert cues[0]["text"] == "我原谅你了。\nI forgive you."
    assert cues[2]["text"] == "早餐好了。\nBreakfast is ready."


def test_approved_bilingual_cuts_are_reused_without_touching_project(tmp_path):
    original = tmp_path / "first.mp4"
    original.write_bytes(b"same source")
    sources = {"camera": {"path": original.name}}
    approved = [
        {
            "start": 1.25,
            "end": 2.75,
            "language": "zh+en",
            "text": "改好的译文。",
            "translation": "Edited words.",
        }
    ]
    reference = write_project(
        tmp_path / "reference.json",
        sources,
        [
            cut("camera", 5, 8, 1, stream=0),
        ],
        approved,
    )
    destination = write_project(
        tmp_path / "dest.json",
        {"same": {"path": original.name}},
        [
            cut("same", 6, 7, 0, stream=0),
            cut("same", 5, 8, 2, stream=0),
        ],
    )
    saved = destination.read_bytes()
    assert cli(reference)["subtitles"] == approved
    result = cli(destination, "--from-project", reference)
    assert [
        (x["start"], x["end"], x.get("translation")) for x in result["subtitles"]
    ] == [
        (0, 0.75, "Edited words."),
        (2.25, 3.75, "Edited words."),
    ]
    assert destination.read_bytes() == saved


def test_matching_receipt_prorates_cues_and_rejects_changed_clip(tmp_path):
    original, clip = tmp_path / "full.mp4", tmp_path / "clip.mp4"
    original.write_bytes(b"original")
    clip.write_bytes(b"matched")
    project_path = write_project(
        tmp_path / "edit-project.json",
        {"original": {"path": original.name}},
        [
            cut("original", 0, 12, 0),
        ],
    )
    match = write_json(
        tmp_path / "match.json",
        {
            "schema": 1,
            "source_in": 4.6,
            "source_out": 5.5,
            **{
                label: {
                    "path": str(path),
                    "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                }
                for label, path in (("source", original), ("clip", clip))
            },
        },
    )
    captions = write_json(
        tmp_path / "captions.json",
        [
            {"start": 4.5, "end": 4.8, "text": "从片段开始前说的"},
            {"start": 5.2, "end": 6.1, "text": "说到片段之外"},
        ],
    )
    result = cli(
        project_path,
        "--captions",
        f"original={captions}",
        "--matched-clip",
        f"original={match}",
    )
    assert [(cue["start"], cue["end"]) for cue in result["subtitles"]] == [
        (0, 0.2),
        (0.6, 0.9),
    ]
    clip.write_bytes(b"new cut")
    with pytest.raises(ValueError, match="changed since alignment"):
        timeline.matched_cut(
            timeline.read_json(project_path), project_path, "original", match
        )


def test_draft_word_timestamps_are_split_and_remapped(tmp_path):
    draft = write_json(
        tmp_path / "draft.json",
        {
            "status": "draft",
            "full": {
                "segments": [
                    {
                        "start": 0.1,
                        "end": 1.6,
                        "text": "Hello there.",
                        "words": [
                            {"start": 0.1, "end": 0.6, "text": "Hello"},
                            {"start": 0.9, "end": 1.6, "text": "there."},
                        ],
                    },
                ]
            },
        },
    )
    project_path = write_project(
        tmp_path / "edit-project.json",
        {"a": {"path": "a.mp4"}},
        [
            cut("a", 0.5, 1.1, 4),
        ],
    )
    result = cli(project_path, "--captions", f"a={draft}")
    assert result["status"] == "draft"
    assert result["subtitles"][0]["words"] == [
        {"start": 4, "end": 4.1, "text": "Hello"},
        {"start": 4.4, "end": 4.6, "text": "there."},
    ]


def test_approved_dialogue_loads_only_on_its_source_and_draft_project_stays_draft(tmp_path):
    source = tmp_path / "original.mp4"
    source.write_bytes(b"verified source")
    draft = write_json(tmp_path / "draft.json", {
        "status": "draft", "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "source": str(source), "audio_stream": 0,
        "full": {"segments": [{"start": 1.0, "end": 2.0, "text": "Found it."}]},
    })
    project = write_project(tmp_path / "project.json", {"a": {"path": source.name}}, [cut("a", 0.5, 2.5, 3)])
    reference = tmp_path / "reference.json"
    project_data = json.loads(project.read_bytes())
    project_data["timeline"]["audio"] = [cut("a", 0, 3, 0)]
    project_data["timeline"]["subtitles"] = {"file": draft.name}
    write_json(reference, project_data)
    assert cli(project, "--from-project", reference)["status"] == "draft"
    review = review_dialogue_draft(str(draft))
    approved = tmp_path / "approved.json"
    approve_dialogue_draft(str(draft), review["review_sha256"], [{"id": "audio-1", "action": "keep"}],
                           "The original recorded line is approved.", str(approved))
    result = cli(project, "--captions", f"a={approved}")
    assert result["status"] == "approved"
    assert [(row["text"], row["start"], row["end"]) for row in result["subtitles"]] == [("Found it.", 3.5, 4.5)]
    source.write_bytes(b"revised source")
    with pytest.raises(ValueError, match="another source revision"):
        timeline.load_captions(approved, source)


def ffmpeg_binary():
    try:
        return asr.ffmpeg()
    except ValueError:
        pytest.skip("FFmpeg unavailable")


def test_real_pcm_keeps_delayed_audio_on_the_container_timeline(tmp_path):
    np = pytest.importorskip("numpy")
    src = tmp_path / "late.mp4"
    subprocess.run(
        [
            ffmpeg_binary(),
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=black:s=96x64:d=2",
            "-itsoffset",
            "0.5",
            "-f",
            "lavfi",
            "-i",
            "sine=f=300:d=1",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            str(src),
        ],
        check=True,
        timeout=15,
    )
    pcm = np.frombuffer(asr.decode_audio(src, 0), dtype="<f4")
    assert np.max(np.abs(pcm[: int(0.4 * asr.SAMPLE_RATE)])) < 1e-4
    assert (
        np.max(np.abs(pcm[int(0.6 * asr.SAMPLE_RATE) : int(0.8 * asr.SAMPLE_RATE)]))
        > 0.02
    )


def test_full_and_review_share_decode_and_model_and_cache_exact_results(
    tmp_path, monkeypatch
):
    np = pytest.importorskip("numpy")
    src = tmp_path / "original.wav"
    src.write_bytes(b"original")
    fake_model = SimpleNamespace(
        transcribe=Mock(
            side_effect=lambda *_args, **_kw: (
                [
                    SimpleNamespace(
                        start=0.11,
                        end=0.6,
                        text=" Hello",
                        words=[
                            SimpleNamespace(start=0.12, end=0.58, word=" Hello"),
                        ],
                    ),
                ],
                SimpleNamespace(language="en"),
            )
        )
    )
    decode = Mock(return_value=np.zeros(2 * asr.SAMPLE_RATE, dtype="<f4").tobytes())
    load = Mock(return_value=fake_model)
    monkeypatch.setattr(asr, "decode_audio", decode)
    monkeypatch.setattr(asr, "load_model", load)
    monkeypatch.setattr(asr, "ffmpeg_identity", lambda: ["ffmpeg", 1, 1])
    monkeypatch.setattr(asr, "model_identity", lambda *_: {"model": "test"})
    cache = tmp_path / "cache"
    opts = dict(reviews=[(0.5, 1.2)], language="en")
    result = asr.transcribe(src, tmp_path, cache, **opts)
    assert (decode.call_count, load.call_count, fake_model.transcribe.call_count) == (
        1,
        1,
        2,
    )
    assert result["reviews"][0]["segments"][0]["words"] == [
        {"start": 0.62, "end": 1.08, "text": "Hello"},
    ]
    cached = asr.transcribe(src, tmp_path, cache, **opts)
    assert cached["full"]["cache_hit"] and cached["reviews"][0]["cache_hit"]
    assert (decode.call_count, load.call_count, fake_model.transcribe.call_count) == (
        1,
        1,
        2,
    )
    src.write_bytes(b"replaced")
    refreshed = asr.transcribe(src, tmp_path, cache, **opts)
    assert not refreshed["full"]["cache_hit"]
    assert (decode.call_count, load.call_count, fake_model.transcribe.call_count) == (
        2,
        2,
        4,
    )


def word_segment(text, start, end):
    words = text.split()
    step = (end - start) / len(words)
    return {
        "text": text,
        "start": start,
        "end": end,
        "words": [
            {"text": word, "start": start + i * step, "end": start + (i + 1) * step}
            for i, word in enumerate(words)
        ],
    }


def test_script_uses_shot_windows_tracks_speaker_and_verifies_a_continued_line(
    tmp_path,
):
    from script_dialogue import compare_script

    script = tmp_path / "shots.md"
    script.write_text(
        "| 0–5.5 秒 | **三个 “well”** Kaelan 说 **“Well… well… WELL.”** 他说到 “WELL”。 |\n"
        "| 17–22 秒 | Vaughn 说 **“My lord.”** 停半拍接上 **“Breakfast is ready. I cooked you”**。 |\n"
        "| 22–25 秒 | 在 **“two”** 上切回 Kaelan，Vaughn 在画面外连贯说完 **“two big chicken legs.”** |\n"
        "| 25–30 秒 | 镜头对着 Kaelan。他瞄向身旁的 Vaughn。仍端着腔调说 **“I forgive you.”** |\n",
        encoding="utf-8",
    )
    full = {
        "segments": [
            word_segment("Well well well well", 0.4, 5),
            word_segment("My lord", 18.9, 19.5),
            word_segment(
                "Breakfast is ready. I cooked you two big chicken legs.", 20.5, 23.9
            ),
            word_segment("I forgive you", 26.6, 28.5),
        ]
    }
    review = {"window": [0, 5.65], "segments": [word_segment("Well well well", 0.4, 5)]}
    mismatch = compare_script(script, full, [], tmp_path)
    assert mismatch["dialogue"][0]["status"] == "differs"
    checked = compare_script(script, full, [review], tmp_path)
    well, lord, breakfast, forgiveness = checked["dialogue"]
    assert well["evidence"] == "local_review"
    assert well["full_recognition"] == "well well well well"
    assert well["shot_window"] == [0, 5.5]
    assert (well["start"], well["end"]) == (0.4, 5)
    assert lord["shot_window"] == [17, 22]
    assert breakfast["shot_window"] == [17, 25]
    assert breakfast["status"] == "matched"
    assert forgiveness["speaker"] == "Kaelan"
    assert not checked["cache_hit"]
    assert compare_script(script, full, [review], tmp_path)["cache_hit"]


def test_script_audio_drift_omitted_line_and_changed_words_remain_visible(tmp_path):
    from script_dialogue import compare_script

    script = tmp_path / "dialogue.md"
    script.write_text(
        "| 0–2 秒 | Kaelan 说 **“Watch this.”** |\n"
        "**Vaughn**（压低声音）　“Stay here.”\n"
        "**Kaelan**　“I won’t go.”\n",
        encoding="utf-8",
    )
    full = {
        "segments": [
            word_segment("Hey you", 4, 5),
            word_segment("Watch this", 7, 8),
            word_segment("Stay there", 10, 11),
        ]
    }
    comparison = compare_script(script, full, [], tmp_path)
    drift, differs, missing = comparison["dialogue"]
    assert (drift["status"], drift["start"], drift["end"]) == (
        "outside_shot_window",
        7,
        8,
    )
    assert differs["status"] == "differs" and differs["observed"] == "stay there"
    assert missing["status"] == "missing" and "start" not in missing
    assert [item["text"] for item in comparison["unmapped_audio"]] == ["Hey you"]
    with script.open("a", encoding="utf-8") as doc:
        doc.write("\n*慢一点*\n")
    edited = compare_script(script, full, [], tmp_path)
    assert not edited["cache_hit"] and edited["dialogue"] == comparison["dialogue"]


def test_unbolded_dialogue_ignores_reaction_cues_and_surfaces_name_hint(tmp_path):
    from script_dialogue import compare_script

    script = tmp_path / "shots.md"
    script.write_text(
        "- @图片1　Kaelan。角色参考。\n"
        "| 0–4 秒 | Vaughn 的手在画面近处，Kaelan 把玩偶护在胸口，低声改口：“…Was for you.” 从画面外传来 Vaughn 的声音：“Kaelan. Look at me.” |\n"
        "| 4–8 秒 | Vaughn 说清楚：“The someone is you.” 到 “you” 时看 Kaelan。 |\n"
        "| 8–11 秒 | Kaelan 答 “…Yes.”，贴近了才委屈地补一句 “You big meanie.” |\n",
        encoding="utf-8",
    )
    full = {"segments": [
        word_segment("Was for you Kaelyn", 0.5, 2),
        word_segment("Look at me", 2.5, 3),
        word_segment("That someone is you", 5, 6),
        word_segment("Yes", 8.2, 8.9),
        word_segment("You big meanie", 9, 10),
    ]}
    result = compare_script(script, full, [], tmp_path)
    was, name, confession, yes, teasing = result["dialogue"]
    assert [row["status"] for row in (was, yes, teasing)] == ["matched"] * 3
    assert [row["speaker"] for row in (was, name, confession, yes, teasing)] == [
        "Kaelan", "Vaughn", "Vaughn", "Kaelan", "Kaelan"
    ]
    assert name["status"] == "differs" and name["observed"] == "kaelyn look at me"
    assert name["name_spelling_hint"] == {"expected": "Kaelan", "observed_token": "kaelyn"}
    assert confession["status"] == "differs" and confession["observed"] == "that someone is you"
    assert "name_spelling_hint" not in confession
