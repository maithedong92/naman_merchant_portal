"""Tests for the multi-harmonic Web Audio order alert chime engine, UI controls, and PENDING/ACCEPTED detection."""

import json
from pathlib import Path
import re
import subprocess
import tempfile

ROOT_DIR = Path(__file__).resolve().parent.parent
ORDERS_HTML_PATH = ROOT_DIR / "app" / "templates" / "orders.html"

PRESET_IDS = ("merchant_bell", "cash_register", "urgent_ring", "gentle_chime")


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


def test_orders_html_sound_controls_and_no_external_audio_cdn():
    """Verify split toolbar button, 4 preset cards, CSS classes, and zero external audio URLs."""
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

    for preset_id in PRESET_IDS:
        assert f'data-preset="{preset_id}"' in html, f"Missing preset card {preset_id}"
        assert f"selectOrderSoundPreset('{preset_id}')" in html, f"Missing click handler for {preset_id}"

    assert "status=PENDING" in html and "status=ACCEPTED" in html, (
        "checkUrgentPlatformOrders must monitor both PENDING and ACCEPTED quick-commerce orders"
    )
    assert "initOrderSoundControls();" in html, "DOMContentLoaded must initialize sound controls"

    external_audio = re.findall(r"https?://[^\s'\"<>]+\.(?:mp3|wav|ogg|m4a)", html, re.IGNORECASE)
    assert not external_audio, f"Unexpected external audio URLs in orders.html: {external_audio}"


def test_order_sound_engine_presets_unlock_and_persistence_in_node():
    """Run Node unit tests against mocked suspended AudioContext & localStorage for all 4 presets."""
    html = ORDERS_HTML_PATH.read_text(encoding="utf-8")
    state_block = _extract_js_range(
        html,
        "    const ORDER_SOUND_STORAGE_KEYS = {",
        "    let _isLoadingFeed = false;",
    )
    engine_block = _extract_js_range(
        html,
        "    // Multi-harmonic Web Audio Order Chime Engine",
        "    // Format currency VND",
    )

    node_script = f"""
const storageMap = new Map();
const mockStorage = {{
    getItem: (k) => (storageMap.has(k) ? storageMap.get(k) : null),
    setItem: (k, v) => storageMap.set(k, String(v))
}};
const makeParam = (initial = 0) => ({{
    value: initial,
    events: [],
    setValueAtTime(v, t) {{ this.value = v; this.events.push(['set', v, t]); }},
    linearRampToValueAtTime(v, t) {{ this.value = v; this.events.push(['linear', v, t]); }},
    exponentialRampToValueAtTime(v, t) {{ this.value = v; this.events.push(['exp', v, t]); }}
}});

let resumeCalls = 0;
let compressorCount = 0;
let totalOscillators = 0;
const scheduledFrequencies = [];

class MockAudioContext {{
    constructor() {{
        this.state = 'suspended';
        this.currentTime = 10.0;
        this.destination = {{ kind: 'destination' }};
        this.listeners = {{}};
    }}
    addEventListener(ev, fn) {{
        this.listeners[ev] = this.listeners[ev] || [];
        this.listeners[ev].push(fn);
    }}
    async resume() {{
        resumeCalls += 1;
        this.state = 'running';
        (this.listeners.statechange || []).forEach(fn => fn());
    }}
    createDynamicsCompressor() {{
        compressorCount += 1;
        return {{
            threshold: makeParam(-14),
            knee: makeParam(12),
            ratio: makeParam(6),
            attack: makeParam(0.003),
            release: makeParam(0.15),
            connect() {{}}
        }};
    }}
    createGain() {{
        return {{ gain: makeParam(1), connect() {{}} }};
    }}
    createOscillator() {{
        totalOscillators += 1;
        const osc = {{
            type: 'sine',
            frequency: makeParam(440),
            connect() {{}},
            start() {{
                const firstSet = this.frequency.events.find(e => e[0] === 'set');
                if (firstSet) scheduledFrequencies.push(firstSet[1]);
            }},
            stop() {{}}
        }};
        return osc;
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
    AudioContext: MockAudioContext
}};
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

    // 2. Test all 4 presets including async resume from suspended AudioContext
    const presetOscCounts = {{}};
    const presetFreqCounts = {{}};
    for (const presetId of {json.dumps(list(PRESET_IDS))}) {{
        const beforeOsc = totalOscillators;
        const beforeFreq = scheduledFrequencies.length;
        const played = await playOrderChime({{ force: true, preset: presetId }});
        if (!played) throw new Error('Expected preset ' + presetId + ' to play');
        presetOscCounts[presetId] = totalOscillators - beforeOsc;
        presetFreqCounts[presetId] = scheduledFrequencies.length - beforeFreq;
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
        resumeCalls,
        compressorCount,
        presetOscCounts,
        presetFreqCounts,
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
    assert res["resumeCalls"] >= 1, "Suspended AudioContext must be resumed before playback"
    assert res["compressorCount"] >= 4, "DynamicsCompressor must protect output on every playback"
    for preset_id in PRESET_IDS:
        assert res["presetOscCounts"][preset_id] >= 9, (
            f"Preset {preset_id} must use multi-harmonic oscillators, got {res['presetOscCounts'][preset_id]}"
        )
    assert res["debounceBlocked"] is False
    assert res["mutedBlocked"] is False
    assert res["mutedForced"] is True
    assert res["minClampedVol"] == 30
    assert res["maxClampedVol"] == 100
    assert res["persistedVol"] == "100"


def test_check_new_pending_orders_alerts_on_pending_and_recent_accepted():
    """Verify baseline suppression, PENDING alert, recent GrabMart ACCEPTED alert, and stale ACCEPTED ignore."""
    html = ORDERS_HTML_PATH.read_text(encoding="utf-8")
    check_block = _extract_js_range(
        html,
        "    function _isRecentOrderTimestamp(",
        "    // Play chime when new Haravan orders arrive",
    )

    node_script = f"""
let knownPendingIds = new Set();
let knownPlatformAlertIds = new Set();
let _platformInitialLoadDone = false;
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

console.log(JSON.stringify({{
    afterBaseline,
    afterStaleAccepted,
    afterNewGrab,
    afterDupGrab,
    afterNewPending,
    grabToast,
    sfToast
}}));
"""
    res = _run_node(node_script)
    assert res["afterBaseline"] == 0
    assert res["afterStaleAccepted"] == 0
    assert res["afterNewGrab"] == 1
    assert res["afterDupGrab"] == 1
    assert res["afterNewPending"] == 2
    assert "GM-NEW-1" in res["grabToast"]["msg"]
    assert "vừa nhận" in res["grabToast"]["msg"]
    assert "SF-NEW-2" in res["sfToast"]["msg"]
    assert "cần duyệt" in res["sfToast"]["msg"]
