"""Tests for the HTML5 MP3 order alert audio engine, UI controls, and PENDING/ACCEPTED/Haravan detection."""

import json
from pathlib import Path
import re
import subprocess
import tempfile

from fastapi.testclient import TestClient

from app.main import app

ROOT_DIR = Path(__file__).resolve().parent.parent
ORDERS_HTML_PATH = ROOT_DIR / "app" / "templates" / "orders.html"
STATIC_AUDIO_DIR = ROOT_DIR / "app" / "static" / "audio"

PRESET_FILES = {
    "merchant_bell": "order_voice_north.mp3",
    "cash_register": "order_money_v2.mp3",
    "urgent_ring": "order_voice_south.mp3",
    "gentle_chime": "order_voice_male.mp3",
}
PRESET_IDS = tuple(PRESET_FILES.keys())


def _extract_js_range(html: str, start_marker: str, end_marker: str) -> str:
    start = html.index(start_marker)
    end = html.index(end_marker, start)
    return html[start:end]


def _run_node(script_code: str) -> dict:
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as tmp:
        tmp.write(script_code)
        tmp_path = Path(tmp.name)
    try:
        proc = subprocess.run(["node", str(tmp_path)], capture_output=True, text=True)
        assert proc.returncode == 0, f"Node harness failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
        return json.loads(proc.stdout.strip())
    finally:
        tmp_path.unlink(missing_ok=True)


def test_static_audio_files_exist_and_are_served():
    """Verify all 4 bundled MP3 files exist under app/static/audio and are served via /static/audio."""
    client = TestClient(app)
    for preset_id, filename in PRESET_FILES.items():
        path = STATIC_AUDIO_DIR / filename
        assert path.is_file(), f"Missing audio asset {path} for preset {preset_id}"
        raw = path.read_bytes()
        assert len(raw) > 1024, f"Unexpectedly small MP3 asset {path}: {len(raw)} bytes"

        resp = client.get(f"/static/audio/{filename}")
        assert resp.status_code == 200, f"GET /static/audio/{filename} returned {resp.status_code}"
        assert "audio/" in resp.headers.get("content-type", ""), resp.headers.get("content-type")
        assert resp.content == raw


def test_orders_html_sound_controls_and_no_external_audio_cdn():
    """Verify split toolbar button, 4 MP3 preset cards, zero Web Audio synth code, and zero external audio URLs."""
    html = ORDERS_HTML_PATH.read_text(encoding="utf-8")

    required_css = [
        ".order-sound-group",
        ".order-sound-toggle",
        ".order-sound-settings-btn",
        ".order-sound-popover",
        ".order-sound-preset-btn",
        ".order-sound-slider",
        ".order-sound-unlock-dot",
    ]
    for marker in required_css:
        assert marker in html, f"Missing CSS rule {marker} in orders.html"

    required_ids = [
        'id="order-sound-group"',
        'id="btn-toggle-sound"',
        'id="sound-icon"',
        'id="sound-text"',
        'id="sound-unlock-dot"',
        'id="btn-sound-settings"',
        'id="sound-settings-popover"',
        'id="btn-test-sound"',
        'id="sound-unlock-hint"',
        'id="sound-volume-slider"',
        'id="sound-volume-value"',
        'id="sound-repeat-toggle"',
    ]
    for marker in required_ids:
        assert marker in html, f"Missing sound control element {marker} in orders.html"

    for preset_id, filename in PRESET_FILES.items():
        assert f'data-preset="{preset_id}"' in html, f"Missing preset card {preset_id}"
        assert f"selectOrderSoundPreset('{preset_id}')" in html, f"Missing click handler for {preset_id}"
        assert f"/static/audio/{filename}" in html, f"Missing bundled MP3 URL /static/audio/{filename}"

    for synth_token in ("AudioContext", "createOscillator", "createDynamicsCompressor"):
        assert synth_token not in html, f"Legacy Web Audio synth token {synth_token} must be removed from orders.html"

    assert "status=PENDING" in html and "status=ACCEPTED" in html, (
        "checkUrgentPlatformOrders must monitor both PENDING and ACCEPTED quick-commerce orders"
    )
    assert "initOrderSoundControls();" in html, "DOMContentLoaded must initialize sound controls"
    assert 'onchange="testOrderChime()"' in html, "Volume slider must preview sound on release"
    assert "knownPendingIds" not in html, "Unused knownPendingIds variable should be removed"
    assert html.count("checkUrgentPlatformOrders();") >= 2, (
        "Both Haravan tab and filtered/paginated Platform feed must invoke checkUrgentPlatformOrders()"
    )

    external_audio = re.findall(r"https?://[^\s'\"<>]+\.(?:mp3|wav|ogg|m4a)", html, re.IGNORECASE)
    assert not external_audio, f"Unexpected external audio URLs in orders.html: {external_audio}"


def test_order_sound_engine_presets_unlock_and_persistence_in_node():
    """Run Node unit tests against mocked HTML5 Audio & localStorage for all 4 MP3 presets."""
    html = ORDERS_HTML_PATH.read_text(encoding="utf-8")
    state_block = _extract_js_range(
        html,
        "    const ORDER_SOUND_STORAGE_KEYS = {",
        "    let _isLoadingFeed = false;",
    )
    engine_block = _extract_js_range(
        html,
        "    // HTML5 MP3 Order Alert Audio Engine",
        "    // Format currency VND",
    )

    node_script = f"""
const storageMap = new Map();
const mockStorage = {{
    getItem: (k) => (storageMap.has(k) ? storageMap.get(k) : null),
    setItem: (k, v) => storageMap.set(k, String(v))
}};

const createdInstances = [];
const playedEvents = [];
const pausedSrcs = [];

class MockAudio {{
    constructor(src) {{
        this.src = src;
        this.preload = '';
        this.volume = 1;
        this.muted = false;
        this.currentTime = 5;
        this.paused = true;
        createdInstances.push(this);
    }}
    async play() {{
        this.paused = false;
        playedEvents.push({{
            src: this.src,
            volume: this.volume,
            muted: this.muted,
            currentTime: this.currentTime
        }});
    }}
    pause() {{
        this.paused = true;
        pausedSrcs.push(this.src);
    }}
}}

const toasts = [];
const classListStub = () => ({{
    _set: new Set(['hidden']),
    add(c) {{ this._set.add(c); }},
    remove(c) {{ this._set.delete(c); }},
    toggle(c, force) {{
        if (force === true) this._set.add(c);
        else if (force === false) this._set.delete(c);
        else if (this._set.has(c)) this._set.delete(c);
        else this._set.add(c);
    }},
    contains(c) {{ return this._set.has(c); }}
}});
const mockElements = new Map();
const getMockEl = (id) => {{
    if (!mockElements.has(id)) {{
        mockElements.set(id, {{
            id,
            textContent: '',
            value: '',
            checked: false,
            title: '',
            attrs: {{}},
            classList: classListStub(),
            setAttribute(k, v) {{ this.attrs[k] = String(v); }},
            getAttribute(k) {{ return this.attrs[k] || null; }}
        }});
    }}
    return mockElements.get(id);
}};

global.window = {{
    localStorage: mockStorage,
    Audio: MockAudio
}};
global.Audio = MockAudio;
global.document = {{
    getElementById: getMockEl,
    querySelectorAll: () => [],
    addEventListener: () => {{}},
    removeEventListener: () => {{}}
}};
function showToast(msg, level) {{ toasts.push({{ msg, level }}); }}

{state_block}
{engine_block}

(async () => {{
    // 1. Storage persistence + sanitization
    mockStorage.setItem(ORDER_SOUND_STORAGE_KEYS.enabled, '1');
    mockStorage.setItem(ORDER_SOUND_STORAGE_KEYS.preset, 'cash_register');
    mockStorage.setItem(ORDER_SOUND_STORAGE_KEYS.volume, '75');
    mockStorage.setItem(ORDER_SOUND_STORAGE_KEYS.repeat, '0');
    loadOrderSoundPreferences();
    const loadedPrefs = {{
        enabled: audioChimeEnabled,
        preset: audioChimePreset,
        volume: audioChimeVolume,
        repeat: audioRepeatEnabled
    }};

    // 2. Test all 4 MP3 presets play exact static URLs and pause previous active clip cleanly
    const playedByPreset = {{}};
    for (const presetId of {json.dumps(list(PRESET_IDS))}) {{
        const beforeLen = playedEvents.length;
        const played = await playOrderChime({{ force: true, preset: presetId }});
        if (!played) throw new Error('Expected preset ' + presetId + ' to play');
        playedByPreset[presetId] = playedEvents[beforeLen];
    }}

    // 3. Debounce suppresses duplicate non-forced chimes within 900ms
    const debounceBlocked = await playOrderChime({{ reason: 'new_order' }});

    // 4. Muted mode suppresses non-forced alert, allows forced preview
    audioChimeEnabled = false;
    lastChimeAtMs = 0;
    const mutedBlocked = await playOrderChime({{ reason: 'new_order' }});
    const mutedForced = await playOrderChime({{ force: true, preset: 'urgent_ring' }});

    // 5. Volume clamped to [30, 100]
    setOrderSoundVolume(5);
    const minClampedVol = audioChimeVolume;
    setOrderSoundVolume(150);
    const maxClampedVol = audioChimeVolume;

    console.log(JSON.stringify({{
        loadedPrefs,
        playedByPreset,
        pausedCount: pausedSrcs.length,
        unlockedFlag: _orderAudioUnlocked,
        debounceBlocked,
        mutedBlocked,
        mutedForced,
        minClampedVol,
        maxClampedVol,
        persistedVol: mockStorage.getItem(ORDER_SOUND_STORAGE_KEYS.volume)
    }}));
}})().catch((err) => {{
    console.error(err);
    process.exit(1);
}});
"""
    res = _run_node(node_script)
    assert res["loadedPrefs"] == {
        "enabled": True,
        "preset": "cash_register",
        "volume": 75,
        "repeat": False,
    }
    for preset_id, filename in PRESET_FILES.items():
        ev = res["playedByPreset"][preset_id]
        assert ev["src"] == f"/static/audio/{filename}"
        assert ev["volume"] == 0.75
        assert ev["muted"] is False
        assert ev["currentTime"] == 0
    assert res["pausedCount"] >= 3, "Switching presets must pause previous playing clip to prevent overlap"
    assert res["unlockedFlag"] is True
    assert res["debounceBlocked"] is False
    assert res["mutedBlocked"] is False
    assert res["mutedForced"] is True
    assert res["minClampedVol"] == 30
    assert res["maxClampedVol"] == 100
    assert res["persistedVol"] == "100"


def test_check_new_pending_orders_alerts_on_pending_and_recent_accepted():
    """Verify baseline suppression, PENDING alert, recent GrabMart ACCEPTED alert, Haravan alert, and stale ACCEPTED ignore."""
    html = ORDERS_HTML_PATH.read_text(encoding="utf-8")
    check_block = _extract_js_range(
        html,
        "    function _isRecentOrderTimestamp(",
        "    // Render Orders Spreadsheet Table",
    )

    node_script = f"""
let knownPlatformAlertIds = new Set();
let _platformInitialLoadDone = false;
let knownHaravanIds = new Set();
let _haravanInitialLoadDone = false;
const playedCalls = [];
const toastCalls = [];
function playOrderChime(opts) {{ playedCalls.push(opts || {{}}); }}
function showToast(msg, level) {{ toastCalls.push({{ msg, level }}); }}

{check_block}

const nowIso = new Date().toISOString();
const oldIso = new Date(Date.now() - 2 * 60 * 60 * 1000).toISOString();

// Baseline call: existing ACCEPTED & PENDING should NOT ring on initial page open
checkNewPendingOrders([
    {{ id: 'old-pending', status: 'PENDING', channel_code: 'SHOPEEFOOD', order_code: 'SF-0' }},
    {{ id: 'old-accepted', status: 'ACCEPTED', channel_code: 'GRABMART', order_code: 'GM-0', created_at: nowIso }}
]);
checkNewHaravanOrders([
    {{ id: 'hv-0', internal: {{ order_processing_status: 'Đơn hàng mới' }} }}
]);
const afterBaseline = playedCalls.length;

// Poll 2: stale historical ACCEPTED order (> 15 min old) should NOT false-ring
checkNewPendingOrders([
    {{ id: 'stale-accepted', status: 'ACCEPTED', channel_code: 'GRABMART', order_code: 'GM-OLD', created_at: oldIso }}
]);
const afterStaleAccepted = playedCalls.length;

// Poll 3: new auto-accepted GrabMart order arriving now MUST ring + toast
checkNewPendingOrders([
    {{ id: 'new-grab', status: 'ACCEPTED', channel_code: 'GRABMART', order_code: 'GM-NEW-1', created_at: nowIso }}
]);
const afterNewGrab = playedCalls.length;
const grabToast = toastCalls[toastCalls.length - 1];

// Poll 4: duplicate poll of same order should NOT re-ring
checkNewPendingOrders([
    {{ id: 'new-grab', status: 'ACCEPTED', channel_code: 'GRABMART', order_code: 'GM-NEW-1', created_at: nowIso }}
]);
const afterDupGrab = playedCalls.length;

// Poll 5: new PENDING ShopeeFood order MUST ring + toast
checkNewPendingOrders([
    {{ id: 'new-sf', status: 'PENDING', channel_code: 'SHOPEEFOOD', order_code: 'SF-NEW-2', created_at: nowIso }}
]);
const afterNewPending = playedCalls.length;
const sfToast = toastCalls[toastCalls.length - 1];

// Poll 6: new Haravan order needing processing MUST call playOrderChime with reason='new_order'
checkNewHaravanOrders([
    {{ id: 'hv-1', internal: {{ order_processing_status: 'Đã phân tuyến' }} }}
]);
const afterNewHaravan = playedCalls.length;
const haravanPlayOpts = playedCalls[playedCalls.length - 1];

console.log(JSON.stringify({{
    afterBaseline,
    afterStaleAccepted,
    afterNewGrab,
    afterDupGrab,
    afterNewPending,
    afterNewHaravan,
    grabToast,
    sfToast,
    haravanPlayOpts
}}));
"""
    res = _run_node(node_script)
    assert res["afterBaseline"] == 0
    assert res["afterStaleAccepted"] == 0
    assert res["afterNewGrab"] == 1
    assert res["afterDupGrab"] == 1
    assert res["afterNewPending"] == 2
    assert res["afterNewHaravan"] == 3
    assert res["haravanPlayOpts"] == {"reason": "new_order"}
    assert "GM-NEW-1" in res["grabToast"]["msg"]
    assert "vừa nhận" in res["grabToast"]["msg"]
    assert "SF-NEW-2" in res["sfToast"]["msg"]
    assert "cần duyệt" in res["sfToast"]["msg"]


def test_order_sound_engine_unlock_replay_timer_and_popover_in_node():
    """Verify blocked MP3 autoplay replay, silent unlock, 30s reminder interval, popover bounds & Escape close."""
    html = ORDERS_HTML_PATH.read_text(encoding="utf-8")
    state_block = _extract_js_range(
        html,
        "    const ORDER_SOUND_STORAGE_KEYS = {",
        "    let _isLoadingFeed = false;",
    )
    engine_block = _extract_js_range(
        html,
        "    // HTML5 MP3 Order Alert Audio Engine",
        "    // Format currency VND",
    )

    node_script = f"""
const storageMap = new Map();
const mockStorage = {{
    getItem: (k) => (storageMap.has(k) ? storageMap.get(k) : null),
    setItem: (k, v) => storageMap.set(k, String(v))
}};

let allowAudioUnlock = false;
let playCount = 0;
const playHistory = [];

class MockAudio {{
    constructor(src) {{
        this.src = src;
        this.preload = '';
        this.volume = 1;
        this.muted = false;
        this.currentTime = 0;
    }}
    async play() {{
        if (!allowAudioUnlock) {{
            throw new Error('NotAllowedError');
        }}
        playCount += 1;
        playHistory.push({{ src: this.src, muted: this.muted, volume: this.volume }});
    }}
    pause() {{}}
}}

const toasts = [];
const docListeners = {{}};
const intervals = new Map();
let nextIntervalId = 1;
const mockElements = new Map();
const classListStub = () => ({{
    _set: new Set(['hidden']),
    add(c) {{ this._set.add(c); }},
    remove(c) {{ this._set.delete(c); }},
    toggle(c, force) {{
        if (force === true) this._set.add(c);
        else if (force === false) this._set.delete(c);
        else if (this._set.has(c)) this._set.delete(c);
        else this._set.add(c);
    }},
    contains(c) {{ return this._set.has(c); }}
}});
const getMockEl = (id) => {{
    if (!mockElements.has(id)) {{
        mockElements.set(id, {{
            id,
            textContent: '',
            value: '',
            checked: false,
            title: '',
            style: {{}},
            attrs: {{}},
            classList: classListStub(),
            setAttribute(k, v) {{ this.attrs[k] = String(v); }},
            getAttribute(k) {{ return this.attrs[k] || null; }},
            getBoundingClientRect: () => ({{ left: id === 'sound-settings-popover' ? -24 : 100 }}),
            contains: (target) => target === 'INSIDE_SOUND_GROUP'
        }});
    }}
    return mockElements.get(id);
}};

global.setInterval = (fn, ms) => {{
    const id = nextIntervalId++;
    intervals.set(id, {{ fn, ms }});
    return id;
}};
global.clearInterval = (id) => {{ intervals.delete(id); }};
global.window = {{ localStorage: mockStorage, Audio: MockAudio }};
global.Audio = MockAudio;
global.document = {{
    getElementById: getMockEl,
    querySelectorAll: () => [],
    addEventListener(ev, fn) {{
        docListeners[ev] = docListeners[ev] || [];
        docListeners[ev].push(fn);
    }},
    removeEventListener(ev, fn) {{
        if (docListeners[ev]) {{
            docListeners[ev] = docListeners[ev].filter(f => f !== fn);
        }}
    }}
}};
function showToast(msg, level) {{ toasts.push({{ msg, level }}); }}

{state_block}
{engine_block}

(async () => {{
    initOrderSoundControls();

    // 1. Blocked audio play during incoming order marks unlock replay pending
    const playedWhileLocked = await playOrderChime({{ reason: 'new_order' }});
    const pendingFlagWhenLocked = _pendingAudioUnlockReplay;
    const unlockedWhileBlocked = _orderAudioUnlocked;

    // 2. First user gesture unlocks Audio and auto-replays missed MP3 once
    allowAudioUnlock = true;
    const pointerHandlers = [...(docListeners.pointerdown || [])];
    for (const h of pointerHandlers) {{ await h(); }}
    const playsAfterUnlockReplay = playCount;
    const pendingFlagAfterReplay = _pendingAudioUnlockReplay;
    const unlockedAfterReplay = _orderAudioUnlocked;

    // 3. Reminder timer starts at 30s, plays on tick, clears when pending reaches 0
    syncPendingReminderTimer(3);
    const activeTimerCount = intervals.size;
    const activeTimerMs = Array.from(intervals.values())[0].ms;
    lastChimeAtMs = 0;
    await Array.from(intervals.values())[0].fn();
    const playsAfterReminderTick = playCount;
    syncPendingReminderTimer(0);
    const timersAfterCleared = intervals.size;

    // 4. Popover opens with left-edge overflow correction, closes on Escape & outside click
    toggleSoundSettingsPopover({{ stopPropagation() {{}} }});
    const pop = getMockEl('sound-settings-popover');
    const popOpenHidden = pop.classList.contains('hidden');
    const popExpandedOpen = getMockEl('btn-sound-settings').getAttribute('aria-expanded');
    const popLeftAdjusted = pop.style.left;
    const popRightAdjusted = pop.style.right;

    for (const h of (docListeners.keydown || [])) {{ h({{ key: 'Escape' }}); }}
    const popAfterEscape = pop.classList.contains('hidden');

    toggleSoundSettingsPopover({{ stopPropagation() {{}} }});
    for (const h of (docListeners.click || [])) {{ h({{ target: 'OUTSIDE' }}); }}
    const popAfterOutsideClick = pop.classList.contains('hidden');

    // 5. Selecting preset while muted re-enables sound + emits informative toast
    audioChimeEnabled = false;
    selectOrderSoundPreset('urgent_ring');
    const reenabled = audioChimeEnabled;
    const unmuteToast = toasts[toasts.length - 1] ? toasts[toasts.length - 1].msg : '';

    console.log(JSON.stringify({{
        playedWhileLocked,
        pendingFlagWhenLocked,
        unlockedWhileBlocked,
        playsAfterUnlockReplay,
        pendingFlagAfterReplay,
        unlockedAfterReplay,
        activeTimerCount,
        activeTimerMs,
        playsAfterReminderTick,
        timersAfterCleared,
        popOpenHidden,
        popExpandedOpen,
        popLeftAdjusted,
        popRightAdjusted,
        popAfterEscape,
        popAfterOutsideClick,
        reenabled,
        unmuteToast,
        playHistory
    }}));
}})().catch((err) => {{
    console.error(err);
    process.exit(1);
}});
"""
    res = _run_node(node_script)
    assert res["playedWhileLocked"] is False
    assert res["pendingFlagWhenLocked"] is True
    assert res["unlockedWhileBlocked"] is False
    assert res["playsAfterUnlockReplay"] == 1
    assert res["pendingFlagAfterReplay"] is False
    assert res["unlockedAfterReplay"] is True
    assert res["activeTimerCount"] == 1
    assert res["activeTimerMs"] == 30000
    assert res["playsAfterReminderTick"] == 2
    assert res["timersAfterCleared"] == 0
    assert res["popOpenHidden"] is False
    assert res["popExpandedOpen"] == "true"
    assert res["popLeftAdjusted"] == "0"
    assert res["popRightAdjusted"] == "auto"
    assert res["popAfterEscape"] is True
    assert res["popAfterOutsideClick"] is True
    assert res["reenabled"] is True
    assert "Đã bật lại chuông" in res["unmuteToast"]
    assert res["playHistory"][0]["src"] == "/static/audio/order_voice_north.mp3"


def test_check_urgent_platform_orders_fetches_pending_and_accepted_in_node():
    """Verify checkUrgentPlatformOrders polls PENDING+ACCEPTED, updates badge/timer, and survives partial failures."""
    html = ORDERS_HTML_PATH.read_text(encoding="utf-8")
    urgent_fn = _extract_js_range(
        html,
        "    // Always-on background check for urgent PENDING and newly ACCEPTED Quick-Commerce orders",
        "    // Load Order Feed (Omnichannel: Platform + Haravan)",
    )

    node_script = f"""
let currentFilter = {{ store_code: '10004' }};
let _platformInitialLoadDone = false;
const badgeEl = {{
    textContent: '',
    hidden: true,
    classList: {{
        add(c) {{ if (c === 'hidden') badgeEl.hidden = true; }},
        remove(c) {{ if (c === 'hidden') badgeEl.hidden = false; }}
    }}
}};
global.document = {{
    getElementById: (id) => (id === 'platform-urgent-badge' ? badgeEl : null)
}};

const fetchUrls = [];
let acceptedShouldFail = false;
const checkedBatches = [];
const timerCounts = [];

async function authFetch(url) {{
    fetchUrls.push(url);
    if (url.includes('status=PENDING')) {{
        return {{
            ok: true,
            async json() {{
                return {{
                    success: true,
                    data: {{
                        items: [{{ id: 'p-1', status: 'PENDING' }}],
                        meta: {{ total_items: 4 }}
                    }}
                }};
            }}
        }};
    }}
    if (acceptedShouldFail) {{
        throw new Error('network glitch on ACCEPTED');
    }}
    return {{
        ok: true,
        async json() {{
            return {{
                success: true,
                data: {{
                    items: [{{ id: 'a-1', status: 'ACCEPTED' }}]
                }}
            }};
        }}
    }};
}}
function syncPendingReminderTimer(count) {{ timerCounts.push(count); }}
function checkNewPendingOrders(items) {{
    _platformInitialLoadDone = true;
    checkedBatches.push(items);
}}

{urgent_fn}

(async () => {{
    await checkUrgentPlatformOrders();
    acceptedShouldFail = true;
    await checkUrgentPlatformOrders();
    console.log(JSON.stringify({{
        fetchUrls,
        badgeText: badgeEl.textContent,
        badgeHidden: badgeEl.hidden,
        timerCounts,
        batchSizes: checkedBatches.map(b => b.map(x => x.id))
    }}));
}})().catch((err) => {{
    console.error(err);
    process.exit(1);
}});
"""
    res = _run_node(node_script)
    assert len(res["fetchUrls"]) == 4
    assert any("status=PENDING" in u and "store_code=10004" in u for u in res["fetchUrls"])
    assert any("status=ACCEPTED" in u and "store_code=10004" in u for u in res["fetchUrls"])
    assert str(res["badgeText"]) == "4"
    assert res["badgeHidden"] is False
    assert res["timerCounts"] == [4, 4]
    assert res["batchSizes"][0] == ["p-1", "a-1"]
    assert res["batchSizes"][1] == ["p-1"]

