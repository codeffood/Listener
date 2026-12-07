import copy
import unittest

from core.ai_presentation import presentation
from core.ai_review import prepare, build_candidate
from test_ai_review import sample


class PresentationTests(unittest.TestCase):
    def record(self, ranges=None, warnings=None):
        before = sample()
        payload, _ = prepare(before, 5)
        candidate = build_candidate(before, payload, ranges or payload['current_segments'], .15)
        return {'before': before, 'candidate': candidate, 'target_duration': 5, 'warnings': warnings or []}

    def test_changed_boundary_has_exact_corresponding_old_and_new_numbers(self):
        # Old: '...know what' / 'it feels like, but ...'. AI moves the cut to but.
        record = self.record([{'start_unit_id': 0, 'end_unit_id': 7}, {'start_unit_id': 8, 'end_unit_id': 14}])
        view = presentation(record)
        self.assertEqual(len(view['rows']), 1)
        row = view['rows'][0]
        self.assertEqual(row['kind'], 'resegment')
        self.assertEqual([s['number'] for s in row['before']], [1, 2])
        self.assertEqual([s['number'] for s in row['candidate']], [1, 2])
        self.assertIn('what it feels like', row['candidate'][0]['text'])
        self.assertEqual(row['removed_boundaries'][0]['left_number'], 1)
        self.assertTrue(row['removed_boundaries'][0]['left_text'].endswith('what'))
        self.assertTrue(row['removed_boundaries'][0]['right_text'].startswith('it'))
        self.assertTrue(row['added_boundaries'][0]['right_text'].startswith('but'))
        self.assertEqual(view['counts']['resegment'], 1)

    def test_merge_split_and_unchanged_are_classified_without_changing_record(self):
        for ranges, kind, count in [
            ([{'start_unit_id': 0, 'end_unit_id': 14}], 'merge', 1),
            ([{'start_unit_id': 0, 'end_unit_id': 1}, {'start_unit_id': 2, 'end_unit_id': 4},
              {'start_unit_id': 5, 'end_unit_id': 14}], 'split', 1),
            (None, 'unchanged', 2)]:
            with self.subTest(kind=kind):
                record = self.record(ranges); original = copy.deepcopy(record)
                view = presentation(record)
                self.assertEqual(view['counts'][kind], count)
                self.assertEqual(record, original)

    def test_warning_maps_word_time_original_and_candidate_and_context(self):
        record = self.record([{'start_unit_id': 0, 'end_unit_id': 14}],
                             [{'start_unit_id': 4, 'end_unit_id': 5, 'reason': 'Possible repetition'}])
        warning = presentation(record)['warnings'][0]
        self.assertEqual(warning['original_numbers'], [1, 2])
        self.assertEqual(warning['candidate_numbers'], [1])
        self.assertEqual(warning['row_id'], 0)
        self.assertEqual(warning['start'], 2)
        self.assertEqual(warning['end'], 3)
        self.assertEqual(warning['phrase'], 'what it')
        # Context is actual transcript, not an LLM paraphrase.
        self.assertEqual(warning['context'], ' '.join(s['text'] for s in record['before']))

    def test_atomic_and_manually_edited_text_is_not_remapped_to_old_words(self):
        before = [{'text': 'Corrected text.', 'start': 0, 'end': 3, 'text_edited': True},
                  {'text': 'Old cue.', 'start': 3, 'end': 5}]
        record = {'before': before, 'candidate': copy.deepcopy(before), 'target_duration': 5,
                  'warnings': [{'start_unit_id': 0, 'end_unit_id': 0, 'reason': 'Check text'}]}
        view = presentation(record)
        self.assertEqual(view['rows'][0]['before'][0]['text'], 'Corrected text.')
        self.assertEqual(view['warnings'][0]['phrase'], 'Corrected text.')

    def test_invalid_saved_mapping_is_refused_not_guessed(self):
        for change in ('rewrite', 'missing', 'repeated'):
            record = self.record()
            if change == 'rewrite': record['candidate'][0]['text'] = 'Different words.'
            elif change == 'missing': record['candidate'].pop()
            else: record['candidate'].append(copy.deepcopy(record['candidate'][0]))
            with self.subTest(change=change), self.assertRaises(ValueError): presentation(record)


if __name__ == '__main__':
    unittest.main()