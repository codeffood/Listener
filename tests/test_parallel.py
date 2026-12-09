import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from core.execution import DEFAULTS,save_config,effective_workers,ResourcePool
from core.jobs import JobQueue,JobDeferred
from api.jobs import admit_job


class ParallelTests(unittest.TestCase):
    def test_switch_defaults_off_legacy_workers_and_explicit_enable(self):
        with tempfile.TemporaryDirectory() as t,patch('core.execution.CONFIG_PATH',Path(t)/'execution.json'):
            self.assertEqual(effective_workers(),1)
            save_config({**DEFAULTS,'workers':4});self.assertEqual(effective_workers(),1)
            save_config({**DEFAULTS,'workers':4,'parallel_enabled':True});self.assertEqual(effective_workers(),4)

    def test_busy_jobs_remain_queued_without_claiming_and_remote_poll_is_independent(self):
        with tempfile.TemporaryDirectory() as t,patch('core.execution.CONFIG_PATH',Path(t)/'execution.json'):
            save_config({**DEFAULTS,'workers':4,'parallel_enabled':False})
            pool=ResourcePool();entered=threading.Event();release=threading.Event();calls=[]
            def runner(item,options,progress):
                calls.append(item['name'])
                if item['name']=='first':entered.set();release.wait(5)
                if item['name']=='remote':raise JobDeferred('remote waiting')
                return 1
            with patch('api.jobs.compute_pool',pool):
                q=JobQueue(Path(t)/'q.sqlite3',runner,workers=lambda:4,admission=admit_job,release=pool.release)
                try:
                    q.submit([{'type':'local','name':'first'},{'type':'local','name':'second'}],{'execution':{'mode':'local'}})
                    self.assertTrue(entered.wait(3))
                    q.submit([{'type':'local','name':'remote'}],{'execution':{'mode':'remote'}})
                    for _ in range(100):
                        if q.report()['counts']['remote_wait']:break
                        time.sleep(.02)
                    self.assertIn('remote',calls);self.assertNotIn('second',calls)
                    row=q.get(q.latest({'type':'local','name':'second'})['id'])
                    self.assertEqual(row['status'],'queued');self.assertIsNone(row['started']);self.assertEqual(row['stage'],'等待处理')
                    self.assertEqual(pool.active,1)
                    release.set()
                    for _ in range(100):
                        if 'second' in calls:break
                        time.sleep(.02)
                    self.assertIn('second',calls)
                finally:release.set();q.stop()

    def test_enabled_reservation_allows_two_and_releases_even_when_runner_fails(self):
        with tempfile.TemporaryDirectory() as t,patch('core.execution.CONFIG_PATH',Path(t)/'execution.json'):
            save_config({**DEFAULTS,'workers':2,'parallel_enabled':True})
            pool=ResourcePool();entered=threading.Event();release=threading.Event();calls=[]
            def run(item,options,progress):
                self.assertTrue(progress.resource_reserved);calls.append(item['name'])
                if len(calls)==2:entered.set()
                release.wait(4);raise ValueError('test failure')
            with patch('api.jobs.compute_pool',pool):
                q=JobQueue(Path(t)/'q.sqlite3',run,workers=lambda:4,admission=admit_job,release=pool.release)
                try:
                    q.submit([{'type':'local','name':'a'},{'type':'compute','request_id':'b','name':'b'}],{'execution':{'mode':'local'}})
                    self.assertTrue(entered.wait(3));self.assertEqual(pool.active,2);release.set()
                    for _ in range(100):
                        if q.report()['counts']['error']==2:break
                        time.sleep(.02)
                    self.assertEqual(pool.active,0)
                finally:release.set();q.stop()


if __name__=='__main__':unittest.main()