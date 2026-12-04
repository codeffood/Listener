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
    def test_long_sentence_splits_only_at_complete_clause_not_fixed_time(self):
        text = "Although the journey took much longer than expected, we finally arrived at the station safely."
        words = timed_words(text, step=1.0)
        for split in (_sentences_from_words, _sentences_from_punctuation):
            with self.subTest(split=split.__name__):
                result = split(words, 2, 5, 0)
                self.assertEqual(len(result), 2)
                self.assertEqual(' '.join(s['text'] for s in result), text)
                self.assertEqual(result[0]['text'], 'Although the journey took much longer than expected,')
                self.assertEqual(result[1]['text'], 'we finally arrived at the station safely.')
                self.assertGreater(result[0]['end'], 5)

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

    def test_missing_punctuation_dialogue_splits_at_clauses_for_dynamic_targets(self):
        text = ("today we are talking about the start of a new year so we're going to talk about some of our plans "
                "for the new year and we'll also make some new year's resolutions so this is a tradition where people "
                "make promises to themselves for the new year yeah they're difficult to keep aren't they they are "
                "but we try anyway exactly so are you excited about the new year Neil I think so 2026 can you believe it.")
        words = timed_words(text, step=30/len(text.split()))
        sizes = []
        for target in (5, 8, 12):
            result = _sentences_from_words(words, target, target, 0)
            self.assertEqual(' '.join(s['text'] for s in result), text)
            self.assertTrue(all(s['end']-s['start'] <= target*2 for s in result))
            self.assertTrue(all(s['target_duration'] == target for s in result))
            self.assertEqual([w for s in result for w in s['words']], words)
            self.assertTrue(all(not s['text'].endswith('yeah') for s in result))
            sizes.append(len(result))
        self.assertGreater(sizes[0], sizes[-1])

    def test_punctuation_variations_do_not_recreate_giant_dialogue(self):
        variants = [
            "Today we discuss the new year so we share our plans and we make promises for the year yeah they are difficult but we keep trying anyway so are you excited I think so.",
            "Today we discuss the new year. So we share our plans and we make promises for the year. Yeah they are difficult but we keep trying anyway. So are you excited? I think so.",
        ]
        for text in variants:
            words = timed_words(text, step=28/len(text.split()))
            for splitter in (_sentences_from_words, _sentences_from_punctuation):
                result = splitter(words, 5, 5, 0)
                self.assertEqual(' '.join(s['text'] for s in result), text)
                self.assertGreater(len(result), 2)
                self.assertTrue(all(s['end']-s['start'] <= 10 for s in result))

    def test_previous_women_around_boundary_remains_whole_without_safe_clause(self):
        text = ("Figures from UN Women, an organisation promoting gender equality, suggest that every day women "
                "around the world spend three hours more than men on unpaid care and domestic work.")
        words = timed_words(text, step=10/len(text.split()))
        # Even a pause cannot split subject from its attached phrase/predicate.
        at = next(i for i,w in enumerate(words) if w['word'].strip() == 'around')
        for word in words[at:]:
            word['start'] += 0.5; word['end'] += 0.5
        result = _sentences_from_words(words, 5, 5, 0)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['text'], text)
        self.assertTrue(result[0]['needs_boundary_review'])

    def test_comma_splice_splits_at_independent_subject_not_example_list(self):
        text = ("There is a very big difference between being a child who gets constantly exposed to this world of language "
                "compared with trying to learn a language a few hours a week, there is quite a bit of evidence that some "
                "explicit teaching of, for example, grammar and vocabulary is helpful.")
        words = timed_words(text, step=17/len(text.split()))
        result = _sentences_from_words(words, 5, 5, 0)
        self.assertEqual(len(result), 2)
        self.assertTrue(result[0]['text'].endswith('a week,'))
        self.assertTrue(result[1]['text'].startswith('there is'))
        self.assertIn('for example, grammar and vocabulary', result[1]['text'])

    def test_short_complete_reply_not_glued_to_oversized_turn(self):
        text = "Got you. So it would be helpful to try to mimic what children do, which is full immersion, but realistically you're not going to get to those levels."
        words = timed_words(text, step=10/len(text.split()))
        result = _sentences_from_words(words, 5, 5, 0)
        self.assertEqual(result[0]['text'], 'Got you.')
        self.assertGreater(len(result), 2)

    def test_indivisible_long_phrase_is_flagged_not_cut_by_word_ratio(self):
        text = 'The enormous train carrying passengers and luggage arrived safely at the station.'
        words = timed_words(text, step=2)
        result = _sentences_from_words(words, 5, 5, 0)
        self.assertEqual(len(result), 1)
        self.assertTrue(result[0]['needs_boundary_review'])

    def test_short_reference_does_not_override_configured_target(self):
        text = 'We finish our work. Then we go home.'
        words = timed_words(text, step=1)
        result = _sentences_from_words(words, 30, 5, 0)
        self.assertTrue(all(s['target_duration'] == 5 for s in result))

    def test_reported_once_intro_stays_with_subject_and_remaining_clause(self):
        text = ("Well, usually once Christmas and New Year are over we have the two darkest, saddest months "
                "of the year in January and February and normally I really just wish that those months go "
                "away and that we get into spring.")
        words = timed_words(text)
        for target in (5, 8, 12):
            for splitter in (_sentences_from_words, _sentences_from_punctuation):
                with self.subTest(target=target, splitter=splitter.__name__):
                    result = splitter(words, target, target, 0)
                    self.assertEqual(' '.join(s['text'] for s in result), text)
                    self.assertEqual([w for s in result for w in s['words']], words)
                    self.assertTrue(result[0]['text'].startswith('Well, usually once Christmas and New Year are over'))
                    self.assertNotIn('Well, usually once', [s['text'] for s in result])
                    self.assertTrue(all(s['segmentation_version'] == 3 for s in result))
                    # This is not a fixed 5-second slice; accept a longer complete
                    # thought instead of manufacturing an introductory fragment.
                    self.assertLessEqual(len(result), 3)

    def test_clause_introducers_remain_with_their_clauses_even_after_a_pause(self):
        cases = [
            ('once', 'Christmas and New Year are over we have the two darkest months of the year and we hope for spring.'),
            ('when', 'the summer holidays are over we return to school and we start learning new subjects.'),
            ('while', 'the children are sleeping we finish the housework and we prepare the meals for tomorrow.'),
            ('because', 'the weather is so cold we stay indoors and we enjoy reading books together.'),
            ('although', 'the weather is very cold we enjoy walking outdoors and we wear warm clothes.'),
        ]
        for introducer, rest in cases:
            text = 'Well usually ' + introducer + ' ' + rest
            words = timed_words(text)
            # A real pause after the lead-in is not permission to detach its
            # subordinate clause or emit a predicate-free "Well usually".
            for word in words[3:]:
                word['start'] += 0.6
                word['end'] += 0.6
            with self.subTest(introducer=introducer):
                result = _sentences_from_words(words, 5, 5, 0)
                self.assertEqual(' '.join(s['text'] for s in result), text)
                self.assertGreater(len(result[0]['words']), 3)
                self.assertTrue(all(not s['text'].split()[-1].strip(',.?!').lower() == introducer for s in result[:-1]))

    def test_complete_subordinate_clause_can_split_at_comma_not_after_introducer(self):
        text = ('Well, usually once Christmas and New Year are over, we have the two darkest, saddest months '
                'of the year in January and February, and normally I really just wish that those months go '
                'away and that we get into spring.')
        result = _sentences_from_words(timed_words(text), 5, 5, 0)
        self.assertEqual(' '.join(s['text'] for s in result), text)
        self.assertTrue(result[0]['text'].startswith('Well, usually once Christmas and New Year are over,'))
        self.assertLessEqual(len(result), 3)

    def test_adv_intro_without_predicate_not_cut_off_from_independent_statement(self):
        text = 'Well usually in the winter months we stay indoors and we spend time reading books together.'
        words = timed_words(text)
        result = _sentences_from_words(words, 5, 5, 0)
        self.assertEqual(' '.join(s['text'] for s in result), text)
        self.assertTrue('we stay indoors' in result[0]['text'])

    def test_incomplete_complement_and_short_response_are_not_split_as_leadins(self):
        text = 'We really want to spend some time with our family because we miss them and we enjoy their company.'
        result = _sentences_from_words(timed_words(text), 5, 5, 0)
        self.assertEqual(' '.join(s['text'] for s in result), text)
        for segment in result[:-1]:
            self.assertNotIn(segment['text'].lower(), ['we really want', 'we really want to'])
        short = 'Well usually once'
        result = _sentences_from_words(timed_words(short), 5, 5, 0)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['text'], short)


if __name__ == "__main__":
    unittest.main()