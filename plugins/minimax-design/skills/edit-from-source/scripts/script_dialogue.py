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
SHOT_DIALOGUE = re.compile(r'\*\*[“"]([^”"]+)[”"]\*\*|[“"]([^”"]+)[”"]')
SAY = re.compile(
    r"(?:说(?:完|出|道|清楚|给[^，。！？]*听)?|念(?:完|出)?|宣布|接上|问(?:道|了一声)?|"
    r"答|回答|喊(?:道)?|回应|传出|传来[^，。！？]*的声音|改口|补(?:了)?一句)\s*[:：]?\s*$"
)
CHARACTER_ASSET = re.compile(r"^\s*-\s+@图片\d+\s+(" + ACTOR + r")(?=[。．.｜|：:])", re.M)
WORDS = re.compile(r"[\u3400-\u9fff]|[^\W_]+(?:'[^\W_]+)*", re.UNICODE)
WINDOW_MARGIN = 2.0


def tokens(value):
    return WORDS.findall(
        unicodedata.normalize("NFKC", value).casefold().replace("’", "'")
    )


def script_lines(text):
    """Read named lines and quoted speech following a speaking cue in timed rows."""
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
                sentence = re.split(r"[。！？]", lead)[-1]
                voice = re.search(rf"传来\s*({ACTOR})\s*的声音", sentence)
                actor = next(
                    (match for clause in reversed(re.split(r"[；，]", sentence))
                     if (match := re.match(ACTOR, clause.lstrip()))),
                    None,
                )
                focus = re.search(rf"(?:看|拍|对着|对准)\s*({ACTOR})", lead)
                if voice:
                    speaker = voice[1]
                elif actor:
                    speaker = actor[0]
                elif speaker is None:
                    fallback = focus or re.search(ACTOR, lead)
                    if fallback:
                        speaker = fallback[1] if focus else fallback[0]
                item = {
                    "speaker": speaker,
                    "text": quote[1] or quote[2],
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


def similar_name(expected, actual, names):
    return (
        expected in names
        and actual not in names
        and SequenceMatcher(None, expected, actual).ratio() >= 0.65
    )


def align_lines(lines, full, reviews, names):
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
    # A misspelled leading name can be assigned to the previous ASR segment.
    # Reserve it only when two exact neighboring words anchor it to this line.
    # Keep the original audio spelling and the regular mismatch status.
    for lower, upper in spans:
        if upper - lower < 3 or lower in aligned:
            continue
        first_word = aligned.get(lower + 1)
        if first_word is None or first_word < 1 or aligned.get(lower + 2) != first_word + 1:
            continue
        position = first_word - 1
        if position not in matched_tokens and similar_name(expected[lower], actual[position], names):
            if position > aligned.get(lower - 1, -1):
                aligned[lower] = position
                matched_tokens.add(position)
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


def name_spelling_hint(row, names):
    if row["status"] != "differs":
        return None
    intended = tokens(row["text"])
    observed = tokens(row["observed"])
    if len(intended) < 2 or len(intended) != len(observed):
        return None
    changes = [(before, after) for before, after in zip(intended, observed) if before != after]
    if len(changes) == 1:
        expected, actual = changes[0]
        if similar_name(expected, actual, names):
            return {"expected": names[expected], "observed_token": actual}
    return None


def compare_script(path, full, reviews, cache):
    started = perf_counter()
    source = path.read_bytes()
    key = hashlib.sha256(source).hexdigest()
    evidence = [
        full["segments"],
        [{"window": row["window"], "segments": row["segments"]} for row in reviews],
    ]
    frozen = json.dumps([4, key, evidence], sort_keys=True).encode("utf-8")
    target = cache / ("dialogue-script-" + hashlib.sha256(frozen).hexdigest() + ".json")
    try:
        alignment = json.loads(target.read_bytes())
    except (FileNotFoundError, ValueError):
        text = source.decode("utf-8-sig")
        lines = script_lines(text)
        if not lines:
            raise ValueError(
                "No explicit quoted dialogue in the supplied script or storyboard"
            )
        stated_names = set(CHARACTER_ASSET.findall(text))
        stated_names.update(
            row["speaker"] for row in lines if "shot_window" not in row and row["speaker"]
        )
        names = {tokens(name)[0]: name for name in stated_names if len(tokens(name)) == 1}
        dialogue = align_lines(lines, full, reviews, names)
        for row in dialogue:
            if hint := name_spelling_hint(row, names):
                row["name_spelling_hint"] = hint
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
