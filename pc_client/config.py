# pc_client/config.py

# Hardware config
# The COM port the arduino is connected to. Set to None for auto-detection
# (matches by USB VID for Arduino Leonardo / Pro Micro / common clones, then
# by description containing "Arduino"/"Leonardo"). Set to e.g. 'COM7' to
# force a specific port — useful if multiple Arduinos are connected.
SERIAL_PORT = None
# Ensure this matches the arduino sketch setup
BAUD_RATE = 115200

# Default input backend for first-launch / unset settings. 'software' uses
# SoftwareInputController which synthesizes input via Win32 keybd_event /
# mouse_event / SetCursorPos — no hardware required, works for rhythm
# minigame + menu clicks (the only combat path it can't drive is in-combat
# camera/aim, blocked by anti-cheat). 'arduino' uses ArduinoHIDController
# (real USB HID via the Leonardo) and is the right pick for users who want
# combat macros or already have the board wired up. The UI persists this
# per-user in ui_settings.json — existing users keep whatever they last
# selected; only fresh installs see this default.
INPUT_BACKEND_DEFAULT = 'software'

# Gameplay config
# The keys assigned to the 6 columns from left to right
KEYS = ['a', 's', 'd', 'j', 'k', 'l']

# Reference positions for 1920x1080
# These are absolute pixel positions within the game client area at 1080p.
# At runtime they are scaled automatically to match the actual game resolution.
REF_WIDTH = 1920
REF_HEIGHT = 1080
REF_COLUMN_X = [417, 628, 844, 1061, 1277, 1493]
REF_HIT_LINE_Y = 921

# Game window title (used for auto-detection)
# Genshin uses "Genshin Impact"
GAME_WINDOW_TITLE = ["Genshin Impact"]

# Pixel-polling detection (Hu Tao theme)
# Blue channel threshold. With the Hu Tao theme, the hit-line background has
# high Blue values (~230-255) and notes passing through have low Blue (<200).
# A note is considered "present" when the sampled pixel's Blue channel drops
# below this value. Matches the BetterGenshinImpact C# check: c.B < 220.
PIXEL_THRESHOLD = 220

# Per-key polling interval. Each of the 6 lanes runs in its own thread and
# samples its pixel(s) every KEY_POLL_DELAY_S seconds. 5ms matches BGI.
# Note: Windows timer resolution must be boosted to 1ms (timeBeginPeriod) for
# sleeps below ~16ms to be accurate — main.py does this.
KEY_POLL_DELAY_S = 0.005

# Vertical strip of pixels sampled per key, as Y offsets relative to the hit
# line. Asymmetric thresholding:
#   KEY_DOWN fires when ALL samples are dark   (note covers full strip)
#   KEY_UP   fires when samples turn bright    (see RELEASE_MIN_BRIGHT below)
# Releasing on part of the strip (not all of it) widens the bright window
# for inter-flower gaps, so very fast double taps are caught even when the
# visual gap between two stacked notes is brief.
#
# Center sample (dy=0) is intentionally skipped: the flower's bright
# yellow-white core has B near the threshold and reads "bright" while it
# crosses the hit line. With Hard Notes modifier (smaller flowers) that
# core-bright window is a large fraction of the note's transit time and
# can swallow every poll between dark-petal moments. Sampling petals only
# (dy in {-5,-3,3,5}) keeps every sample firmly under threshold for the
# entire time the note covers the strip. Setting this to [0] reverts to
# single-pixel (BGI-equivalent) behaviour.
Y_SAMPLE_OFFSETS = [-5, -3, 3, 5]

# KEY_UP rule while a key is held (hold notes / "sliders"). Legacy rule was
# "ANY sample bright -> release", so a single bright pixel for a single
# poll (a hit spark / glow drawn at the hit line, an antialiased petal
# edge, one torn read) ended a hold mid-note — the game counts that as a
# broken slider. Now a held key is released when:
#   - at least RELEASE_MIN_BRIGHT samples are bright in the same poll, or
#   - a lone bright sample stays bright for SINGLE_BRIGHT_RELEASE_S.
# Why 2 is safe for real note ends: the offsets come in pairs 2 px apart
# (-5/-3, 3/5) and notes move far more than 2 px per rendered frame on
# every difficulty, so a real trailing edge / inter-note gap lights both
# samples of a pair in the same frame (worst case one frame later). A
# stationary glint touching one pixel does not. Set RELEASE_MIN_BRIGHT = 1
# to restore the legacy any-bright behaviour.
RELEASE_MIN_BRIGHT = 2
# ~2 frames at 60 fps: longer than any moving gap sits on one pixel, so a
# lone bright sample that lasts this long is a real (if oddly shaped) end.
SINGLE_BRIGHT_RELEASE_S = 0.030

# Minimum time a key stays down. A small, fast note (Hard Notes / speed-up
# modifiers) can cover the strip for about one rendered frame, and the bot
# then released it one poll later: a field trace showed a 9.5 ms press on
# the one note a Legendary song missed. If the game samples key state once
# per frame (16.7 ms at 60 fps), a press shorter than that can fall
# between two samples. Any press >= one frame spans a sample, so a release
# that comes sooner is delayed until the key has been down this long.
# Safe for the next note: same-lane key-up gaps in 9 traced Legendary
# songs were never below 35 ms. Focus loss / stop still release at once.
MIN_PRESS_S = 0.020

# Per-poll rhythm trace (diagnostics). When True — or when the environment
# variable GENSHIN_BOT_RHYTHM_TRACE is set ('1', or a directory path) — every
# detector writes a CSV of every poll (time, lane, held, the raw blue value
# of every Y_SAMPLE_OFFSETS sample, edges) when it stops. Costs a few extra
# GetPixel calls per poll (no short-circuit), so leave it off for normal
# play. Files go to rhythm_traces/ next to ui_settings.json.
RHYTHM_TRACE = False

# Log every KEY DOWN / KEY UP edge ("[t] A DOWN") to the console / Logs tab.
# Off by default: a Legendary song is ~1,000 lines that the UI has to push
# into the page during play (churn that competes with the detector), and
# the per-poll trace above is the better tool for timing questions. The
# debug preview's key log reads the detector directly and is unaffected.
LOG_KEY_EDGES = False

# Garbage-collector guard. A full collection of the UI process's large
# heap holds Python's GIL for tens of ms and freezes all six lanes at once
# (field traces: 1-2 random 40-116 ms all-lane stalls per song, each able
# to cost a note). While a detector runs, everything alive at its start is
# collected once and then frozen (gc.freeze), so collections during the
# song only scan objects created since. Unfrozen when the last detector
# stops.
GC_FREEZE_DURING_PLAY = True

# Show OpenCV debug visualization window. Detection runs in threads and is
# independent of this flag — disable for max performance once tuned.
DEBUG_MODE = False

# === Album auto-runner (album.py) ===
# Difficulty target. Genshin's English UI uses:
#   'normal'    →  card center (465, 530)
#   'hard'      →  card center (790, 530)
#   'pro'       →  card center (1115, 530)
#   'legendary' →  card center (1440, 530)   ← highest tier
ALBUM_DIFFICULTY = 'legendary'

# 1080p click coords for the 4-card difficulty selection screen
# (post "Go Perform"). All at y=530 (card vertical center).
ALBUM_DIFFICULTY_COORDS = {
    'normal':    (465,  530),
    'hard':      (790,  530),
    'pro':       (1115, 530),
    'legendary': (1440, 530),
}

# 1080p click coord for advancing to the next song. Genshin's UI rotates
# the song wheel so the same on-screen slot always shows the next-up song;
# clicking this stable coord 12× iterates the whole album.
ALBUM_NEXT_SONG_XY = (280, 480)

# 1080p click coords for action buttons (bottom-bar pills).
ALBUM_GO_PERFORM_XY        = (1714, 1018)   # album page → diff selection
ALBUM_BEGIN_PERFORMANCE_XY = (1130, 1018)   # diff selection → rhythm

# Songs per album. Currently 12 across every album in-game.
ALBUM_SONG_COUNT = 12

# Template-match score threshold (cv2.TM_CCOEFF_NORMED). 0.85 is solid for
# clean UI text. Drop to 0.75 if matches misfire after a UI patch.
ALBUM_MATCH_THRESHOLD = 0.85

# End-of-song watcher poll interval (seconds). BGI uses 5s.
ALBUM_END_POLL_S = 5.0

# === Macro tool keybinds ===
# Keyboard bindings use `keyboard` package names ('y', 'f11', 'ctrl+m', ...).
# Mouse bindings use the 'mouse:<name>' prefix. Valid mouse names:
#   'left', 'right', 'middle', 'x' (Mouse 4), 'x2' (Mouse 5)
# Note: 'play' is idempotent — pressing it while a macro is already running
# is a no-op, so the play key can be safely spammed without cancelling the
# run. Use the 'stop' binding (or 'exit') to interrupt playback.
MACRO_HOTKEYS = {
    'record': 'y',
    'play':   'mouse:x',
    'stop':   'mouse:x2',
    'save':   'u',
    'load':   'f11',
    'exit':   'f12',
}

# === UI hotkeys (ui.py) ===
# Defaults loaded when no ui_settings.json override is present. Names follow
# the `keyboard` package convention ('f8', 'ctrl+shift+a', etc.); mouse
# buttons use the 'mouse:<btn>' prefix where <btn> is one of right / middle /
# x (Mouse 4) / x2 (Mouse 5). 'mouse:left' is never bindable (it is every
# attack and album click): validate_hotkey refuses it, and a saved one is
# reset to the default (or left unbound) on load. Bot hotkeys (start_stop /
# pause / debug) fire when either Genshin or the UI is focused. Macro hotkeys
# fire only when Genshin is focused — the macro tool also captures input only
# inside the game.
UI_KEYBINDS_DEFAULT = {
    'start_stop': 'f8',   # toggle bot run / stop
    'pause':      'f9',   # pause / resume (releases keys, halts album clicker)
    'debug':      'f10',  # toggle OpenCV viz window in real time
    'macro_record': 'y',         # toggle record / stop-record
    'macro_play':   'mouse:x',   # start playback (idempotent while playing)
    'macro_stop':   'mouse:x2',  # stop playback
    'macro_save':   'u',         # 1-9; 0 then 1-9 selects slots 10-18
    'macro_load':   'f11',       # 1-9; 0 then 1-9 selects slots 10-18
    # Count the last macro run. Genshin itself only uses F6 / F7 inside the
    # Serenitea Pot; Page Up / Down would share scan codes with 9 / 3.
    'macro_good':   'f6',        # the last run worked
    'macro_bad':    'f7',        # the last run failed
}
