import os
import re
import math
os.environ["KMP_DUPLICATE_LIB_OK"] = "TRUE"

from pathlib import Path
from faster_whisper import WhisperModel
from typing import List, Dict, Optional
import spacy
import threading
from faster_whisper.audio import decode_audio

from core.audio import refine_segment_edges
from core.segmentation import split_long_utterance, SEGMENTATION_VERSION

_model_cache: Dict[str, WhisperModel] = {}
_nlp = None
_model_lock = threading.RLock()


def get_nlp():
    global _nlp
    with _model_lock:
        if _nlp is None:
            _nlp = spacy.load("en_core_web_sm")
    return _nlp


def get_model(model_name: str) -> WhisperModel:
    from core.execution import load_config, effective_workers
    config=load_config();workers=effective_workers(config);key=(model_name,config['cpu_threads'],workers)
    with _model_lock:
        if key not in _model_cache:
            _model_cache.clear()
            _model_cache[key]=WhisperModel(model_name,device='cpu',compute_type='float32',
                cpu_threads=config['cpu_threads'],num_workers=workers)
        return _model_cache[key]


def transcribe(
    audio_path: str,
    model_name: str = "base.en",
    min_duration: float = 2.5,
    max_duration: float = 12.0,
    merge_threshold: float = 2.0,
    srt_path: Optional[str] = None,
    split_by_punctuation: bool = False,
    use_srt: bool = False,
    end_padding: float = 0.15,
    vad_min_silence_ms: int = 300,
) -> List[Dict]:
    # Only use SRT if explicitly enabled
    if use_srt:
        if srt_path is None:
            candidate = Path(audio_path).with_suffix(".srt")
            if candidate.exists():
                srt_path = str(candidate)
        if srt_path and Path(srt_path).exists():
            entries = _parse_srt_entries(srt_path)
            if entries:
                audio = decode_audio(audio_path)
                return _sentences_from_srt_entries(
                    entries, min_duration, max_duration, end_padding,
                    merge_threshold=merge_threshold, audio=audio,
                )

    # Fall back to Whisper
    model = get_model(model_name)
    audio = decode_audio(audio_path)
    segments, _ = model.transcribe(
        audio,
        word_timestamps=True,
        language="en",
        beam_size=5,
        condition_on_previous_text=False,
        vad_filter=True,
        vad_parameters={"min_silence_duration_ms": vad_min_silence_ms},
    )

    words = []
    for seg in segments:
        if seg.words:
            for w in seg.words:
                words.append({"word": w.word, "start": w.start, "end": w.end})

    if not words:
        return []

    if split_by_punctuation:
        return _sentences_from_punctuation(
            words, min_duration, max_duration, end_padding, merge_threshold, audio,
        )
    return _sentences_from_words(
        words, min_duration, max_duration, end_padding, merge_threshold, audio,
    )


def _sentences_from_punctuation(
    words: List[Dict],
    min_dur: float,
    max_dur: float,
    end_padding: float = 0.15,
    merge_threshold: float = 2.0,
    audio=None,
) -> List[Dict]:
    """Split at complete sentences; never force a split inside a sentence."""
    raw = []
    current_words = []
    for w in words:
        current_words.append(w)
        if _ends_sentence(w["word"]):
            raw.append({
                "start": current_words[0]["start"],
                "end": current_words[-1]["end"],
                "text": _word_text(current_words),
                "words": list(current_words),
            })
            current_words = []
    if current_words:
        raw.append({
            "start": current_words[0]["start"],
            "end": current_words[-1]["end"],
            "text": _word_text(current_words),
            "words": list(current_words),
        })
    return _merge_and_split(raw, min_dur, max_dur, end_padding, merge_threshold, audio)


def _ends_sentence(text: str) -> bool:
    return bool(re.search(r'[.?!。？！…][\s\"\'”’»)\]]*$', text.strip()))


def _word_text(words: List[Dict]) -> str:
    return " ".join(w["word"].strip() for w in words).strip()


def _srt_time(ts: str) -> float:
    """Parse SRT timestamp '00:01:23,456' → seconds."""
    ts = ts.replace(",", ".")
    h, m, rest = ts.split(":")
    return int(h) * 3600 + int(m) * 60 + float(rest)


def _parse_srt_entries(srt_path: str) -> List[Dict]:
    """Parse SRT cues, preserving spaces at normal subtitle line breaks."""
    text = Path(srt_path).read_text(encoding="utf-8-sig")
    blocks = re.split(r"\n\s*\n", text.strip())
    entries = []
    for block in blocks:
        lines = block.strip().splitlines()
        tc_line = None
        text_lines = []
        for line in lines:
            if "-->" in line:
                tc_line = line
            elif tc_line is not None and not line.strip().isdigit():
                text_lines.append(line.strip())
        if not tc_line or not text_lines:
            continue
        try:
            parts = tc_line.split("-->")
            t_start = _srt_time(parts[0].strip())
            t_end = _srt_time(parts[1].strip())
        except Exception:
            continue

        # Normal subtitle line wrapping separates words, not parts of words.
        raw = text_lines[0]
        for line in text_lines[1:]:
            if raw.endswith("-") and line and line[0].isalpha():
                raw = raw[:-1] + line
            else:
                raw += " " + line
        raw = re.sub(r"<[^>]+>", "", raw).strip()
        if raw:
            entries.append({"start": t_start, "end": t_end, "text": raw})
    return entries


def _sentences_from_srt_entries(
    entries: List[Dict],
    min_dur: float,
    max_dur: float,
    end_padding: float = 0.15,
    merge_threshold: float = 2.0,
    audio=None,
) -> List[Dict]:
    """
    Use SRT cue times directly (no interpolation) + spaCy for sentence boundaries.
    Each merged sentence's start/end comes from the first/last SRT entry it spans.
    """
    nlp = get_nlp()

    # Build full text, tracking character range of each entry
    full_text = ""
    entry_ranges = []
    for i, entry in enumerate(entries):
        sc = len(full_text)
        full_text += entry["text"].strip()
        entry_ranges.append((sc, len(full_text), i))
        full_text += " "

    doc = nlp(full_text)

    raw_sentences = []
    last_entry = -1
    for sent in doc.sents:
        sc, ec = sent.start_char, sent.end_char
        overlapping = [ei for (es, ee, ei) in entry_ranges if ee > sc and es < ec]
        if not overlapping:
            continue
        # A cue has no word timestamps. If two sentences share it, keep them
        # together rather than inventing a timing ratio or replaying the cue twice.
        if raw_sentences and (overlapping[0] <= last_entry or not _ends_sentence(raw_sentences[-1]["text"])):
            raw_sentences[-1]["end"] = entries[overlapping[-1]]["end"]
            raw_sentences[-1]["text"] += " " + sent.text.strip()
        else:
            raw_sentences.append({
                "start": entries[overlapping[0]]["start"],
                "end": entries[overlapping[-1]]["end"],
                "text": sent.text.strip(),
            })
        last_entry = overlapping[-1]

    return _merge_and_split(raw_sentences, min_dur, max_dur, end_padding, merge_threshold, audio)


def _sentences_from_words(
    words: List[Dict],
    min_dur: float,
    max_dur: float,
    end_padding: float = 0.15,
    merge_threshold: float = 2.0,
    audio=None,
) -> List[Dict]:
    nlp = get_nlp()

    full_text = ""
    offsets = []
    for w in words:
        start_char = len(full_text)
        token = w["word"].strip()
        full_text += token
        end_char = len(full_text)
        offsets.append((start_char, end_char))
        full_text += " "

    doc = nlp(full_text)
    sent_spans = list(doc.sents)

    # Every Whisper word belongs to exactly one sentence. spaCy can split inside
    # a Whisper token (URLs, punctuation, quotes); never duplicate that token.
    cuts = {sent.end_char for sent in sent_spans}
    raw_sentences = []
    current_words = []
    for i, word in enumerate(words):
        current_words.append(word)
        if offsets[i][1] in cuts and _ends_sentence(_word_text(current_words)):
            raw_sentences.append(_word_segment(current_words))
            current_words = []
    if current_words:
        raw_sentences.append(_word_segment(current_words))

    return _merge_and_split(raw_sentences, min_dur, max_dur, end_padding, merge_threshold, audio)


def _word_segment(words: List[Dict]) -> Dict:
    return {
        "start": words[0]["start"],
        "end": words[-1]["end"],
        "text": _word_text(words),
        "words": list(words),
    }


def _merge_and_split(
    segments: List[Dict],
    min_dur: float,
    max_dur: float,
    end_padding: float = 0.15,
    merge_threshold: float = 2.0,
    audio=None,
) -> List[Dict]:
    """Group sentences around a soft target, splitting long timed utterances.

    The legacy max_dur setting is now a target, not a hard upper bound. Only
    credible clause/turn boundaries are required; no word/character-ratio cuts.
    """
    if not segments:
        return []
    if not all(math.isfinite(value) and value >= 0 for value in (min_dur, max_dur, end_padding, merge_threshold)):
        raise ValueError("分句参数必须是非负有限数值")

    target = max(float(max_dur), 0.1)
    expanded = []
    for segment in segments:
        if segment.get('words') and segment['end'] - segment['start'] > target * 1.5:
            expanded.extend(split_long_utterance(segment, target, get_nlp()))
        else:
            expanded.append(segment.copy())
    segments = expanded
    count = len(segments)
    costs = [float("inf")] * (count + 1)
    following = [0] * count
    costs[count] = 0.0
    for i in range(count - 1, -1, -1):
        for j in range(i, count):
            if j > i and segments[j].get('_keep_boundary'):
                break
            if j > i and segments[j]["start"] - segments[j - 1]["end"] > merge_threshold:
                break  # Do not merge across long pauses / separate turns.
            duration = segments[j]["end"] - segments[i]["start"]
            if j > i and duration > target * 1.5:
                break  # Do not glue a short response to an oversized long turn.
            shortfall = max(0.0, min(min_dur, target * 0.35) - duration) / target
            cost = ((duration - target) / target) ** 2 + 4 * shortfall ** 2 + costs[j + 1]
            if cost < costs[i]:
                costs[i] = cost
                following[i] = j + 1
            if duration >= target * 1.5:
                break  # Whole long sentences remain valid candidates.

    result = []
    i = 0
    while i < count:
        group = segments[i:following[i]]
        result.append({
            "start": float(group[0]["start"]),
            "end": float(group[-1]["end"]),
            "text": " ".join(s["text"].strip() for s in group),
            "segmentation_version": SEGMENTATION_VERSION,
            "target_duration": target,
        })
        if group[0].get('boundary_reason'):
            result[-1]['boundary_reason'] = group[0]['boundary_reason']
        word_list = [w for s in group for w in s.get('words', [])]
        if word_list:
            result[-1]['words'] = word_list
        i = following[i]

    # Keep raw speech edges separate from playback padding. Adjacent segments
    # share a safe boundary so compensation cannot include another sentence.
    if audio is not None:
        refine_segment_edges(result, audio)
    for i in range(len(result) - 1):
        left, right = result[i], result[i + 1]
        if left["end"] > right["start"]:
            boundary = (left["end"] + right["start"]) / 2
            left["end"] = right["start"] = boundary

    for i, seg in enumerate(result):
        seg["id"] = i
        seg["speech_start"] = round(seg["start"], 3)
        seg["speech_end"] = round(seg["end"], 3)
        if seg['speech_end'] - seg['speech_start'] > target * 2:
            seg['needs_boundary_review'] = True
        seg["start_limit"] = round(
            (result[i - 1]["speech_end"] + seg["start"]) / 2 if i else 0.0, 3,
        )
        next_start = result[i + 1]["start"] if i + 1 < len(result) else None
        end_limit = (seg["end"] + next_start) / 2 if next_start is not None else None
        if audio is not None and end_limit is None:
            end_limit = len(audio) / 16000
        seg["end_limit"] = round(end_limit, 3) if end_limit is not None else None
        padded_end = seg["end"] + max(0.0, end_padding)
        if end_limit is not None:
            padded_end = min(padded_end, end_limit)
        seg["start"] = seg["speech_start"]
        seg["end"] = round(padded_end, 3)
    return result
