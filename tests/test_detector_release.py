"""NoteDetector lane state machine: press / release hysteresis, failed
pixel reads, stop-time stats and the opt-in per-poll trace.

The key loop runs synchronously on the test thread against a scripted
sequence of polls and a fake clock (each sleep advances it by the poll
delay), so every test is deterministic and fast.
"""
import contextlib
import io
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'pc_client'))

import detector  # noqa: E402

DARK = 0x000000           # blue 0   -> note covering the sample
BRIGHT = 0xFF0000         # blue 255 -> background visible
BAD = None                # GetPixel failure (CLR_INVALID)
D4 = (DARK,) * 4
B4 = (BRIGHT,) * 4
UNFOCUSED = 'unfocused'   # a poll where another app is in front
HIT_Y = 100
CX = 10


def lone(i=0):
    """One bright sample (index i), the rest dark."""
    return tuple(BRIGHT if j == i else DARK for j in range(4))


class FakeClock:
    def __init__(self, step):
        self.t = 1000.0
        self.step = step

    def perf_counter(self):
        return self.t

    def time(self):
        return self.t

    def sleep(self, secs):
        self.t += secs

    def strftime(self, fmt):
        return '20261202_000000'


class FakeInput:
    def __init__(self):
        self.calls = []

    def key_down(self, key):
        self.calls.append(('down', key))

    def key_up(self, key):
        self.calls.append(('up', key))


def run_lane(polls, release_min_bright=2, lone_s=0.030, trace=False,
             min_press=0.0):
    """Run one lane over `polls` (each a 4-tuple of colours / None).
    Returns (detector, controller, poll index of every edge)."""
    det = detector.NoteDetector(1, [CX] * 6, HIT_Y, FakeInput(), pid=1)
    det.release_min_bright = release_min_bright
    det.single_bright_release_s = lone_s
    det.min_press_s = min_press
    det._game_focused = True
    if trace:
        det._trace = {k: detector.collections.deque() for k in detector.KEYS}
    clock = FakeClock(det.poll_delay)
    state = {'i': -1}
    ys = [HIT_Y + dy for dy in det.y_offsets]
    edges = []

    # The poll index advances on every sleep (one sleep per poll), so
    # unfocused polls — which never call GetDC — still move the script.
    def sleep(secs):
        clock.t += secs
        state['i'] += 1
        if state['i'] >= len(polls):
            det._stop.set()
            return
        det._game_focused = polls[state['i']] != UNFOCUSED

    clock.sleep = sleep

    def get_dc(hwnd):
        return 1

    def get_pixel(hdc, x, y):
        i = min(state['i'], len(polls) - 1)
        c = polls[i][ys.index(y)]
        return detector.CLR_INVALID if c is None else c

    user32 = mock.MagicMock()
    user32.GetDC.side_effect = get_dc
    gdi32 = mock.MagicMock()
    gdi32.GetPixel.side_effect = get_pixel
    ctrl = det.controller
    orig_down, orig_up = ctrl.key_down, ctrl.key_up
    ctrl.key_down = lambda k: (edges.append(('down', state['i'])),
                               orig_down(k))
    ctrl.key_up = lambda k: (edges.append(('up', state['i'])), orig_up(k))
    with mock.patch.object(detector, '_user32', user32), \
            mock.patch.object(detector, '_gdi32', gdi32), \
            mock.patch.object(detector, 'time', clock):
        det._t0 = clock.t
        det._key_loop('a', CX)
    return det, ctrl, edges


class ReleaseHysteresis(unittest.TestCase):

    def test_tap_press_and_release(self):
        _, _, edges = run_lane([B4, D4, D4, B4, B4])
        self.assertEqual(edges, [('down', 1), ('up', 3)])

    def test_two_bright_samples_release_immediately(self):
        _, _, edges = run_lane([D4] * 3 + [(BRIGHT, BRIGHT, DARK, DARK)]
                               + [B4])
        self.assertEqual(edges, [('down', 0), ('up', 3)])

    def test_single_poll_glint_does_not_break_a_hold(self):
        polls = [D4] * 10 + [lone(2)] + [D4] * 10 + [B4]
        det, _, edges = run_lane(polls)
        self.assertEqual(edges, [('down', 0), ('up', 21)])
        self.assertEqual(det._stats['a'].glints, 1)

    def test_glint_shorter_than_lone_window_is_ignored(self):
        # 5 polls x 5 ms = 20 ms < 30 ms
        polls = [D4] * 5 + [lone(1)] * 5 + [D4] * 5 + [B4]
        _, _, edges = run_lane(polls)
        self.assertEqual(edges, [('down', 0), ('up', 15)])

    def test_persistent_lone_bright_sample_releases(self):
        polls = [D4] * 3 + [lone(3)] * 20
        _, _, edges = run_lane(polls)
        self.assertEqual(edges[0], ('down', 0))
        # lone run starts at poll 3; >= 30 ms later at 5 ms per poll
        self.assertEqual(edges[1], ('up', 9))

    def test_legacy_any_bright_rule(self):
        polls = [D4] * 3 + [lone(0)] + [D4] * 3
        _, _, edges = run_lane(polls, release_min_bright=1)
        self.assertEqual(edges[:3], [('down', 0), ('up', 3), ('down', 4)])

    def test_consecutive_holds_with_a_real_gap(self):
        # tail passes: the upper pair lights first, then the full gap
        polls = ([D4] * 8 + [(BRIGHT, BRIGHT, DARK, DARK), B4]
                 + [D4] * 8 + [B4])
        _, _, edges = run_lane(polls)
        self.assertEqual(edges, [('down', 0), ('up', 8),
                                 ('down', 10), ('up', 18)])


    def test_glint_hopping_between_offsets_does_not_release(self):
        polls = [D4] * 2 + [lone(0), lone(1), lone(2), lone(3)] * 3 + [D4]
        det, _, edges = run_lane(polls)
        self.assertEqual(edges, [('down', 0), ('up', 15)])   # stop sweep
        self.assertGreaterEqual(det._stats['a'].glints, 11)

    def test_focus_loss_resets_the_lone_timer(self):
        # A lone run starts, focus is lost (release), focus returns and a
        # new hold starts: its first lone sample must not inherit the
        # old run's elapsed time.
        polls = ([D4] * 2 + [lone(1)] * 3 + [UNFOCUSED] * 10
                 + [D4] + [lone(1)] + [D4] * 3)
        _, _, edges = run_lane(polls)
        self.assertEqual(edges, [('down', 0), ('up', 5), ('down', 15),
                                 ('up', 20)])                 # stop sweep


class MinimumPress(unittest.TestCase):

    def test_one_frame_note_is_held_to_the_minimum(self):
        det, ctrl, edges = run_lane([B4, D4, (BRIGHT, BRIGHT, DARK, DARK),
                                     B4, B4, B4, B4], min_press=0.020)
        # Pressed at poll 1, release decided at poll 2 (5 ms later), then
        # the lane sleeps the remaining 15 ms before key_up (the fake
        # clock's sleep moves the script on by one poll).
        self.assertEqual(edges[0], ('down', 1))
        self.assertEqual(edges[1], ('up', 3))
        self.assertEqual(det._stats['a'].stretched, 1)

    def test_long_press_is_not_delayed(self):
        det, _, edges = run_lane([D4] * 8 + [B4, B4], min_press=0.020)
        self.assertEqual(edges, [('down', 0), ('up', 8)])
        self.assertEqual(det._stats['a'].stretched, 0)

    def test_focus_loss_is_never_delayed(self):
        _, _, edges = run_lane([D4, UNFOCUSED, UNFOCUSED], min_press=0.020)
        self.assertEqual(edges, [('down', 0), ('up', 1)])


class FailedPixelReads(unittest.TestCase):

    def test_partial_failed_reads_never_release_a_confirmed_hold(self):
        polls = [D4] + [(DARK, BAD, DARK, DARK)] * 40 + [B4]
        _, _, edges = run_lane(polls)
        self.assertEqual(edges, [('down', 0), ('up', 41)])

    def test_failed_read_never_presses(self):
        _, _, edges = run_lane([(DARK, BAD, DARK, DARK)] * 5)
        self.assertEqual(edges, [])

    def test_failed_reads_do_not_end_a_hold(self):
        polls = [D4] * 3 + [(BAD,) * 4] * 5 + [D4] * 3 + [B4]
        det, _, edges = run_lane(polls)
        self.assertEqual(edges, [('down', 0), ('up', 11)])
        self.assertEqual(det._stats['a'].invalid, 20)

    def test_persistently_unreadable_lane_releases(self):
        polls = [D4] + [(BAD,) * 4] * 40
        _, _, edges = run_lane(polls)
        self.assertEqual(edges[0], ('down', 0))
        # invalid run starts at poll 1; >= 100 ms later
        self.assertEqual(edges[1], ('up', 21))

    def test_stop_while_held_releases(self):
        _, ctrl, _ = run_lane([D4] * 5)
        self.assertEqual(ctrl.calls, [('down', 'a'), ('up', 'a')])


class StatsAndTrace(unittest.TestCase):

    def test_edges_are_queued_not_printed_on_the_hot_path(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            det, _, _ = run_lane([D4, D4, B4])
        self.assertEqual(out.getvalue(), '')
        self.assertEqual([e[2] for e in det._edges], ['DOWN', 'UP'])
        det._log_edges = True
        with contextlib.redirect_stdout(out):
            det._flush_edges()
        self.assertIn('A DOWN', out.getvalue())
        self.assertIn('A UP', out.getvalue())

    def test_edges_not_logged_by_default(self):
        det, _, _ = run_lane([D4, D4, B4])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            det._flush_edges()
        self.assertEqual(out.getvalue(), '')
        self.assertEqual(len(det._edges), 0)

    def test_poll_interval_histogram(self):
        det, _, _ = run_lane([B4] * 50)
        hist = det._stats['a'].hist
        self.assertEqual(sum(hist), 51)       # the final, stopping poll too
        self.assertEqual(det._stats['a'].percentile(0.5), 5)

    def test_stats_summary_printed_once(self):
        det, _, _ = run_lane([B4] * 5)
        for st in det._stats.values():
            st.hist[5] = 500
        st.hist[40] = 100
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            det._report_stats()
            det._report_stats()
        text = out.getvalue()
        self.assertEqual(text.count('poll interval'), 1)
        self.assertIn('WARNING', text)

    def test_trace_csv(self):
        with tempfile.TemporaryDirectory() as tmp:
            polls = [B4, D4, lone(1), D4, B4]
            det, _, _ = run_lane(polls, trace=True)
            det._trace_dir = Path(tmp)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                det._dump_trace()
                for t in threading.enumerate():
                    if t.name == 'detect-trace-dump':
                        t.join(5)
            files = list(Path(tmp).glob('rhythm_trace_*.csv'))
            self.assertEqual(len(files), 1, out.getvalue())
            lines = files[0].read_text(encoding='utf-8').splitlines()
        self.assertTrue(lines[0].startswith('# threshold='))
        self.assertEqual(lines[1], 't_ms,lane,held,event,b-5,b-3,b3,b5')
        rows = [l.split(',') for l in lines[2:]]
        self.assertEqual([r[3] for r in rows][:5],
                         ['', 'DOWN', '', '', 'UP'])
        self.assertEqual(rows[2][4:], ['0', '255', '0', '0'])

    def test_trace_dir_env(self):
        with mock.patch.dict(os.environ, {detector.TRACE_ENV: ''}), \
                mock.patch.object(detector, 'RHYTHM_TRACE', False):
            self.assertIsNone(detector.trace_dir())
        with mock.patch.dict(os.environ, {detector.TRACE_ENV: '1'}):
            self.assertEqual(detector.trace_dir().name, 'rhythm_traces')
        with mock.patch.dict(os.environ, {detector.TRACE_ENV: 'C:/x/y'}):
            self.assertEqual(detector.trace_dir(), Path('C:/x/y'))
        with mock.patch.dict(os.environ, {detector.TRACE_ENV: 'off'}), \
                mock.patch.object(detector, 'RHYTHM_TRACE', True):
            self.assertIsNone(detector.trace_dir())


class GcGuard(unittest.TestCase):

    def setUp(self):
        self.assertEqual(detector._gc_users, 0)

    def test_freeze_while_running_and_refcounted(self):
        import gc
        with mock.patch.object(detector, 'GC_FREEZE_DURING_PLAY', True),                 contextlib.redirect_stdout(io.StringIO()):
            detector._gc_guard_enter()
            self.assertGreater(gc.get_freeze_count(), 0)
            self.assertIn(detector._gc_callback, gc.callbacks)
            detector._gc_guard_enter()          # overlapping detector
            detector._gc_guard_exit()
            self.assertGreater(gc.get_freeze_count(), 0)   # still running
            detector._gc_guard_exit()
            self.assertEqual(gc.get_freeze_count(), 0)
            self.assertNotIn(detector._gc_callback, gc.callbacks)
            detector._gc_guard_exit()           # extra exit is harmless
        self.assertEqual(detector._gc_users, 0)

    def test_gc_pauses_are_recorded(self):
        import gc
        with mock.patch.object(detector, 'GC_FREEZE_DURING_PLAY', False):
            detector._gc_guard_enter()
            try:
                before = detector._gc_stats[2][0]
                gc.collect()
                self.assertEqual(detector._gc_stats[2][0], before + 1)
            finally:
                detector._gc_guard_exit()


class EndWatcherGrabsOnlyTheButton(unittest.TestCase):
    """The album end watcher runs every ALBUM_END_POLL_S while the
    detector polls. A full-window grab froze every lane for ~75 ms, so it
    must capture only the Select Song ROI."""

    def setUp(self):
        import numpy as np
        import screen_watcher
        self.np = np
        self.grabs = []

        def grab(mon):
            self.grabs.append(dict(mon))
            return np.zeros((mon['height'], mon['width'], 4), dtype=np.uint8)

        sct = mock.MagicMock()
        sct.grab.side_effect = grab
        p = mock.patch.object(screen_watcher.mss, 'mss', return_value=sct)
        p.start()
        self.addCleanup(p.stop)
        region = {'left': 100, 'top': 50, 'width': 1920, 'height': 1080}
        self.watcher = screen_watcher.ScreenWatcher(
            region, 1.0, 1.0, mock.MagicMock(), threading.Event(),
            templates={'select_song': np.zeros((20, 40, 3), np.uint8)})

    def test_grab_local_clips_and_offsets(self):
        frame, off = self.watcher.grab_local((1900, 1070, 100, 100))
        self.assertEqual(off, (1900, 1070))
        self.assertEqual(frame.shape, (10, 20, 3))
        self.assertEqual(self.grabs[-1], {'left': 2000, 'top': 1120,
                                          'width': 20, 'height': 10})
        self.assertEqual(self.watcher.grab_local((5000, 0, 10, 10)),
                         (None, (0, 0)))

    def test_song_player_end_match_uses_roi_grab(self):
        import song_player
        sp = song_player.SongPlayer.__new__(song_player.SongPlayer)
        sp.watcher = self.watcher
        with mock.patch.object(self.watcher, 'match',
                               return_value=(0.99, (5, 7))) as match:
            res = sp._find_select_song()
        x, y, w, h = song_player.ROI_SELECT_SONG
        self.assertEqual(len(self.grabs), 1)
        self.assertEqual((self.grabs[0]['width'], self.grabs[0]['height']),
                         (w, h))
        self.assertIsNone(match.call_args.kwargs.get('roi'))
        self.assertEqual(res, (0.99, (x + 5, y + 7)))


if __name__ == '__main__':
    unittest.main()
