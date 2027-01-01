// Node-run regression test for the hotkey-capture guard in
// pc_client/web/app.js (HK1 / HK2), plus the titlebar close confirmation and
// the input-backend fallback. Loads the real app.js into a vm with a
// minimal fake DOM + fake pywebview bridge, then drives the flows.
// The macro editor / timeline / last-run logic is covered at the end.
//
// Run:  node tests/capture_guard.test.js      (exit code 0 = pass)
// Also run by tests/test_ux_hotkeys.py when node is on PATH.
'use strict';

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

// APP_JS env override lets a reviewer point the test at a mutated copy.
const APP_JS = process.env.APP_JS
    || path.join(__dirname, '..', 'pc_client', 'web', 'app.js');

// --- fake DOM ---------------------------------------------------------------

// Anything app.js touches that this test doesn't care about: callable,
// indexable, coerces to '' / 0, not a thenable, iterates as empty.
function universal() {
    const fn = function () { return universal(); };
    return new Proxy(fn, {
        get(_t, prop) {
            if (prop === Symbol.toPrimitive) return () => '';
            if (prop === Symbol.iterator) return function* () {};
            if (prop === 'then') return undefined;
            if (prop === 'length') return 0;
            return universal();
        },
        apply() { return universal(); },
        set() { return true; },
    });
}

function makeEl(label) {
    const listeners = {};
    const children = {};
    const closestCache = {};
    const base = {
        __label: label,
        __listeners: listeners,
        dataset: {},
        textContent: '',
        title: '',
        value: '',
        checked: false,
        disabled: false,
        innerHTML: '',
        style: {},
        classList: {
            toggle() {}, add() {}, remove() {}, contains() { return false; },
        },
        addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
        removeEventListener() {},
        dispatchEvent() { return true; },
        querySelector(sel) { return (children[sel] = children[sel] || makeEl(`${label} ${sel}`)); },
        querySelectorAll() { return []; },
        closest(sel) { return (closestCache[sel] = closestCache[sel] || makeEl(`${label}^${sel}`)); },
        appendChild(c) { return c; },
        removeChild() {},
        setAttribute() {},
        getAttribute() { return null; },
        getBoundingClientRect() { return { left: 0, top: 0, right: 0, bottom: 0, width: 0, height: 0 }; },
        focus() {}, blur() {}, click() {}, scrollIntoView() {},
    };
    return new Proxy(base, {
        get(t, prop) { return prop in t ? t[prop] : universal(); },
        set(t, prop, v) { t[prop] = v; return true; },
    });
}

function deferred() {
    let resolve;
    let reject;
    const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
    return { promise, resolve, reject };
}

function makeEnv(preset) {
    const byId = {};
    const calls = [];            // [name, args]
    const pending = {};          // name -> [deferred, ...] (FIFO)
    // name -> value for calls nobody awaits. `preset` seeds it before
    // app.js loads (its init() calls get_initial_state at load time).
    const autoReply = Object.assign({}, preset || {});
    const windowListeners = {};

    const document = {
        querySelector(sel) { return (byId[sel] = byId[sel] || makeEl(sel)); },
        querySelectorAll() { return []; },
        getElementById(id) { return this.querySelector(`#${id}`); },
        createElement(tag) { return makeEl(`<${tag}>`); },
        addEventListener() {},
        body: makeEl('body'),
        documentElement: makeEl('html'),
    };

    const api = new Proxy({}, {
        get(_t, name) {
            if (typeof name !== 'string') return undefined;
            return (...args) => {
                calls.push([name, args]);
                if (pending[name] && pending[name].length) {
                    return pending[name].shift().promise;
                }
                return autoReply[name] !== undefined ? autoReply[name] : null;
            };
        },
    });

    const timers = [];
    const sandbox = {
        console,
        document,
        Promise,
        Date,
        Math,
        JSON,
        Object,
        Array,
        Set,
        Map,
        Number,
        String,
        Boolean,
        Symbol,
        Proxy,
        Error,
        parseInt,
        parseFloat,
        isNaN,
        performance: { now: () => Date.now() },
        setTimeout: (fn, ms) => { timers.push({ fn, ms }); return timers.length; },
        clearTimeout: () => {},
        setInterval: () => 0,
        clearInterval: () => {},
        requestAnimationFrame: () => 0,
        getComputedStyle: () => universal(),
        confirm: () => false,
        alert: () => {},
        Event: function Event(type) { this.type = type; },
        CustomEvent: function CustomEvent(type) { this.type = type; },
        MutationObserver: function () { return { observe() {}, disconnect() {} }; },
        ResizeObserver: function () { return { observe() {}, disconnect() {} }; },
        localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
        navigator: { userAgent: 'node' },
        location: { reload() {} },
        addEventListener(type, fn) {
            (windowListeners[type] = windowListeners[type] || []).push(fn);
        },
        removeEventListener() {},
        pywebview: { api },
    };
    sandbox.window = sandbox;
    sandbox.globalThis = sandbox;
    vm.createContext(sandbox);
    vm.runInContext(fs.readFileSync(APP_JS, 'utf8'), sandbox, { filename: 'app.js' });

    function fire(type, init) {
        const ev = Object.assign({
            preventDefault() {}, stopPropagation() {}, repeat: false,
            target: { closest: () => null },
        }, init);
        (windowListeners[type] || []).forEach((fn) => fn(ev));
        return ev;
    }

    return {
        sandbox,
        calls,
        names: () => calls.map((c) => c[0]),
        callsOf: (name) => calls.filter((c) => c[0] === name),
        hold(name) {
            const d = deferred();
            (pending[name] = pending[name] || []).push(d);
            return d;
        },
        autoReply,
        key: (key, extra) => fire('keydown', Object.assign({ key, code: key }, extra)),
        mouse: (button, target) => fire('mousedown', { button, target: target || { closest: () => null } }),
        blur: () => fire('blur', {}),
        msg: (sel) => document.querySelector(sel).textContent,
        el: (sel) => document.querySelector(sel),
    };
}

const flush = () => new Promise((r) => setImmediate(r));

// --- tests --------------------------------------------------------------------

const tests = [];
const test = (name, fn) => tests.push({ name, fn });

test('HK1: active-macro Bind suspends hotkeys and waits for confirmation', async () => {
    const env = makeEnv();
    const begin = env.hold('capture_begin');
    env.sandbox.beginActiveCapture(1);
    const begins = env.callsOf('capture_begin');
    assert.strictEqual(begins.length, 1, 'active capture must call capture_begin');
    const token = begins[0][1][0];
    assert.ok(Number.isFinite(token) && token > 0, 'token passed');

    env.key('F8');                                   // before Python confirms
    await flush();
    assert.strictEqual(env.callsOf('macro_set_active_hotkey').length, 0,
        'key accepted before suspension was confirmed');

    begin.resolve(true);
    await flush();
    const bind = env.hold('macro_set_active_hotkey');
    env.key('F8');
    assert.strictEqual(env.callsOf('macro_set_active_hotkey').length, 1);
    assert.deepStrictEqual(env.callsOf('macro_set_active_hotkey')[0][1][0], 1);

    bind.resolve({ ok: true, hotkey: 'f8' });
    await flush();
    const ends = env.callsOf('capture_end');
    assert.strictEqual(ends.length, 1, 'capture_end on success');
    assert.strictEqual(ends[0][1][0], token, 'capture_end carries the token');
});

test('HK1: active capture releases on Esc, blur and left click', async () => {
    for (const exit of ['esc', 'blur', 'left']) {
        const env = makeEnv();
        env.autoReply.capture_begin = true;
        env.sandbox.beginActiveCapture(2);
        await flush();
        if (exit === 'esc') env.key('Escape');
        if (exit === 'blur') env.blur();
        if (exit === 'left') env.mouse(0);
        assert.strictEqual(env.callsOf('capture_end').length, 1, `capture_end on ${exit}`);
        env.key('F8');
        await flush();
        assert.strictEqual(env.callsOf('macro_set_active_hotkey').length, 0,
            `no bind after ${exit}`);
    }
});

test('HK2: standard capture accepts no key until capture_begin resolves', async () => {
    const env = makeEnv();
    const begin = env.hold('capture_begin');
    env.sandbox.beginCapture('start_stop');
    env.key('F8');
    env.mouse(4);                                     // Mouse 5 while pending
    await flush();
    assert.strictEqual(env.callsOf('rebind').length, 0, 'bound before suspension');

    begin.resolve(true);
    await flush();
    env.autoReply.rebind = 'f7';
    env.key('F7');
    await flush();
    assert.strictEqual(env.callsOf('rebind').length, 1);
    assert.strictEqual(env.callsOf('capture_end').length, 1);
});

test('HK2: cancel while capture_begin is in flight never becomes ready', async () => {
    const env = makeEnv();
    const begin = env.hold('capture_begin');
    env.sandbox.beginCapture('pause');
    env.key('Escape');                               // cancel during the await
    assert.strictEqual(env.callsOf('capture_end').length, 1);
    begin.resolve(true);                             // late confirmation
    await flush();
    env.key('F9');
    await flush();
    assert.strictEqual(env.callsOf('rebind').length, 0, 'late begin re-opened capture');
});

test('HK2: a superseded arming does not make the new prompt ready', async () => {
    const env = makeEnv();
    const first = env.hold('capture_begin');
    env.sandbox.beginCapture('debug');
    env.key('Escape');
    const second = env.hold('capture_begin');
    env.sandbox.beginCapture('debug');
    first.resolve(true);                             // stale token resolves
    await flush();
    env.key('F10');
    await flush();
    assert.strictEqual(env.callsOf('rebind').length, 0, 'stale confirmation accepted');
    second.resolve(true);
    await flush();
    env.autoReply.rebind = 'f10';
    env.key('F10');
    await flush();
    assert.strictEqual(env.callsOf('rebind').length, 1);
});

test('HK2: failed capture_begin cancels the prompt', async () => {
    const env = makeEnv();
    env.autoReply.capture_begin = false;
    env.sandbox.beginCapture('start_stop');
    await flush();
    assert.strictEqual(env.callsOf('capture_end').length, 1, 'released after failure');
    env.key('F8');
    await flush();
    assert.strictEqual(env.callsOf('rebind').length, 0);
});

test('refusal re-arms and blocks input until re-confirmed; one submit at a time', async () => {
    const env = makeEnv();
    env.autoReply.capture_begin = true;
    env.sandbox.beginCapture('pause');
    await flush();
    const refused = env.hold('rebind');
    env.key('a');
    env.key('b');                                    // second key while in flight
    assert.strictEqual(env.callsOf('rebind').length, 1, 'double submission');
    const rearm = env.hold('capture_begin');
    refused.resolve({ ok: false, reason: 'rhythm_key' });
    await flush();
    assert.strictEqual(env.callsOf('capture_begin').length, 2, 're-armed after refusal');
    env.key('F9');
    await flush();
    assert.strictEqual(env.callsOf('rebind').length, 1, 'accepted before re-arm confirmed');
    rearm.resolve(true);
    await flush();
    env.autoReply.rebind = 'f9';
    env.key('F9');
    await flush();
    assert.strictEqual(env.callsOf('rebind').length, 2);
});

test('U1: left click cancels capture and never binds', async () => {
    const env = makeEnv();
    env.autoReply.capture_begin = true;
    env.sandbox.beginCapture('start_stop');
    await flush();
    env.mouse(0);
    await flush();
    assert.strictEqual(env.callsOf('rebind').length, 0);
    assert.strictEqual(env.callsOf('capture_end').length, 1);
});

// --- titlebar close (v1.6.1) ---------------------------------------------------
// close(true) tells Python the user already agreed in-app, which skips the
// native allow_close() guard. Only an in-app dialog the user accepted may
// send it; otherwise the page's possibly stale status would bypass the
// authoritative check.

function setStatus(env, status) {
    env.sandbox.__testStatus = status;
    vm.runInContext('STATE.lastStatus = __testStatus;', env.sandbox);
}

function closeClick(env) {
    const handlers = env.el('#btn-close').__listeners.click || [];
    assert.strictEqual(handlers.length, 1, 'one close handler');
    return handlers[0]();
}

test('close: nothing unsaved -> plain close() so Python makes the check', async () => {
    const env = makeEnv();
    await flush();
    setStatus(env, { macro_state: 'idle', macro_dirty: false, macro_events: 0 });
    await closeClick(env);
    await flush();
    const closes = env.callsOf('close');
    assert.strictEqual(closes.length, 1, 'close called once');
    assert.deepStrictEqual(Array.from(closes[0][1]), [],
        'close must not claim the user confirmed');
    assert.notStrictEqual(env.sandbox.__closeConfirmed, true);
    assert.strictEqual(vm.runInContext('DIALOG.open', env.sandbox), false,
        'no in-app dialog when nothing is unsaved');
});

test('close: unsaved work -> close(true) only after the in-app Yes', async () => {
    const env = makeEnv();
    await flush();
    setStatus(env, { macro_state: 'idle', macro_dirty: true, macro_events: 3 });
    const done = closeClick(env);
    await flush();
    assert.strictEqual(env.callsOf('close').length, 0, 'closed before the answer');
    assert.strictEqual(vm.runInContext('DIALOG.open', env.sandbox), true);
    vm.runInContext('DIALOG.done(true)', env.sandbox);
    await done;
    await flush();
    const closes = env.callsOf('close');
    assert.strictEqual(closes.length, 1);
    assert.deepStrictEqual(Array.from(closes[0][1]), [true]);
});

test('close: unsaved work, in-app Cancel -> no close at all', async () => {
    const env = makeEnv();
    await flush();
    setStatus(env, { macro_state: 'recording', macro_events: 2 });
    const done = closeClick(env);
    await flush();
    vm.runInContext('DIALOG.done(false)', env.sandbox);
    await done;
    await flush();
    assert.strictEqual(env.callsOf('close').length, 0);
    assert.notStrictEqual(env.sandbox.__closeConfirmed, true);
});

// --- input backend fallback (v1.6.1) -------------------------------------------
// config.INPUT_BACKEND_DEFAULT is 'software'; the page must not assume Arduino
// before (or without) an input_backend in the status.

test('backend fallback is software when no status names one', async () => {
    const env = makeEnv();
    await flush();
    assert.strictEqual(env.sandbox.currentBackend(), 'software');
});

test('initial state without input_backend seeds software', async () => {
    const env = makeEnv({ get_initial_state: { macro: {} } });
    await flush();
    await flush();
    assert.strictEqual(
        vm.runInContext('(STATE.lastStatus || {}).input_backend', env.sandbox),
        'software');
});

// --- macro editor, timeline, last run ----------------------------------------

function editorEnv(events) {
    const env = makeEnv();
    env.sandbox.__events = events;
    vm.runInContext(`evtState.visible = true; evtState.rev = 1;
        evtState.working = cloneEvents(__events);
        evtState.base = eventsSig(evtState.working);`, env.sandbox);
    env.run = (code) => JSON.parse(vm.runInContext(`JSON.stringify(${code})`, env.sandbox));
    env.times = () => env.run('evtState.working.map((e) => +e.time.toFixed(3))');
    return env;
}

const HOLD = [
    { time: 0, device: 'mouse', key: 'left', event_type: 'down' },
    { time: 0.3, device: 'mouse', key: 'left', event_type: 'up' },
    { time: 0.5, device: 'keyboard', key: 'left shift', event_type: 'down' },
    { time: 0.6, device: 'keyboard', key: 'left shift', event_type: 'up' },
];

test('changing a gap moves that row and everything after it', async () => {
    const env = editorEnv(HOLD);
    assert.deepStrictEqual(env.run('[0, 1, 2, 3].map(gapMs)'), [0, 300, 200, 100]);
    vm.runInContext('setGap(2, 450)', env.sandbox);
    assert.deepStrictEqual(env.times(), [0, 0.3, 0.75, 0.85]);
    assert.strictEqual(env.run('evtState.jsDirty'), true);
});

test('undo and redo walk the edits, and undoing all of them is clean', async () => {
    const env = editorEnv(HOLD);
    vm.runInContext('setGap(1, 310); setGap(3, 90);', env.sandbox);
    const edited = env.times();
    vm.runInContext('undoEdit(); undoEdit();', env.sandbox);
    assert.deepStrictEqual(env.times(), [0, 0.3, 0.5, 0.6]);
    assert.strictEqual(env.run('evtState.jsDirty'), false);
    vm.runInContext('redoEdit(); redoEdit();', env.sandbox);
    assert.deepStrictEqual(env.times(), edited);
    assert.strictEqual(env.run('evtState.jsDirty'), true);
});

test('a new edit drops the redo history', async () => {
    const env = editorEnv(HOLD);
    vm.runInContext('setGap(1, 310); undoEdit(); setGap(1, 320);', env.sandbox);
    assert.strictEqual(env.run('evtState.redo.length'), 0);
});

test('timeline: one lane per input, held to the end if never released', async () => {
    const env = editorEnv(HOLD.concat([
        { time: 0.7, device: 'keyboard', key: 'w', event_type: 'down' },
        { time: 1, device: 'mouse', key: 'right', event_type: 'up' },
    ]));
    const tl = env.run(`(() => { const t = timelineLanes(evtState.working);
        return { end: t.end, lanes: t.lanes.map((l) => [l.label, l.bars.map((b) => [b.from, b.to, b.row])]) }; })()`);
    assert.strictEqual(tl.end, 1);
    assert.deepStrictEqual(tl.lanes, [
        ['Left Click', [[0, 0.3, 0]]],
        ['Left shift', [[0.5, 0.6, 2]]],
        ['W', [[0.7, 1, 4]]],
    ]);
});

test('roomy layout: the event list opens by itself, until closed by hand', async () => {
    const env = makeEnv();
    env.run = (code) => JSON.parse(vm.runInContext(`JSON.stringify(${code})`, env.sandbox));
    const visible = (status, roomy) => {
        vm.runInContext(`macrosRoomy = () => ${roomy};
            STATE.lastStatus = ${JSON.stringify(status)}; maybeAutoOpenEditor();`, env.sandbox);
        return env.run('evtState.visible');
    };
    assert.strictEqual(visible({ macro_events: 45, macro_state: 'idle' }, false), false);
    assert.strictEqual(visible({ macro_events: 0, macro_state: 'idle' }, true), false);
    assert.strictEqual(visible({ macro_events: 45, macro_state: 'playing' }, true), false);
    assert.strictEqual(visible({ macro_events: 5000, macro_state: 'idle' }, true), false);
    assert.strictEqual(visible({ macro_events: 45, macro_state: 'idle' }, true), true);
    vm.runInContext('evtState.visible = false; evtState.userClosed = true;', env.sandbox);
    assert.strictEqual(visible({ macro_events: 45, macro_state: 'idle' }, true), false);
});

test('last run says whether the app was late', async () => {
    const env = editorEnv(HOLD);
    const text = (run) => env.run(`runTimingText(${JSON.stringify(run)})`).text;
    assert.strictEqual(text({ completed: true, worst_ms: 0.3, late: 0 }), 'inputs on time');
    assert.strictEqual(text({ completed: true, worst_ms: 9.71, late: 1 }), '1 input late, up to 9.7 ms');
    assert.strictEqual(text({ completed: false, worst_ms: 0.1, late: 0 }), 'stopped early');
    assert.strictEqual(text({ completed: true, worst_ms: null, late: 0 }), '');
    assert.strictEqual(text({ active: true }), 'playing now');
});

(async () => {
    let failed = 0;
    for (const t of tests) {
        try {
            await t.fn();
            console.log(`ok   ${t.name}`);
        } catch (e) {
            failed += 1;
            console.log(`FAIL ${t.name}\n     ${e && e.stack ? e.stack : e}`);
        }
    }
    console.log(`${tests.length - failed}/${tests.length} passed`);
    process.exit(failed ? 1 : 0);
})();
