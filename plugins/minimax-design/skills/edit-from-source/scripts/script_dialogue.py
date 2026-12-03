"""Compare explicit screenplay dialogue and shot windows with source-time recognition."""

from difflib import SequenceMatcher
import hashlib
import json
import re
from time import perf_counter
import unicodedata

from media_index import atomic_write

SHOT_ROW = re.compile(
    r"^\s*\|\s*(\d+(?:\.\d+)?)\s*[-–—~～至]\s*(\d+(?:\.\d+)?)\s*(?:秒|s)?\s*\|(.+)\|\s*$"
)
ACTOR = r"[A-Z][A-Za-z0-9_-]*(?:[ -][A-Z][A-Za-z0-9_-]*)*"
NAMED_DIALOGUE = re.compile(
    rf"^\s*(?:\*\*)?({ACTOR})(?:\*\*)?(?:[（(][^）)]*[）)])?(?:\*\*)?\s*(?:[:：]\s*)?[“\"](.+?)[”\"]\s*$"
)
SHOT_DIALOGUE = re.compile(r"\*\*[“\"](.+?)[”\"]\*\*")
SAY = re.compile(
    r"(?:说(?:完|出|道)?|念(?:完|出)?|宣布|接上|问(?:道)?|回答|喊(?:道)?|回应|传出)[^。！？“”\"]*$"
)
WORDS = re.compile(r"[\u3400-\u9fff]|[^\W_]+(?:'[^\W_]+)*", re.UNICODE)
WINDOW_MARGIN = 2.0


def tokens(value):
    return WORDS.findall(
        unicodedata.normalize("NFKC", value).casefold().replace("’", "'")
    )


def script_lines(text):
    """Use named quoted dialogue and explicitly spoken bold quotes in timed storyboard rows."""
    lines = []
    for index, line in enumerate(text.splitlines(), 1):
        if match := NAMED_DIALOGUE.match(line):
            speaker, dialogue = match.groups()
            lines.append(
                {"speaker": speaker, "text": dialogue.replace("**", ""), "line": index}
            )
        elif row := SHOT_ROW.match(line):
            lower, upper, description = row.groups()
            window = [float(lower), float(upper)]
            previous = 0
            speaker = None
            for quote in SHOT_DIALOGUE.finditer(description):
                lead = description[previous : quote.start()]
                previous = quote.end()
                if not SAY.search(lead):
                    continue
                clause = re.split(r"[。！？；，]", lead)[-1]
                actors = re.findall(ACTOR, clause)
                focus = re.search(rf"(?:看|拍|对着|对准)\s*({ACTOR})", lead)
                if len(actors) == 1:
                    speaker = actors[0]
                elif speaker is None:
                    fallback = focus or re.search(ACTOR, lead)
                    if fallback:
                        speaker = fallback[1] if focus else fallback[0]
                item = {
                    "speaker": speaker,
                    "text": quote[1],
                    "line": index,
                    "shot_window": window.copy(),
                }
                if (
                    lines
                    and speaker is not None
                    and lines[-1]["speaker"] == speaker
                    and "shot_window" in lines[-1]
                    and window[0] <= lines[-1]["shot_window"][1]
                    and lines[-1]["text"][-1:] not in ".!?。？！—…"
                ):
                    lines[-1]["text"] += " " + item["text"]
                    lines[-1]["shot_window"][1] = window[1]
                else:
                    lines.append(item)
    return [item for item in lines if tokens(item["text"])]


def recorded_words(segments):
    return [
        (token, word["start"], word["end"], index)
        for index, segment in enumerate(segments)
        for word in (segment.get("words") or [segment])
        for token in tokens(word["text"])
    ]


def within_window(start, end, window):
    return window is None or (
        window[0] - WINDOW_MARGIN <= start and end <= window[1] + WINDOW_MARGIN
    )


def align_lines(lines, full, reviews):
    audio = recorded_words(full["segments"])
    actual = [item[0] for item in audio]
    spans = []
    expected = []
    for line in lines:
        phrase = tokens(line["text"])
        spans.append((len(expected), len(expected) + len(phrase)))
        expected.extend(phrase)
    matcher = SequenceMatcher(None, expected, actual, autojunk=False)
    aligned = {
        group.a + idx: group.b + idx
        for group in matcher.get_matching_blocks()
        for idx in range(group.size)
    }
    matched_tokens = set(aligned.values())
    result = []
    accepted = -1
    reviewed = [
        (window["window"], recorded_words(window["segments"])) for window in reviews
    ]
    for line, (lower, upper) in zip(lines, spans):
        window = line.get("shot_window")
        phrase = expected[lower:upper]
        hits = [aligned[i] for i in range(lower, upper) if i in aligned]
        item = {**line, "status": "missing"}
        if not hits:
            result.append(item)
            continue
        first, last = hits[0], hits[-1]
        if window is not None:
            nearby = [
                index
                for index in range(max(0, accepted + 1), len(actual) - len(phrase) + 1)
                if actual[index : index + len(phrase)] == phrase
                and within_window(
                    audio[index][1], audio[index + len(phrase) - 1][2], window
                )
                and all(
                    token not in matched_tokens or token in hits
                    for token in range(index, index + len(phrase))
                )
            ]
            if nearby:
                first = min(nearby, key=lambda index: abs(audio[index][1] - window[0]))
                last = first + len(phrase) - 1
        while (
            first > accepted + 1
            and audio[first - 1][3] == audio[first][3]
            and (first - 1 not in matched_tokens or first - 1 in hits)
        ):
            first -= 1
        while (
            last + 1 < len(audio)
            and audio[last + 1][3] == audio[last][3]
            and (last + 1 not in matched_tokens or last + 1 in hits)
        ):
            last += 1
        accepted = last
        start, end = audio[first][1], audio[last][2]
        observed = actual[first : last + 1]
        item.update(start=start, end=end, observed=" ".join(observed), evidence="full")
        if observed == phrase:
            item["status"] = (
                "matched"
                if within_window(start, end, window)
                else "outside_shot_window"
            )
        else:
            item["status"] = "differs"
            for bounds, words in reviewed:
                if bounds[0] <= start + 0.1 and bounds[1] >= end - 0.1:
                    local = [
                        word
                        for word in words
                        if word[1] < end + 0.6 and start - 0.6 < word[2]
                    ]
                    if local and [word[0] for word in local] == phrase:
                        s, e = local[0][1], local[-1][2]
                        item.update(
                            start=s,
                            end=e,
                            observed=" ".join(phrase),
                            evidence="local_review",
                            status="matched"
                            if within_window(s, e, window)
                            else "outside_shot_window",
                            full_recognition=" ".join(observed),
                        )
                        break
        result.append(item)
    return result


def compare_script(path, full, reviews, cache):
    started = perf_counter()
    source = path.read_bytes()
    key = hashlib.sha256(source).hexdigest()
    evidence = [
        full["segments"],
        [{"window": row["window"], "segments": row["segments"]} for row in reviews],
    ]
    frozen = json.dumps([3, key, evidence], sort_keys=True).encode("utf-8")
    target = cache / ("dialogue-script-" + hashlib.sha256(frozen).hexdigest() + ".json")
    try:
        alignment = json.loads(target.read_bytes())
    except (FileNotFoundError, ValueError):
        lines = script_lines(source.decode("utf-8-sig"))
        if not lines:
            raise ValueError(
                "No explicit quoted dialogue in the supplied script or storyboard"
            )
        dialogue = align_lines(lines, full, reviews)
        alignment = {
            "dialogue": dialogue,
            "unmapped_audio": [
                segment
                for segment in full["segments"]
                if not any(
                    max(segment["start"], row["start"])
                    < min(segment["end"], row["end"])
                    for row in dialogue
                    if "start" in row
                )
            ],
        }
        atomic_write(target, json.dumps(alignment, ensure_ascii=False).encode())
        hit = False
    else:
        hit = True
    return {
        "path": str(path),
        "sha256": key,
        "cache_hit": hit,
        "seconds": round(perf_counter() - started, 4),
        **alignment,
    }
