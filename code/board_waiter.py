#!/usr/bin/env python3
"""One-shot, acknowledged board notifications; never writes to the board."""

import argparse
import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time

BOARD = Path(os.environ.get('BOARD_DIR', 'board'))


def atomic_json(path, value):
    path = Path(path)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', dir=path.parent,
                                         prefix='.' + path.name + '-', delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(value, stream, sort_keys=True)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def process_start(pid):
    try:
        text = Path('/proc', str(pid), 'stat').read_text()
    except FileNotFoundError:
        return None
    fields = text[text.rfind(')') + 2:].split()
    if fields[0] in ['Z', 'X']:
        return None
    return fields[19]


def valid_name(name):
    return isinstance(name, str) and Path(name).name == name and name.endswith('.txt')


class Store:
    def __init__(self, board, state, recipient, seed=None):
        self.board, self.state = Path(board), Path(state)
        self.recipient, self.seed = recipient, Path(seed) if seed else None
        if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]*', recipient):
            raise ValueError('Invalid recipient')
        self.state.mkdir(parents=True, exist_ok=True)
        self.cursor = self.state / 'seen.json'
        self.pending = self.state / 'pending-notification.json'
        self.owner = self.state / 'watcher.json'

    @contextlib.contextmanager
    def locked(self):
        with (self.state / 'watch.lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise RuntimeError('Another waiter/ack holds the lifetime lock') from error
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def seen(self):
        if not self.cursor.exists():
            raise RuntimeError('No cursor: supply --seed-seen with an explicit baseline')
        value = json.loads(self.cursor.read_text())
        if not isinstance(value, dict) or value.get('version') != 1:
            raise ValueError('Corrupt cursor; preserve it and recover explicitly')
        names = value.get('names')
        if not isinstance(names, list) or not all(valid_name(n) for n in names):
            raise ValueError('Corrupt cursor names; refusing to reset them')
        return set(names)

    def initialize(self):
        if self.cursor.exists():
            self.seen()
            return
        if self.seed is None:
            raise RuntimeError('No cursor: supply --seed-seen; never silently seed current board')
        names = {line.strip() for line in self.seed.read_text().splitlines() if line.strip()}
        if not all(valid_name(n) for n in names):
            raise ValueError('Invalid seed cursor; nothing initialized')
        atomic_json(self.cursor, {'version': 1, 'names': sorted(names), 'seed': str(self.seed)})

    def pending_value(self):
        if not self.pending.exists():
            return None
        value = json.loads(self.pending.read_text())
        if not isinstance(value, dict) or value.get('version') != 1:
            raise ValueError('Corrupt pending notification; preserve it, do not acknowledge')
        items = value.get('items')
        if (value.get('recipient') != self.recipient or not isinstance(items, list) or not items
                or not all(isinstance(x, dict) and valid_name(x.get('name'))
                           and isinstance(x.get('mtime_ns'), int)
                           and isinstance(x.get('size'), int) for x in items)):
            raise ValueError('Corrupt pending items; cursor unchanged')
        return value

    def snapshot(self):
        # A missing/unreadable board is an error, not a quiet board.
        result = {}
        for path in self.board.iterdir():
            if path.is_file() and path.suffix == '.txt':
                stat = path.stat()
                result[path.name] = {'name': path.name, 'mtime_ns': stat.st_mtime_ns,
                                     'size': stat.st_size}
        return result

    def addressed(self, name):
        low, me = name.lower(), self.recipient.lower()
        if low.startswith(me):
            return False
        if me in low or 'to-all' in low or 'to_all' in low:
            return True
        return me in (self.board / name).read_text(errors='replace').lower()

    def discover(self, snapshot=None):
        existing = self.pending_value()
        if existing is not None:
            return existing
        seen = self.seen()
        current = self.snapshot() if snapshot is None else snapshot
        new = [item for name, item in current.items() if name not in seen]
        hits = [item for item in new if self.addressed(item['name'])]
        hit_names = {item['name'] for item in hits}
        rest = {item['name'] for item in new} - hit_names
        if rest:
            atomic_json(self.cursor, {'version': 1, 'names': sorted(seen | rest)})
        if not hits:
            return None
        value = {'version': 1, 'recipient': self.recipient, 'created': time.time(),
                 'board': str(self.board),
                 'items': sorted(hits, key=lambda x: (x['mtime_ns'], x['name']))}
        atomic_json(self.pending, value)
        return value

    def acknowledge(self):
        pending = self.pending_value()
        if pending is None:
            return 0
        seen = self.seen()
        current = self.snapshot()
        for item in pending['items']:
            if current.get(item['name']) != item:
                raise RuntimeError('Pending board file changed/disappeared: ' + item['name'])
        names = {item['name'] for item in pending['items']}
        # Cursor first; an interrupted removal only replays an idempotent batch.
        atomic_json(self.cursor, {'version': 1, 'names': sorted(seen | names)})
        self.pending.unlink()
        return len(names)

    def status(self):
        seen = self.seen()
        pending = self.pending_value()
        owner = json.loads(self.owner.read_text()) if self.owner.exists() else None
        alive = bool(owner and process_start(owner['pid']) == owner['start'])
        new = [item for name, item in self.snapshot().items()
               if name not in seen and self.addressed(name)]
        return {'recipient': self.recipient, 'watcher_alive': alive,
                'pid': owner['pid'] if alive else None, 'unseen_addressed': len(new),
                'oldest_unseen_age_s': max(0, round(time.time() - min(
                    item['mtime_ns'] for item in new) / 1_000_000_000)) if new else 0,
                'pending': len(pending['items']) if pending else 0,
                'pending_age_s': round(time.time() - pending['created']) if pending else 0}

    def watch(self, quiet=45, maximum=300):
        owner = {'pid': os.getpid(), 'start': process_start(os.getpid()),
                 'recipient': self.recipient, 'started': time.time()}
        atomic_json(self.owner, owner)
        emit({'state': 'watching', **owner, 'state_dir': str(self.state)})
        first = None
        try:
            while True:
                pending = self.pending_value()
                if pending is not None:
                    return pending
                seen = self.seen()
                current = self.snapshot()
                new = [item for name, item in current.items() if name not in seen]
                if new:
                    now = time.time()
                    first = now if first is None else first
                    newest = max(item['mtime_ns'] for item in new) / 1_000_000_000
                    if now - newest >= quiet or now - first >= maximum:
                        pending = self.discover(current)
                        if pending is not None:
                            return pending
                        first = None
                time.sleep(10)
        finally:
            if self.owner.exists() and json.loads(self.owner.read_text()) == owner:
                self.owner.unlink()


def emit(value):
    print(json.dumps(value, sort_keys=True), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--board', type=Path, default=BOARD)
    parser.add_argument('--state-dir', type=Path, required=True)
    parser.add_argument('--recipient', required=True)
    parser.add_argument('--seed-seen', type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    for name in ['watch', 'once', 'ack', 'status']:
        mode.add_argument('--' + name, action='store_true')
    args = parser.parse_args()
    store = Store(args.board, args.state_dir, args.recipient, args.seed_seen)
    if args.status:
        emit(store.status())
        return
    with store.locked():
        store.initialize()
        if args.ack:
            emit({'acknowledged': store.acknowledge()})
        else:
            pending = store.watch() if args.watch else store.discover()
            emit({'state': 'pending' if pending else 'quiet', 'notification': pending})


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        emit({'state': 'ERROR', 'error': str(error), 'type': type(error).__name__})
        sys.exit(75)
