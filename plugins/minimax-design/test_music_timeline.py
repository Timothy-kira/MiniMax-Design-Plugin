"""Check background music alignment against real project-file time bases."""

from pathlib import Path
import hashlib
import json
import sys
import tempfile
import unittest
import wave

sys.path.insert(0, str(Path(__file__).parent / "skills/edit-from-source/scripts"))
from music_timeline import align  # noqa: E402


class MusicTimelineTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name)
        self.camera = self.base / "source picture.mp4"
        self.camera.touch()
        self.song = self.base / "music.wav"
        self.write_wav(self.song)

    def write_wav(self, target):
        with wave.open(str(target), "wb") as out:
            out.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
            out.writeframes(bytes(20 * 8000 * 2))

    def project(self, name, video, audio=(), lyrics=(), labels=(), sources=None):
        p = self.base / f"{name}.json"
        p.write_text(
            json.dumps(
                {
                    "fps": 24,
                    "sources": {
                        "camera": {"path": self.camera.name},
                        "music": {"path": self.song.name},
                        **(sources or {}),
                    },
                    "timeline": {
                        "video": video,
                        "audio": audio,
                        "lyrics": lyrics,
                        "music_labels": labels,
                    },
                }
            ),
            encoding="utf8",
        )
        return p

    def span(self, start, stop, at, **fields):
        return {"source": "camera", "in": start, "out": stop, "at": at, **fields}

    def track(self, start, stop, at, **fields):
        return {
            "source": "music",
            "in": start,
            "out": stop,
            "at": at,
            "gain_db": -13,
            **fields,
        }

    def test_follow_picture_retains_surviving_song_and_fades(self):
        reference = self.project(
            "approved",
            [self.span(0, 12, 0)],
            [self.track(5, 17, 0, fade_in=3, fade_out=3)],
            [{"text": "Keep going", "start": 4, "end": 8}],
        )
        target = self.project(
            "new",
            [
                self.span(2, 5, 0, source="embedded"),
                {"source": "camera", "in_frame": 168, "out_frame": 264, "at_frame": 72},
            ],
            sources={"embedded": {"path": reference.name}},
        )
        plan = align(target, [reference], "follow-picture")
        self.assertEqual(
            [(c["in"], c["out"], c["at"]) for c in plan["audio"]],
            [(7, 10, 0), (12, 16, 3)],
        )
        self.assertEqual(
            plan["audio"][0]["fades_before_trim"][0],
            {"direction": "in", "start": 5, "end": 8, "curve": "tri"},
        )
        self.assertEqual(
            plan["audio"][1]["fades_before_trim"][1],
            {"direction": "out", "start": 14, "end": 17, "curve": "tri"},
        )
        self.assertEqual(
            [(c["start"], c["end"]) for c in plan["lyrics"]], [(2, 3), (3, 4)]
        )

    def test_continuous_join_rephases_restarted_music_and_moves_lyrics(self):
        first = self.project(
            "first",
            [self.span(0, 6, 0)],
            [self.track(1, 7, 0, fade_in=0.2, fade_out=0.6)],
        )
        second = self.project(
            "second",
            [self.span(6, 12, 0)],
            [self.track(4, 10, 0, fade_in=0.5, fade_out=0.3)],
            [{"text": "Count in", "start": 4.8, "end": 5.4}],
        )
        target = self.project("joined", [self.span(0, 12, 0)])
        plan = align(target, [first, second], "continuous")
        self.assertEqual(len(plan["audio"]), 1)
        music = plan["audio"][0]
        self.assertEqual((music["in"], music["out"], music["at"]), (1, 13, 0))
        self.assertEqual(
            music["fades_before_trim"],
            [
                {"direction": "in", "start": 1, "end": 1.2, "curve": "tri"},
                {"direction": "out", "start": 12.7, "end": 13, "curve": "tri"},
            ],
        )
        self.assertEqual([(c["start"], c["end"]) for c in plan["lyrics"]], [(7.8, 8.4)])
        self.assertEqual(
            len(align(target, [first, second], "follow-picture")["audio"]), 2
        )

    def test_already_continuous_preview_join_removes_only_seam_fades(self):
        first = self.project(
            "first",
            [self.span(0, 5, 0)],
            [self.track(2, 7.04, 0, fade_in=0.3, fade_out=1)],
        )
        second = self.project(
            "second",
            [self.span(5, 10, 0)],
            [self.track(7, 12, 0, fade_in=1.2, fade_out=0.2)],
        )
        target = self.project("combined", [self.span(0, 10, 0)])
        track = align(target, [first, second], "follow-picture")["audio"]
        self.assertEqual(len(track), 1)
        self.assertEqual((track[0]["in"], track[0]["out"]), (2, 12))
        self.assertEqual(
            [
                (fade["direction"], fade["start"], fade["end"])
                for fade in track[0]["fades_before_trim"]
            ],
            [("in", 2, 2.3), ("out", 11.8, 12)],
        )

    def test_intentional_crossfade_preserves_tracks_and_needs_a_cue_owner(self):
        second = self.base / "other.wav"
        self.write_wav(second)
        sources = {"other": {"path": second.name}}
        tracks = [
            self.track(0, 8, 0, fade_out=2),
            self.track(0, 6, 6, source="other", role="music", fade_in=2),
        ]
        target = self.project("target", [self.span(1, 10, 0)])
        approved = self.project(
            "approved",
            [self.span(0, 12, 0)],
            tracks,
            [{"music": "other", "text": "New song", "start": 7, "end": 9}],
            sources=sources,
        )
        result = align(target, [approved], "continuous")
        self.assertEqual(
            [track["source"] for track in result["audio"]], ["music", "other"]
        )
        self.assertEqual(result["audio"][1]["at"], 5)
        self.assertEqual(result["audio"][0]["fades_before_trim"][0]["end"], 8)
        self.assertEqual(result["audio"][1]["fades_before_trim"][0]["end"], 2)
        self.assertEqual(result["lyrics"][0]["start"], 6)

        bad = self.project(
            "ambiguous lyrics",
            [self.span(0, 12, 0)],
            tracks,
            [{"text": "Who?", "start": 7, "end": 9}],
            sources=sources,
        )
        with self.assertRaisesRegex(ValueError, "overlaps multiple tracks"):
            align(target, [bad], "continuous")

    def test_repeated_picture_in_approved_cut_is_ambiguous(self):
        reference = self.project(
            "replay",
            [self.span(0, 5, 0), self.span(0, 5, 5)],
            [self.track(0, 10, 0)],
        )
        target = self.project("target", [self.span(0, 5, 0)])
        with self.assertRaisesRegex(ValueError, "more than once"):
            align(target, [reference], "follow-picture")

    def test_verified_clip_receipt_aligns_bgm_without_changing_project(self):
        original = self.project(
            "original", [self.span(0, 8, 0, stream=1)], [self.track(3, 11, 0)]
        )
        clip = self.base / "standalone.mp4"
        clip.write_bytes(b"independently exported clip")
        receipt = self.base / "match.json"

        def identity(p):
            return {
                "path": str(p),
                "sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
            }

        receipt.write_text(
            json.dumps(
                {
                    "schema": 1,
                    "source": identity(self.camera),
                    "clip": identity(clip),
                    "source_in": 2,
                    "source_out": 5,
                }
            ),
            encoding="utf8",
        )
        before = original.read_bytes()
        plan = align(original, [original], "follow-picture", ("camera", receipt))
        track = plan["audio"][0]
        self.assertEqual((track["in"], track["out"], track["at"]), (5, 8, 0))
        self.assertEqual(original.read_bytes(), before)
        clip.write_bytes(b"modified after alignment")
        with self.assertRaisesRegex(ValueError, "changed since alignment"):
            align(original, [original], "follow-picture", ("camera", receipt))
