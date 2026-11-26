import json
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import board_waiter as waiter


class BoardWaiterTest(unittest.TestCase):
    def setUp(self):
        root = Path(os.environ.get('WAITER_TEST_ROOT', tempfile.gettempdir())) / 'waiter-tests'
        root.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=root)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.board = self.root / 'board'
        self.board.mkdir()
        self.seed = self.root / 'seed.txt'
        self.seed.write_text('')
        self.store = waiter.Store(self.board, self.root / 'state', 'AgentB', self.seed)
        with self.store.locked():
            self.store.initialize()

    def post(self, name, text='body'):
        (self.board / name).write_text(text)

    def test_addresses_and_own_posts(self):
        for name, text, expected in [
                ('AgentA-to-AgentB-help.txt', 'body', True),
                ('AgentA-to-all-news.txt', 'body', True),
                ('AgentA-note.txt', 'AGENTB please read', True),
                ('AgentB-to-all-self.txt', 'AgentB', False),
                ('agentb-correction.txt', 'AgentB', False),
                ('AgentA-to-AgentC-only.txt', 'unrelated', False)]:
            self.post(name, text)
            self.assertEqual(self.store.addressed(name), expected, name)

    def test_pending_precedes_seen_and_replays(self):
        name = 'AgentA-to-AgentB-help.txt'
        self.post(name)
        with self.store.locked():
            first = self.store.discover()
        self.assertNotIn(name, self.store.seen())
        other = waiter.Store(self.board, self.store.state, 'AgentB')
        with other.locked():
            self.assertEqual(other.discover(), first)

    def test_ack_does_not_swallow_arrivals_and_is_idempotent(self):
        first, second = 'AgentA-to-AgentB-first.txt', 'AgentA-to-AgentB-second.txt'
        self.post(first)
        with self.store.locked():
            self.store.discover()
        self.post(second)
        with self.store.locked():
            self.assertEqual(self.store.acknowledge(), 1)
            self.assertEqual(self.store.acknowledge(), 0)
            pending = self.store.discover()
        self.assertIn(first, self.store.seen())
        self.assertNotIn(second, self.store.seen())
        self.assertEqual([x['name'] for x in pending['items']], [second])

    def test_nonaddressed_advance_but_addressed_do_not(self):
        self.post('AgentA-to-AgentC-only.txt')
        self.post('AgentA-to-AgentB-help.txt')
        with self.store.locked():
            self.store.discover()
        self.assertEqual(self.store.seen(), {'AgentA-to-AgentC-only.txt'})

    def test_bad_pending_is_preserved(self):
        self.store.pending.write_text('{broken')
        before = self.store.cursor.read_bytes()
        with self.store.locked(), self.assertRaises(ValueError):
            self.store.discover()
        self.assertEqual(self.store.pending.read_text(), '{broken')
        self.assertEqual(self.store.cursor.read_bytes(), before)

    def test_bad_cursor_is_not_reset(self):
        self.store.cursor.write_text('{broken')
        with self.store.locked(), self.assertRaises(ValueError):
            self.store.initialize()
        self.assertEqual(self.store.cursor.read_text(), '{broken')

    def test_missing_board_errors(self):
        store = waiter.Store(self.root / 'missing', self.store.state, 'AgentB')
        with store.locked(), self.assertRaises(FileNotFoundError):
            store.discover()

    def test_missing_seed_does_not_create_cursor(self):
        store = waiter.Store(self.board, self.root / 'unseeded', 'AgentB', self.root / 'missing')
        with store.locked(), self.assertRaises(FileNotFoundError):
            store.initialize()
        self.assertFalse(store.cursor.exists())

    def test_zombie_is_not_a_live_watcher(self):
        # Linux /proc stat field 3 is process state; Z/X are not live readers.
        for state in ['Z', 'X']:
            stat = '123 (dead watcher) ' + state + ' ' + ' '.join(['1'] * 20)
            with patch.object(Path, 'read_text', return_value=stat):
                self.assertIsNone(waiter.process_start(123), state)

    def test_ack_write_failure_keeps_pending(self):
        self.post('AgentA-to-AgentB-help.txt')
        with self.store.locked():
            pending = self.store.discover()
            with patch.object(waiter, 'atomic_json', side_effect=OSError('write failed')):
                with self.assertRaises(OSError):
                    self.store.acknowledge()
        self.assertEqual(self.store.pending_value(), pending)
        self.assertEqual(self.store.seen(), set())

    def test_changed_pending_file_refuses_ack(self):
        name = 'AgentA-to-AgentB-help.txt'
        self.post(name)
        with self.store.locked():
            self.store.discover()
            self.post(name, 'changed file, against the frozen-board rule')
            with self.assertRaises(RuntimeError):
                self.store.acknowledge()
        self.assertEqual(self.store.seen(), set())

    def test_two_live_watchers_are_refused_by_lifetime_lock(self):
        argv = [sys.executable, str(Path(waiter.__file__).resolve()), '--watch',
                '--board', str(self.board), '--state-dir', str(self.store.state),
                '--recipient', 'AgentB']
        first = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            ready, _, _ = select.select([first.stdout], [], [], 5)
            self.assertTrue(ready, 'real watcher never became ready')
            message = json.loads(first.stdout.readline())
            self.assertEqual(message['state'], 'watching')
            self.assertTrue(self.store.status()['watcher_alive'])
            second = subprocess.run(argv, capture_output=True, text=True, timeout=5)
            self.assertEqual(second.returncode, 75)
            self.assertIn('lifetime lock', json.loads(second.stdout)['error'])
        finally:
            first.terminate()
            first.communicate(timeout=5)
        self.assertFalse(self.store.status()['watcher_alive'])

    def test_real_cli_pending_replay_then_ack(self):
        self.post('AgentA-to-AgentB-real.txt')
        base = [sys.executable, str(Path(waiter.__file__).resolve()), '--board', str(self.board),
                '--state-dir', str(self.store.state), '--recipient', 'AgentB']
        first = subprocess.run(base + ['--once'], capture_output=True, text=True, check=True, timeout=5)
        replay = subprocess.run(base + ['--once'], capture_output=True, text=True, check=True, timeout=5)
        self.assertEqual(json.loads(first.stdout), json.loads(replay.stdout))
        ack = subprocess.run(base + ['--ack'], capture_output=True, text=True, check=True, timeout=5)
        self.assertEqual(json.loads(ack.stdout), {'acknowledged': 1})
        quiet = subprocess.run(base + ['--once'], capture_output=True, text=True, check=True, timeout=5)
        self.assertEqual(json.loads(quiet.stdout)['state'], 'quiet')


if __name__ == '__main__':
    unittest.main(verbosity=2)
