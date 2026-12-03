import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from main import app


class ListeningPlanTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'listening-plan.json'
        patcher = patch('api.listening.PLAN_PATH', self.path)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = TestClient(app)

    def test_defaults_do_not_write_runtime_data(self):
        response = self.client.get('/api/listening/plan')
        self.assertEqual(response.status_code, 200)
        plan = response.json()
        self.assertEqual([r['mode'] for r in plan['rounds']], ['blind', 'cloze', 'full'])
        self.assertEqual(plan['rounds'][0], {'mode': 'blind', 'speed': 0.8, 'repeats': 3})
        self.assertFalse(self.path.exists())

    def test_page_versions_all_frontend_assets_to_avoid_stale_mobile_layout(self):
        response = self.client.get('/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['cache-control'], 'no-cache')
        for name in ('style.css', 'library-ui.js', 'normal-progress.js', 'intensive.js', 'player.js'):
            self.assertIn('/static/' + name + '?v=', response.text)

    def test_save_persists_only_the_plan(self):
        other = self.path.parent / 'settings.json'
        other.write_text('{"nas_list":[{"password":"must-not-change"}]}')
        original = other.read_bytes()
        plan = {'rounds': [{'mode': 'cloze', 'speed': 1.2, 'repeats': 2}],
                'auto_next': False, 'difficulty': 'hard', 'sentence_pause': 2.5}
        self.assertEqual(self.client.put('/api/listening/plan', json=plan).status_code, 200)
        self.assertEqual(self.client.get('/api/listening/plan').json(), plan)
        self.assertEqual(json.loads(self.path.read_text()), plan)
        self.assertEqual(other.read_bytes(), original)
        self.assertFalse(list(self.path.parent.glob('.metadata-*')))

    def test_invalid_rounds_modes_rates_and_pauses_are_rejected(self):
        default = self.client.get('/api/listening/plan').json()
        invalids = [
            {**default, 'rounds': []},
            {**default, 'rounds': default['rounds'] * 4},
            {**default, 'rounds': [{'mode': 'translation', 'speed': 1, 'repeats': 1}]},
            {**default, 'rounds': [{'mode': 'blind', 'speed': 0.1, 'repeats': 1}]},
            {**default, 'rounds': [{'mode': 'blind', 'speed': 2.1, 'repeats': 1}]},
            {**default, 'rounds': [{'mode': 'blind', 'speed': 1, 'repeats': 0}]},
            {**default, 'sentence_pause': -1},
            {**default, 'difficulty': 'invalid'},
        ]
        for value in invalids:
            with self.subTest(value=value):
                self.assertEqual(self.client.put('/api/listening/plan', json=value).status_code, 422)
        self.assertFalse(self.path.exists())

    def test_all_blank_difficulty_persists_without_changing_default(self):
        plan = self.client.get('/api/listening/plan').json()
        self.assertEqual(plan['difficulty'], 'medium')
        plan['difficulty'] = 'all'
        response = self.client.put('/api/listening/plan', json=plan)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.get('/api/listening/plan').json()['difficulty'], 'all')
        self.assertEqual(json.loads(self.path.read_text())['difficulty'], 'all')


if __name__ == '__main__':
    unittest.main()