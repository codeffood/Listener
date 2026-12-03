import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from core.audio import refine_segment_edges, segment_interval
from core.transcriber import (
    _merge_and_split, _parse_srt_entries, _sentences_from_punctuation,
    _sentences_from_srt_entries, _sentences_from_words, transcribe,
)


def timed_words(text, start=0.0, step=0.5):
    return [{"word": " " + token, "start": start + i * step,
             "end": start + (i + 1) * step} for i, token in enumerate(text.split())]


class SegmentationTests(unittest.TestCase):
    def test_complete_long_sentence_is_not_hard_split(self):
        text = "Although the journey took much longer than expected, we finally arrived at the station safely."
        words = timed_words(text, step=1.0)
        for split in (_sentences_from_words, _sentences_from_punctuation):
            with self.subTest(split=split.__name__):
                result = split(words, 2, 5, 0)
                self.assertEqual(len(result), 1)
                self.assertEqual(result[0]["text"], text)
                self.assertGreater(result[0]["end"], 5)

    def test_short_whole_sentences_group_near_target(self):
        sentences = [{"start": i * 3, "end": (i + 1) * 3,
                      "text": f"Sentence {i}."} for i in range(4)]
        result = _merge_and_split(sentences, 2, 6, 0)
        self.assertEqual([s["end"] - s["start"] for s in result], [6, 6])
        self.assertEqual(" ".join(s["text"] for s in result),
                         " ".join(s["text"] for s in sentences))

    def test_duration_can_float_above_target(self):
        result = _merge_and_split([
            {"start": 0, "end": 6, "text": "First sentence."},
            {"start": 6, "end": 12, "text": "Second sentence."},
        ], 2, 10, 0)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["end"], 12)

    def test_do_not_merge_across_long_pause(self):
        result = _merge_and_split([
            {"start": 0, "end": 1, "text": "Hello."},
            {"start": 4, "end": 5, "text": "Goodbye."},
        ], 2, 10, 0, merge_threshold=1)
        self.assertEqual(len(result), 2)

    def test_spacy_abbreviation_and_no_duplicated_words(self):
        words = timed_words("Dr. Smith arrived. He visited example.com. Then he left.")
        result = _sentences_from_words(words, 0, 0.5, 0)
        self.assertEqual([s["text"] for s in result],
                         ["Dr. Smith arrived.", "He visited example.com.", "Then he left."])
        self.assertEqual(" ".join(s["text"] for s in result),
                         " ".join(w["word"].strip() for w in words))

    def test_quote_after_terminal_punctuation(self):
        words = timed_words('He said "Hello." Then he left.')
        result = _sentences_from_words(words, 0, 1, 0)
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0]["text"], 'He said "Hello."')

    def test_srt_shared_cue_is_not_replayed_for_each_sentence(self):
        result = _sentences_from_srt_entries([
            {"start": 0, "end": 8, "text": "Hello. This is a complete sentence."},
            {"start": 9, "end": 11, "text": "Another sentence."},
        ], 0, 3, 0)
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0]["end"], 8)
        self.assertEqual(result[0]["text"], "Hello. This is a complete sentence.")

    def test_sentence_spanning_srt_cues_remains_whole(self):
        result = _sentences_from_srt_entries([
            {"start": 0, "end": 3, "text": "Although it was raining,"},
            {"start": 3, "end": 9, "text": "we continued walking until we reached home."},
        ], 0, 3, 0)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["end"], 9)

    def test_srt_unpunctuated_fragment_does_not_become_a_partial_sentence(self):
        result = _sentences_from_srt_entries([
            {"start": 0, "end": 3, "text": "This is an unfinished introduction"},
            {"start": 3, "end": 9, "text": "And this is its continuation."},
        ], 0, 1, 0)
        self.assertEqual(len(result), 1)

    def test_invalid_parameters_fail_instead_of_looping(self):
        with self.assertRaises(ValueError):
            _merge_and_split([{"start": 0, "end": 3, "text": "A sentence."}], 1, float("nan"))

    def test_srt_line_wrapping_preserves_word_spaces(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "test.srt"
            path.write_text("1\n00:00:01,000 --> 00:00:03,000\nHello there\nmy friend.\n", encoding="utf-8")
            self.assertEqual(_parse_srt_entries(str(path))[0]["text"], "Hello there my friend.")

    def test_padding_and_start_offset_never_cross_neighbor(self):
        result = _merge_and_split([
            {"start": 1, "end": 3, "text": "First sentence."},
            {"start": 3.2, "end": 5, "text": "Second sentence."},
        ], 0, 1, 0.5)
        self.assertAlmostEqual(result[0]["end"], 3.1)
        start, end = segment_interval(result, 1, 0.5)
        self.assertAlmostEqual(start, 3.1)
        self.assertEqual(end, 5.5)

    def test_overlap_uses_shared_boundary_not_one_sided_truncation(self):
        result = _merge_and_split([
            {"start": 0, "end": 3.2, "text": "First sentence."},
            {"start": 3, "end": 5, "text": "Second sentence."},
        ], 0, 1, 0.5)
        self.assertAlmostEqual(result[0]["speech_end"], 3.1)
        self.assertAlmostEqual(result[1]["start"], 3.1)
        self.assertAlmostEqual(segment_interval(result, 1, 0.5)[0], 3.1)

    def test_quiet_edges_recover_late_start_and_early_end(self):
        audio = np.zeros(64000, dtype=np.float32)
        audio[16000:36800] = 0.1  # speech from 1.0 to 2.3 seconds
        segments = [{"start": 1.15, "end": 2.1, "text": "A complete sentence."}]
        refine_segment_edges(segments, audio)
        self.assertLessEqual(segments[0]["start"], 1.0)
        self.assertGreaterEqual(segments[0]["end"], 2.3)

    def test_no_silence_retains_edges_and_does_not_guess(self):
        segments = [{"start": 1, "end": 2, "text": "A sentence."}]
        refine_segment_edges(segments, np.full(64000, 0.1, dtype=np.float32))
        self.assertEqual((segments[0]["start"], segments[0]["end"]), (1, 2))

    def test_old_cache_and_invalid_indices(self):
        segments = [{"start": 0, "end": 2}, {"start": 2, "end": 4}]
        self.assertEqual(segment_interval(segments, 1, 0.5), (2, 4))
        for idx in (-1, 2):
            with self.assertRaises(ValueError):
                segment_interval(segments, idx)

    def test_transcribe_decodes_once_and_preserves_word_timestamps(self):
        words = timed_words("This is a complete sentence.", start=0.5)
        model = SimpleNamespace(transcribe=lambda *args, **kwargs: (
            iter([SimpleNamespace(words=[SimpleNamespace(**w) for w in words])]), None))
        audio = np.full(80000, 0.1, dtype=np.float32)
        with patch("core.transcriber.get_model", return_value=model), \
                patch("core.transcriber.decode_audio", return_value=audio) as decode:
            result = transcribe("test.wav", max_duration=1)
        decode.assert_called_once_with("test.wav")
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["speech_start"], 0.5)


if __name__ == "__main__":
    unittest.main()