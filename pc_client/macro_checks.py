# pc_client/macro_checks.py
"""Things worth knowing about a macro before playing it.

`check_events` returns short, user-facing sentences. They are advice: the
app shows them and never refuses to play because of one.

The Mavuika part models her bike's free spin. While she spins, a dash
that starts inside a 9-frame window once per 45-frame turn can't be
cancelled and plays as a plain bike dash. The window was fitted to
in-game reports (see `tools/mavuika_spin_clock.py --fit`, which imports
the constants below); the rule itself is gcsim's `cdcLockout`.
"""
import math
import re

# --- input-level checks ------------------------------------------------------

# One frame at 120 FPS is 8.3 ms. The game reads input once per frame, so
# a shorter press can start and end between two reads.
SHORT_PRESS_S = 0.008


def _time(ev):
    try:
        return float(ev.get('time', 0.0))
    except (TypeError, ValueError):
        return 0.0


def _is_down(ev):
    return ev.get('event_type') in ('down', 'double')


def input_name(device, key):
    key = str(key or '')
    if device == 'mouse':
        return {'left': 'Left Click', 'right': 'Right Click',
                'middle': 'Middle Click', 'x': 'Mouse 4',
                'x2': 'Mouse 5'}.get(key, f'Mouse {key}')
    return key.upper() if len(key) == 1 else key.title()


def pressed_inputs(events):
    """{(device, key)} the macro presses."""
    return {(ev.get('device') or 'keyboard', str(ev.get('key') or '').lower())
            for ev in events or () if _is_down(ev)}


def _input_problems(events):
    out = []
    held = {}
    short = 0
    for ev in events:
        ident = (ev.get('device') or 'keyboard',
                 str(ev.get('key') or '').lower())
        if _is_down(ev):
            held.setdefault(ident, _time(ev))
        elif ident in held:
            if _time(ev) - held.pop(ident) < SHORT_PRESS_S - 1e-9:
                short += 1
    if held:
        names = ', '.join(sorted(input_name(d, k) for d, k in held))
        out.append(f"{names} {'is' if len(held) == 1 else 'are'} pressed but "
                   "never released (the app lets go when the macro ends).")
    if short:
        out.append(f"{short} {'press lasts' if short == 1 else 'presses last'}"
                   f" under {SHORT_PRESS_S * 1000:.0f} ms, so the game may "
                   "miss " + ('it.' if short == 1 else 'some.'))
    return out


def hotkey_clashes(inputs, hotkeys):
    """Sentences for macro inputs that are also one of the app's hotkeys.

    `hotkeys` is {label: binding}. Only matters with the Software backend,
    whose replayed inputs reach the app's own hotkey listener. Bindings
    with a modifier are skipped: the macro would have to hold it too."""
    out = []
    for label, binding in (hotkeys or {}).items():
        binding = str(binding or '').strip().lower()
        if not binding or '+' in binding:
            continue
        ident = (('mouse', binding[6:]) if binding.startswith('mouse:')
                 else ('keyboard', binding))
        if ident in inputs:
            out.append(f"It presses {input_name(*ident)}, which is also your "
                       f"{label} hotkey, so playing it can trigger that.")
    return out


# --- Mavuika: free-spin lockout and dash cooldown ------------------------------

FRAME = 1.0 / 60.0          # animation frame; the same at any render FPS
SPIN_FRAMES = 45            # one revolution
LOCKOUT_FRAMES = 9
# The window after the third free-spin hit opens this many frames after the
# dash that started the spin; it repeats every revolution.
LOCKOUT_START = 113.6
JITTER = 1.3                # 1-sigma run-to-run spread, frames
MIN_MARGIN = 4.0            # frames a dash should keep from either edge

# Two dashes within 0.8 s put the dash on a 1.5 s cooldown. 33 ms past it
# still failed now and then in game, so ask for ten frames.
DOUBLE_DASH_S = 0.8
DASH_COOLDOWN_S = 1.5
DASH_COOLDOWN_MARGIN_S = 0.160

TAP_MAX_S = 0.060
_DASH_KEYS = {('keyboard', 'left shift'), ('keyboard', 'shift'),
              ('keyboard', 'right shift'), ('mouse', 'right')}
_MAVUIKA_NAME = re.compile(r'\bmav', re.IGNORECASE)


def _lockout_edges():
    for turn in range(-1, 6):
        edge = LOCKOUT_START + SPIN_FRAMES * turn
        if edge >= SPIN_FRAMES:     # none before a full revolution
            yield edge


def _cdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def refusal_probability(gap_s, start=None, jitter=None):
    """Chance that a dash `gap_s` after the previous one can't cancel."""
    shift = 0.0 if start is None else start - LOCKOUT_START
    jitter = JITTER if jitter is None else jitter
    frame = gap_s / FRAME
    total = 0.0
    for edge in _lockout_edges():
        edge += shift
        total += _cdf((edge + LOCKOUT_FRAMES - frame) / jitter)
        total -= _cdf((edge - frame) / jitter)
    return min(max(total, 0.0), 1.0)


def margin_frames(gap_s):
    """Frames to the nearest window edge; negative inside the window."""
    frame = gap_s / FRAME
    best = math.inf
    for edge in _lockout_edges():
        end = edge + LOCKOUT_FRAMES
        if edge <= frame <= end:
            return -min(frame - edge, end - frame)
        best = min(best, abs(frame - edge), abs(frame - end))
    return best


def _is_dash_down(ev):
    return _is_down(ev) and (ev.get('device') or 'keyboard',
                             str(ev.get('key') or '').lower()) in _DASH_KEYS


def _is_left(ev, down):
    return (ev.get('device') == 'mouse' and ev.get('key') == 'left'
            and _is_down(ev) == down)


def _is_handsfree(segment):
    """True when the inputs after a dash end in the attack double tap."""
    left = [e for e in segment if _is_left(e, True) or _is_left(e, False)]
    taps = sum(1 for a, b in zip(left, left[1:])
               if _is_down(a) and not _is_down(b)
               and _time(b) - _time(a) <= TAP_MAX_S)
    return taps >= 2


def reentries(events):
    """Every dash that has to cancel a running free spin: a list of
    {'dash', 'press_index', 'gap', 'after_double_dash'}."""
    dashes = [i for i, e in enumerate(events) if _is_dash_down(e)]
    found = []
    for n in range(1, len(dashes)):
        prev, cur = dashes[n - 1], dashes[n]
        segment = events[prev:cur]
        if any(e.get('key') in ('e', 'q') for e in segment):
            continue                # a skill or Burst ends the spin
        if not _is_handsfree(segment):
            continue
        press = max((i for i in range(cur) if _is_left(events[i], True)),
                    default=cur)
        double = n >= 2 and (_time(events[prev])
                             - _time(events[dashes[n - 2]]) < DOUBLE_DASH_S)
        found.append({
            'dash': _time(events[cur]),
            'press_index': press,
            'gap': round(_time(events[cur]) - _time(events[prev]), 3),
            'after_double_dash': double,
        })
    return found


def mavuika_problems(events):
    out = []
    for entry in reentries(events):
        gap = entry['gap']
        floor = DASH_COOLDOWN_S + DASH_COOLDOWN_MARGIN_S
        if entry['after_double_dash'] and gap < floor:
            out.append(f"The dash at {entry['dash']:.2f} s comes "
                       f"{gap * 1000:.0f} ms after a double dash. The dash "
                       f"may still be on cooldown (allow {floor * 1000:.0f} "
                       "ms).")
        elif margin_frames(gap) < MIN_MARGIN:
            when = ("while she can't cancel out of her spin"
                    if margin_frames(gap) <= 0 else
                    "right next to the moment she can't cancel her spin")
            chance = refusal_probability(gap) * 100
            out.append(f"The dash at {entry['dash']:.2f} s comes "
                       f"{gap * 1000:.0f} ms after the last one, {when}. "
                       + (f"About {chance:.0f}% of runs would get a plain "
                          "dash." if chance >= 1 else
                          "It leaves almost no margin."))
    return out


def check_events(events, name=''):
    """Every sentence worth showing for a macro (hotkey clashes excluded:
    those depend on the current bindings, see `hotkey_clashes`)."""
    events = [e for e in events or () if isinstance(e, dict)]
    out = []
    # Only for macros named after her: other characters' strings contain
    # the same quick taps and dashes with no spin behind them.
    if _MAVUIKA_NAME.search(str(name or '')):
        out.extend(mavuika_problems(events))
    out.extend(_input_problems(events))
    return out
