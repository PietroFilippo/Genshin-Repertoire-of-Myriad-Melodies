"""Run counts, timing reports, playback precision, disk-follow, checks."""
import contextlib
import gc
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'pc_client'))
sys.path.insert(0, str(ROOT / 'tests'))

import macro_checks  # noqa: E402
import system_setup  # noqa: E402
import ui_core  # noqa: E402
from macro_engine import LATE_MS, MacroEngine  # noqa: E402
from macro_runs import MAX_MACROS, RunTally, macro_key  # noqa: E402
from test_ux_macro import (_BridgeBase, _ev, _Recorder, _TempSlots,  # noqa: E402
                           _wait_for, _write_slot)

TAP = [_ev(0, 'a', 'down'), _ev(.02, 'a', 'up')]
OTHER = [_ev(0, 'b', 'down'), _ev(.02, 'b', 'up')]


def _quiet():
    return contextlib.redirect_stdout(io.StringIO())


class MacroKeyTests(unittest.TestCase):
    def test_key_follows_contents_only(self):
        self.assertEqual('', macro_key([]))
        self.assertEqual(macro_key(TAP), macro_key(json.loads(json.dumps(TAP))))
        nudged = [TAP[0], dict(TAP[1], time=.021)]
        self.assertNotEqual(macro_key(TAP), macro_key(nudged))

    def test_float_noise_and_double_do_not_change_it(self):
        same = [_ev(0.00004, 'A', 'double'), _ev(.0200001, 'a', 'up')]
        self.assertEqual(macro_key(TAP), macro_key(same))


class RunTallyTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.path = Path(td.name) / 'run_tally.json'

    def test_counts_survive_a_restart(self):
        tally = RunTally(self.path)
        tally.move('k', '', 'good')
        tally.move('k', '', 'good')
        tally.move('k', '', 'bad')
        self.assertEqual((2, 1), RunTally(self.path).counts('k'))

    def test_changing_a_result_moves_it(self):
        tally = RunTally(self.path)
        tally.move('k', '', 'good')
        self.assertEqual((0, 1), tally.move('k', 'good', 'bad'))
        self.assertEqual((0, 0), tally.move('k', 'bad', ''))

    def test_unreadable_file_is_set_aside_not_overwritten(self):
        self.path.write_text('{broken', encoding='utf-8')
        with _quiet():
            self.assertEqual((1, 0), RunTally(self.path).move('k', '', 'good'))
        aside = self.path.with_suffix('.unreadable.json')
        self.assertEqual('{broken', aside.read_text(encoding='utf-8'))

    def test_file_is_bounded(self):
        tally = RunTally(self.path)
        tally._macros = {str(i): {'good': 1, 'bad': 0, 'name': '',
                                  'updated': float(i)}
                         for i in range(MAX_MACROS + 5)}
        tally.move('new', '', 'good')
        self.assertEqual(MAX_MACROS, len(tally._macros))
        self.assertIn('new', tally._macros)
        self.assertNotIn('0', tally._macros)


class EngineReportTests(unittest.TestCase):
    def test_complete_run(self):
        report = MacroEngine.play_events(TAP, _Recorder())
        self.assertTrue(report['completed'])
        self.assertEqual((2, 2), (report['planned'], report['sent']))
        self.assertIsNotNone(report['worst_ms'])

    def test_slow_input_is_reported_with_its_event(self):
        class Slow(_Recorder):
            def key_up(self, key):
                time.sleep(0.02)
                super().key_up(key)
        report = MacroEngine.play_events(TAP, Slow())
        self.assertEqual(1, report['late'])
        self.assertEqual(1, report['worst_index'])
        self.assertGreaterEqual(report['worst_ms'], LATE_MS)

    def test_stopped_run_is_not_completed(self):
        stop = threading.Event()

        class StopAfterFirst(_Recorder):
            def key_down(self, key):
                super().key_down(key)
                stop.set()
        rec = StopAfterFirst()
        report = MacroEngine.play_events(TAP, rec, stop_evt=stop)
        self.assertFalse(report['completed'])
        self.assertEqual(1, report['sent'])
        self.assertIn(('key_up', 'a'), rec.calls)      # still released

    def test_board_report_is_used(self):
        class Board(_Recorder):
            last_timed_report = {'completed': True, 'sent': 2,
                                 'worst_ms': 0.06, 'late': 0}

            def play_timed_macro(self, events, stop_evt=None):
                return True
        report = MacroEngine.play_events(TAP, Board())
        self.assertEqual('board', report['scheduler'])
        self.assertEqual(0.06, report['worst_ms'])


class PrecisePlaybackTests(unittest.TestCase):
    def test_process_settings_are_restored_once_everyone_is_done(self):
        interval = sys.getswitchinterval()
        with system_setup.precise_playback():
            self.assertFalse(gc.isenabled())
            with system_setup.precise_playback():
                pass
            self.assertLess(sys.getswitchinterval(), interval)
            self.assertFalse(gc.isenabled())
        self.assertAlmostEqual(interval, sys.getswitchinterval())
        self.assertTrue(gc.isenabled())

    def test_restored_after_an_error(self):
        interval = sys.getswitchinterval()
        with self.assertRaises(RuntimeError):
            with system_setup.precise_playback():
                raise RuntimeError('x')
        self.assertAlmostEqual(interval, sys.getswitchinterval())
        self.assertTrue(gc.isenabled())

    def test_a_busy_app_thread_does_not_delay_inputs(self):
        """Without the short switch interval about one input in ten was
        3-5 ms late here. Typical lateness, so one hiccup of a loaded
        test machine doesn't fail it."""
        done = threading.Event()

        def busy():
            n = 0
            while not done.is_set():
                n += 1
        thread = threading.Thread(target=busy, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 1)
        self.addCleanup(done.set)
        events = [_ev(i * .011, 'a', 'down' if i % 2 == 0 else 'up')
                  for i in range(60)]
        stamps = []

        class Clock(_Recorder):
            def key_down(self, key):
                stamps.append(time.perf_counter())
            key_up = key_down
        MacroEngine.play_events(events, Clock())
        late = sorted((t - stamps[0]) * 1000 - e['time'] * 1000
                      for t, e in zip(stamps, events))
        self.assertLess(late[int(len(late) * .9)], 2.0)


class _Playing(_TempSlots):
    def setUp(self):
        super().setUp()
        self.controller = _Recorder()
        self.macro._controller_provider = lambda: self.controller

    def play(self, slot=None):
        self.macro._last_play_trigger_ts.clear()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            res = (self.macro.play() if slot is None
                   else self.macro.play_slot(slot))
            self.assertTrue(res, res)
            self.assertTrue(_wait_for(lambda: self.macro.state() == 'idle'))
            self.macro._play_thread.join(1)
        return out.getvalue()

    def last_run(self):
        return self.macro.snapshot()['macro_last_run']


class MarkRunTests(_Playing):
    def test_nothing_to_mark_before_a_run(self):
        with _quiet():
            res = self.macro.mark_run('good')
        self.assertEqual((False, 'no_run'), (res['ok'], res['reason']))
        self.assertIsNone(self.last_run())

    def test_each_run_counts_once_and_a_slip_can_be_corrected(self):
        _write_slot(self.dir, 3, TAP, 'combo')
        self.play(3)
        with _quiet():
            self.macro.mark_run('good')
            res = self.macro.mark_run('good')          # double press
            self.assertEqual((1, 0), (res['good'], res['bad']))
            res = self.macro.mark_run('bad')           # meant the other key
            self.assertEqual((0, 1), (res['good'], res['bad']))
            self.play(3)
            res = self.macro.mark_run('good')
        self.assertEqual((1, 1), (res['good'], res['bad']))
        run = self.last_run()
        self.assertEqual((3, 'combo', 'good'),
                         (run['slot'], run['name'], run['mark']))

    def test_button_toggle_takes_the_mark_back(self):
        _write_slot(self.dir, 3, TAP)
        self.play(3)
        with _quiet():
            self.macro.mark_run('good', toggle=True)
            res = self.macro.mark_run('good', toggle=True)
        self.assertEqual(('', 0, 0), (res['mark'], res['good'], res['bad']))

    def test_counts_belong_to_the_version_not_the_slot(self):
        _write_slot(self.dir, 3, TAP, 'v1')
        self.play(3)
        with _quiet():
            self.macro.mark_run('bad')
        _write_slot(self.dir, 3, OTHER, 'v2')
        info = self.macro.snapshot()['macro_slot_info'][3]
        self.assertEqual((0, 0), (info['good'], info['bad']))
        _write_slot(self.dir, 3, TAP, 'v1 back')
        info = self.macro.snapshot()['macro_slot_info'][3]
        self.assertEqual((0, 1), (info['good'], info['bad']))

    def test_working_macro_shares_its_slots_count(self):
        _write_slot(self.dir, 2, TAP)
        with _quiet():
            self.macro.load_slot(2)
        self.play()
        with _quiet():
            self.macro.mark_run('good')
        self.assertEqual(2, self.last_run()['slot'])
        self.assertFalse(self.last_run()['edited'])
        self.assertEqual(1, self.macro.snapshot()['macro_slot_info'][2]['good'])

    def test_reset(self):
        _write_slot(self.dir, 2, TAP)
        self.play(2)
        with _quiet():
            self.macro.mark_run('good')
            self.assertTrue(self.macro.reset_tally(2))
        run = self.last_run()
        self.assertEqual(('', 0, 0), (run['mark'], run['good'], run['bad']))

    def test_hotkeys_mark_with_a_sound_and_never_toggle(self):
        _write_slot(self.dir, 2, TAP)
        self.play(2)
        with mock.patch.object(ui_core, '_play_result_sound') as tone, _quiet():
            self.macro.mark_run('good', sound=True)
            self.macro.mark_run('good', sound=True)
        self.assertEqual(2, tone.call_count)
        self.assertEqual('good', self.last_run()['mark'])


class TimingLineTests(_Playing):
    def test_every_run_logs_its_timing(self):
        _write_slot(self.dir, 2, TAP)
        self.assertRegex(self.play(2), r'timing: 2 inputs, all on time')
        self.assertTrue(self.last_run()['completed'])

    def test_late_input_is_named(self):
        line = ui_core.MacroController._timing_line(
            {'planned': 2, 'sent': 2, 'completed': True, 'scheduler': 'host',
             'worst_ms': 9.7, 'worst_index': 1, 'late': 1}, TAP)
        self.assertIn('1 LATE', line)
        self.assertIn('9.7 ms at 0.020 s (a up)', line)

    def test_stopped_run_says_so(self):
        line = ui_core.MacroController._timing_line(
            {'planned': 9, 'sent': 4, 'completed': False, 'scheduler': 'host',
             'worst_ms': 0.1, 'worst_index': 0, 'late': 0}, TAP)
        self.assertIn('stopped after 4 of 9', line)


class FollowDiskTests(_Playing):
    def test_play_uses_the_new_file(self):
        """The Play button used to keep playing the old copy until Load."""
        _write_slot(self.dir, 2, TAP)
        with _quiet():
            self.macro.load_slot(2)
        _write_slot(self.dir, 2, OTHER)
        self.assertIn('changed on disk - reloaded', self.play())
        self.assertIn(('key_down', 'b'), self.controller.calls)
        self.assertNotIn(('key_down', 'a'), self.controller.calls)

    def test_unsaved_changes_are_kept_and_flagged(self):
        _write_slot(self.dir, 2, TAP)
        with _quiet():
            self.macro.load_slot(2)
            self.macro.apply_events(OTHER)
        rev = self.macro.snapshot()['macro_rev']
        _write_slot(self.dir, 2, TAP + [_ev(.5, 'c', 'down')])
        with _quiet():
            self.assertTrue(self.macro.poll_disk())
        snap = self.macro.snapshot()
        self.assertTrue(snap['macro_disk_newer'])
        self.assertEqual(rev, snap['macro_rev'])
        self.assertEqual('b', self.macro.get_events()[0]['key'])

    def test_poll_reloads_and_bumps_the_revision(self):
        _write_slot(self.dir, 2, TAP)
        with _quiet():
            self.macro.load_slot(2)
            self.macro.poll_disk()
            rev = self.macro.snapshot()['macro_rev']
            self.assertFalse(self.macro.poll_disk())       # nothing changed
            _write_slot(self.dir, 2, OTHER + [_ev(.5, 'c', 'down')])
            self.assertTrue(self.macro.poll_disk())
        snap = self.macro.snapshot()
        self.assertGreater(snap['macro_rev'], rev)
        self.assertEqual((3, False), (snap['macro_events'],
                                      snap['macro_dirty']))

    def test_a_rename_or_half_written_file_changes_nothing(self):
        path = _write_slot(self.dir, 2, TAP, 'one')
        with _quiet():
            self.macro.load_slot(2)
            rev = self.macro.snapshot()['macro_rev']
            _write_slot(self.dir, 2, TAP, 'another name')
            self.macro.poll_disk()
            path.write_text('{"events": [', encoding='utf-8')
            self.macro.poll_disk()
        self.assertEqual(rev, self.macro.snapshot()['macro_rev'])
        self.assertEqual(2, self.macro.event_count())

    def test_own_save_is_not_an_outside_change(self):
        with _quiet():
            self.macro.apply_events(TAP)
            self.macro.save_slot(5)
            rev = self.macro.snapshot()['macro_rev']
            self.macro.poll_disk()
        snap = self.macro.snapshot()
        self.assertEqual((rev, 5, False), (
            snap['macro_rev'], snap['macro_loaded'], snap['macro_disk_newer']))

    def test_poll_never_waits_for_a_running_command(self):
        _write_slot(self.dir, 2, TAP)
        with self.macro._command_lock:
            started = time.monotonic()
            self.assertFalse(self.macro.poll_disk())
        self.assertLess(time.monotonic() - started, 0.2)

    def test_unchanged_files_are_not_parsed_again(self):
        for n in (1, 2, 3):
            _write_slot(self.dir, n, TAP)
        self.macro.snapshot()
        with mock.patch.object(MacroEngine, 'read',
                               side_effect=AssertionError('re-read')):
            self.macro.snapshot()


class ChecksTests(_TempSlots):
    @staticmethod
    def handsfree(gap):
        """Two hands-free dashes `gap` seconds apart."""
        out = []
        for start in (0.0, gap):
            out += [_ev(start, 'left', 'down', 'mouse'),
                    _ev(start + .2, 'left shift', 'down'),
                    _ev(start + .291, 'left shift', 'up'),
                    _ev(start + .308, 'left', 'up', 'mouse'),
                    _ev(start + .338, 'left', 'down', 'mouse'),
                    _ev(start + .368, 'left', 'up', 'mouse'),
                    _ev(start + .398, 'left', 'down', 'mouse'),
                    _ev(start + .428, 'left', 'up', 'mouse')]
        return out

    def test_mavuika_window_is_flagged_only_in_her_macros(self):
        bad = self.handsfree(1.909)
        found = macro_checks.check_events(bad, 'Mav OL 3x2CDC')
        self.assertEqual(1, len(found))
        self.assertIn("while she can't cancel", found[0])
        self.assertIn('right next to', macro_checks.check_events(
            self.handsfree(1.856), 'Mav OL')[0])
        self.assertEqual([], macro_checks.check_events(bad, 'Skirk combo'))
        self.assertEqual([], macro_checks.check_events(
            self.handsfree(2.25), 'Mav OL 3x2CDC'))

    def test_input_checks(self):
        found = macro_checks.check_events(
            [_ev(0, 'w', 'down'), _ev(.1, 'a', 'down'), _ev(.103, 'a', 'up')])
        self.assertEqual(2, len(found))
        self.assertIn('W is pressed but never released', found[0])
        self.assertIn('under 8 ms', found[1])

    def test_a_lone_release_is_fine(self):
        # Slot 2 ends on one on purpose, to keep playback alive.
        self.assertEqual([], macro_checks.check_events(
            TAP + [_ev(1, 'left', 'up', 'mouse')]))

    def test_hotkey_clash_shows_in_the_status(self):
        _write_slot(self.dir, 4, TAP)
        self.macro.set_hotkeys({'Record / Stop': 'a', 'Pause': 'ctrl+a',
                                'Active macro B': 'mouse:x'})
        checks = self.macro.snapshot()['macro_slot_info'][4]['checks']
        self.assertEqual(1, len(checks))
        self.assertIn('Record / Stop', checks[0])
        self.macro.set_hotkeys({})
        self.assertEqual([], self.macro.snapshot()['macro_slot_info'][4]['checks'])


class BridgeTests(_BridgeBase):
    def test_only_the_software_backend_can_echo_hotkeys(self):
        self.api._keybinds = mock.Mock(get_bindings=lambda: {
            'macro_record': 'y', 'macro_active_2': 'mouse:x'})
        self.api._settings['input_backend'] = 'software'
        self.api._sync_macro_hotkeys()
        self.assertEqual({'Record / Stop': 'y', 'Active macro B': 'mouse:x'},
                         self.macro._hotkeys)
        self.api._settings['input_backend'] = 'arduino'
        self.api._sync_macro_hotkeys()
        self.assertEqual({}, self.macro._hotkeys)

    def test_new_actions_have_free_default_keys(self):
        kb = ui_core.UI_KEYBINDS_DEFAULT
        for action in ('macro_good', 'macro_bad'):
            self.assertIn(action, ui_core.MACRO_ACTIONS)
            self.assertEqual((kb[action], None),
                             ui_core.validate_hotkey(action, kb[action]))
        self.assertEqual(len(kb), len(set(kb.values())))

    def test_saved_settings_from_before_get_the_new_keys(self):
        old = {k: v for k, v in ui_core.UI_KEYBINDS_DEFAULT.items()
               if k not in ('macro_good', 'macro_bad')}
        old['start_stop'] = 'f6'                    # already in use
        with _quiet():
            kb = ui_core._sanitize_keybinds(old)
        self.assertEqual(('f6', '', 'f7'), (kb['start_stop'],
                                            kb['macro_good'], kb['macro_bad']))


if __name__ == '__main__':
    unittest.main()
