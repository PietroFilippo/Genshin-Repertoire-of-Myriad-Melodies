# pc_client/macro_runs.py
"""How often each macro worked: the "worked" / "failed" tally.

A tally belongs to a macro's *contents*, not to its slot number or name.
Re-tuning a slot therefore starts a fresh count (the old one described a
different macro), and putting an earlier version back brings its count
back with it. Renaming or moving a macro keeps its count.
"""
import hashlib
import json
import threading
import time
from pathlib import Path

from macro_engine import atomic_write_json

GOOD = 'good'
BAD = 'bad'
RESULTS = (GOOD, BAD)

FILE_NAME = 'run_tally.json'
# Oldest-updated entries are dropped past this, so years of tuning can't
# grow the file without bound.
MAX_MACROS = 400


def macro_key(events):
    """Identity of a macro's contents ('' for an empty one).

    Times are rounded to 1 ms (the resolution every backend plays at), so
    a save / load round trip or an editor save without changes keeps the
    key. `double` plays as `down`, so it counts as one."""
    parts = []
    for ev in events or ():
        try:
            ms = int(round(float(ev.get('time', 0.0)) * 1000))
        except (TypeError, ValueError):
            ms = 0
        etype = str(ev.get('event_type') or '')
        parts.append(f"{ms}|{ev.get('device') or 'keyboard'}|"
                     f"{str(ev.get('key') or '').lower()}|"
                     f"{'down' if etype == 'double' else etype}")
    if not parts:
        return ''
    return hashlib.sha1('\n'.join(parts).encode('utf-8')).hexdigest()[:16]


class RunTally:
    """Persistent {macro key: worked / failed counts}. Thread-safe."""

    def __init__(self, path):
        self._path = Path(path)
        self._lock = threading.Lock()
        self._macros = None             # loaded on first use

    def _load_locked(self):
        if self._macros is not None:
            return
        self._macros = {}
        try:
            data = json.loads(self._path.read_text(encoding='utf-8'))
            entries = data.get('macros', {})
            for key, item in entries.items():
                good = max(0, int(item.get('good') or 0))
                bad = max(0, int(item.get('bad') or 0))
                self._macros[str(key)] = {
                    'good': good, 'bad': bad,
                    'name': str(item.get('name') or ''),
                    'updated': float(item.get('updated') or 0.0),
                }
        except FileNotFoundError:
            pass
        except Exception as e:
            # Never lose the counts of a file we can't read: set it aside.
            aside = self._path.with_suffix('.unreadable.json')
            print(f"[macro] run counts unreadable ({e}) - starting over, "
                  f"old file kept as {aside.name}")
            self._macros = {}
            try:
                self._path.replace(aside)
            except OSError:
                pass

    def _save_locked(self):
        if len(self._macros) > MAX_MACROS:
            newest = sorted(self._macros.items(),
                            key=lambda kv: kv[1]['updated'], reverse=True)
            self._macros = dict(newest[:MAX_MACROS])
        try:
            atomic_write_json(self._path,
                              {'version': 1, 'macros': self._macros},
                              indent=1)
        except Exception as e:
            print(f"[macro] couldn't save the run counts: {e}")

    def counts(self, key):
        """(worked, failed) for a macro key."""
        with self._lock:
            self._load_locked()
            item = self._macros.get(key)
            return (item['good'], item['bad']) if item else (0, 0)

    def move(self, key, old, new, name=''):
        """Change one run's result: `old` / `new` are GOOD, BAD or ''."""
        if not key or old == new:
            return self.counts(key)
        with self._lock:
            self._load_locked()
            item = self._macros.setdefault(
                key, {'good': 0, 'bad': 0, 'name': '', 'updated': 0.0})
            if old in RESULTS:
                item[old] = max(0, item[old] - 1)
            if new in RESULTS:
                item[new] += 1
            if name:
                item['name'] = str(name)
            item['updated'] = time.time()
            if not item['good'] and not item['bad']:
                del self._macros[key]
            self._save_locked()
            return item['good'], item['bad']

    def reset(self, key):
        with self._lock:
            self._load_locked()
            if self._macros.pop(key, None) is not None:
                self._save_locked()
