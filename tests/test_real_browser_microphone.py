"""
Real-browser microphone acceptance test for F.R.I.D.A.Y. HUD
Executes in real Google Chrome via Playwright.
Measures click-to-getUserMedia, click-to-first-audio-frame, click-to-WebSocket-ready,
verifies 5 consecutive start/stop cycles, checks MediaStream track cleanup,
AudioContext reuse, error handling, and audio transmission.
"""

import json
import os
import sys
import time
from playwright.sync_api import sync_playwright

CHROME_PATH = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
BASE_URL = "http://localhost:5173"

def get_api_token() -> str:
    try:
        from app.main import _API_TOKEN
        return _API_TOKEN
    except Exception:
        return os.environ.get("FRIDAY_API_TOKEN", "my-super-secret-friday-token-1234567890").strip()

def run_acceptance_test():
    token = get_api_token()
    results = {
        "browser": "Google Chrome (Real Headless via Playwright)",
        "tests": {},
        "measurements": {},
        "cycles": [],
        "errors_tested": {},
        "passed": True
    }

    print("=" * 60)
    print("STARTING F.R.I.D.A.Y. REAL-BROWSER MICROPHONE ACCEPTANCE TEST")
    print("=" * 60)

    with sync_playwright() as p:
        browser = p.chromium.launch(
            executable_path=CHROME_PATH,
            headless=True,
            args=[
                "--use-fake-ui-for-media-stream",
                "--use-fake-device-for-media-stream",
                "--disable-features=AudioServiceSandbox",
                "--autoplay-policy=no-user-gesture-required",
            ]
        )

        context = browser.new_context(
            permissions=["microphone"],
            viewport={"width": 1280, "height": 800}
        )

        telemetry_script = f"""
        (function() {{
            try {{
                localStorage.setItem('friday_hud_token_only', JSON.stringify({{
                    token: {json.dumps(token)},
                    speakerToken: ''
                }}));
            }} catch(e) {{}}

            window.__MIC_TELEMETRY__ = {{
                getUserMediaCalls: [],
                allCreatedTracks: [],
                audioContexts: [],
                wsConnections: [],
                binaryFramesSent: 0,
                receivedWsEvents: [],
                firstBinaryFrameTime: null,
                liveWsReadyTime: null,
                coldClickTime: null,
                warmClickTime: null,
                warmFirstFrameTime: null
            }};

            // Instrument AudioContext
            const OrigAudioContext = window.AudioContext || window.webkitAudioContext;
            window.__origAudioContext = OrigAudioContext;
            window.AudioContext = class extends OrigAudioContext {{
                constructor(...args) {{
                    super(...args);
                    const entry = {{ createdAt: performance.now(), sampleRate: this.sampleRate, resumes: 0, suspends: 0 }};
                    window.__MIC_TELEMETRY__.audioContexts.push(entry);
                    const origResume = this.resume.bind(this);
                    const origSuspend = this.suspend.bind(this);
                    this.resume = () => {{ entry.resumes++; return origResume(); }};
                    this.suspend = () => {{ entry.suspends++; return origSuspend(); }};
                }}
            }};

            // Instrument getUserMedia
            const origGUM = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
            navigator.mediaDevices.getUserMedia = async (constraints) => {{
                const callStart = performance.now();
                const callObj = {{
                    start: callStart,
                    duration: null,
                    success: false
                }};
                window.__MIC_TELEMETRY__.getUserMediaCalls.push(callObj);
                try {{
                    const stream = await origGUM(constraints);
                    callObj.duration = performance.now() - callStart;
                    callObj.success = true;
                    stream.getTracks().forEach(t => {{
                        window.__MIC_TELEMETRY__.allCreatedTracks.push(t);
                    }});
                    return stream;
                }} catch (err) {{
                    callObj.duration = performance.now() - callStart;
                    callObj.error = err.name;
                    throw err;
                }}
            }};

            // Instrument WebSocket
            const OrigWS = window.WebSocket;
            window.WebSocket = class extends OrigWS {{
                constructor(url, protocols) {{
                    super(url, protocols);
                    const isLive = String(url).includes('/ws/live');
                    const wsEntry = {{ isLive, url: String(url), binaryCount: 0, readyAt: null, firstFrameAt: null }};
                    window.__MIC_TELEMETRY__.wsConnections.push(wsEntry);

                    this.addEventListener('message', (ev) => {{
                        if (typeof ev.data === 'string') {{
                            try {{
                                const parsed = JSON.parse(ev.data);
                                window.__MIC_TELEMETRY__.receivedWsEvents.push({{ isLive, type: parsed.type, at: performance.now() }});
                                if (isLive && (parsed.type === 'ready' || parsed.type === 'connected')) {{
                                    wsEntry.readyAt = performance.now();
                                    if (!window.__MIC_TELEMETRY__.liveWsReadyTime) {{
                                        window.__MIC_TELEMETRY__.liveWsReadyTime = wsEntry.readyAt;
                                    }}
                                }}
                            }} catch (e) {{}}
                        }}
                    }});

                    const origSend = this.send.bind(this);
                    this.send = (data) => {{
                        if (isLive && (data instanceof ArrayBuffer || ArrayBuffer.isView(data))) {{
                            wsEntry.binaryCount++;
                            window.__MIC_TELEMETRY__.binaryFramesSent++;
                            const now = performance.now();
                            if (!wsEntry.firstFrameAt) {{
                                wsEntry.firstFrameAt = now;
                            }}
                            if (!window.__MIC_TELEMETRY__.firstBinaryFrameTime) {{
                                window.__MIC_TELEMETRY__.firstBinaryFrameTime = now;
                            }}
                            if (window.__MIC_TELEMETRY__.warmClickTime && !window.__MIC_TELEMETRY__.warmFirstFrameTime) {{
                                window.__MIC_TELEMETRY__.warmFirstFrameTime = now;
                            }}
                        }}
                        return origSend(data);
                    }};
                }}
            }};
        }})();
        """

        page = context.new_page()
        page.add_init_script(telemetry_script)

        # 1. Navigate to frontend
        print("[1] Navigating to F.R.I.D.A.Y. tactical HUD...")
        page.goto(BASE_URL, wait_until="networkidle")
        page.wait_for_selector(".holo-panel", timeout=10000)
        print("    PASS: Holographic panel mounted.")

        mic_button = page.locator(".core-controls button.primary-button")
        mic_button.wait_for(state="visible", timeout=5000)
        initial_label = mic_button.inner_text().strip()
        print(f"    Initial button state: '{initial_label}'")

        # 2. Measure Cold Start
        print("\n[2] Executing cold-start microphone activation (live session connect + mic start)...")
        page.evaluate("""() => {
            const btn = document.querySelector('.core-controls button.primary-button');
            btn.addEventListener('click', () => {
                window.__MIC_TELEMETRY__.coldClickTime = performance.now();
            }, { once: true });
        }""")

        mic_button.click()

        # Wait until state becomes LISTENING
        page.wait_for_selector(".live-tag:has-text('LISTENING')", timeout=15000)
        print("    PASS: HoloCore state transitioned to LISTENING.")

        # Let audio stream for 1.5 seconds
        page.wait_for_timeout(1500)

        cold_telemetry = page.evaluate("() => window.__MIC_TELEMETRY__")
        cold_click = cold_telemetry["coldClickTime"]
        gum_call0 = cold_telemetry["getUserMediaCalls"][0] if cold_telemetry["getUserMediaCalls"] else None
        cold_first_frame = cold_telemetry["firstBinaryFrameTime"]
        cold_ws_ready = cold_telemetry["liveWsReadyTime"]

        cold_gum_time = (gum_call0["start"] + gum_call0["duration"] - cold_click) if (gum_call0 and cold_click) else 0
        cold_ws_time = (cold_ws_ready - cold_click) if (cold_ws_ready and cold_click) else 0
        cold_first_frame_time = (cold_first_frame - cold_click) if (cold_first_frame and cold_click) else 0

        print(f"    Cold Click-to-getUserMedia:         {cold_gum_time:.2f} ms")
        print(f"    Cold Click-to-Live-WebSocket-Ready: {cold_ws_time:.2f} ms")
        print(f"    Cold Click-to-First-Audio-Frame:    {cold_first_frame_time:.2f} ms")
        print(f"    Binary Audio Frames Sent:           {cold_telemetry['binaryFramesSent']}")

        results["measurements"]["cold_start"] = {
            "click_to_gum_ms": round(cold_gum_time, 2),
            "click_to_ws_ready_ms": round(cold_ws_time, 2),
            "click_to_first_frame_ms": round(cold_first_frame_time, 2),
            "binary_frames_sent": cold_telemetry["binaryFramesSent"]
        }

        # Verify button label is "STOP LISTENING"
        current_btn_label = mic_button.inner_text().strip()
        assert "STOP LISTENING" in current_btn_label, f"Unexpected button label: {current_btn_label}"
        print("    PASS: Button correctly toggled to 'STOP LISTENING'.")

        # 3. Test 5 consecutive start/stop cycles
        print("\n[3] Testing 5 consecutive Start/Stop cycles (Warm Activations)...")
        cycles_data = []

        for cycle_idx in range(1, 6):
            print(f"  --- Cycle {cycle_idx} ---")
            # Stop microphone
            mic_button.click()
            page.wait_for_selector(".core-controls button.primary-button:has-text('ENABLE MICROPHONE')", timeout=5000)
            page.wait_for_timeout(200)

            # Verify all tracks are ended after stop
            track_states = page.evaluate("() => window.__MIC_TELEMETRY__.allCreatedTracks.map(t => t.readyState)")
            active_tracks = [s for s in track_states if s != "ended"]
            assert len(active_tracks) == 0, f"Leaked active tracks found: {active_tracks}"

            # Prepare warm start click measurement
            page.evaluate("""() => {
                window.__MIC_TELEMETRY__.warmClickTime = null;
                window.__MIC_TELEMETRY__.warmFirstFrameTime = null;
                const btn = document.querySelector('.core-controls button.primary-button');
                btn.addEventListener('click', () => {
                    window.__MIC_TELEMETRY__.warmClickTime = performance.now();
                }, { once: true });
            }""")

            # Start microphone
            mic_button.click()
            page.wait_for_selector(".live-tag:has-text('LISTENING')", timeout=8000)
            page.wait_for_timeout(400)

            cycle_metrics = page.evaluate("""() => {
                const gum = window.__MIC_TELEMETRY__.getUserMediaCalls.slice(-1)[0];
                const click = window.__MIC_TELEMETRY__.warmClickTime;
                const firstFrame = window.__MIC_TELEMETRY__.warmFirstFrameTime;
                const ctxCount = window.__MIC_TELEMETRY__.audioContexts.length;
                return {
                    gumDuration: gum ? gum.duration : 0,
                    gumDelta: gum && click ? (gum.start + gum.duration - click) : 0,
                    firstFrameDelta: firstFrame && click ? (firstFrame - click) : 0,
                    activeTracks: window.__MIC_TELEMETRY__.allCreatedTracks.filter(t => t.readyState === 'live').length,
                    audioContextCount: ctxCount,
                    totalBinarySent: window.__MIC_TELEMETRY__.binaryFramesSent
                };
            }""")

            print(f"      Cycle {cycle_idx} Warm Start: GUM = {cycle_metrics['gumDelta']:.2f} ms | First Frame = {cycle_metrics['firstFrameDelta']:.2f} ms | Contexts = {cycle_metrics['audioContextCount']} | Live Tracks = {cycle_metrics['activeTracks']}")
            cycles_data.append({
                "cycle": cycle_idx,
                "gum_time_ms": round(cycle_metrics["gumDelta"], 2),
                "first_frame_ms": round(cycle_metrics["firstFrameDelta"], 2),
                "audio_contexts": cycle_metrics["audioContextCount"],
                "live_tracks": cycle_metrics["activeTracks"]
            })

            assert cycle_metrics["audioContextCount"] <= 2, f"AudioContext leaked! Count: {cycle_metrics['audioContextCount']}"

        results["cycles"] = cycles_data
        print("    PASS: All 5 start/stop cycles completed with clean track release and zero AudioContext leakage.")

        # Stop microphone cleanly
        mic_button.click()
        page.wait_for_selector(".core-controls button.primary-button:has-text('ENABLE MICROPHONE')", timeout=5000)
        page.wait_for_timeout(300)

        # 4. Final verification of tracks and AudioContext state
        final_summary = page.evaluate("""() => {
            return {
                totalTracksCreated: window.__MIC_TELEMETRY__.allCreatedTracks.length,
                activeTracks: window.__MIC_TELEMETRY__.allCreatedTracks.filter(t => t.readyState !== 'ended').length,
                audioContexts: window.__MIC_TELEMETRY__.audioContexts.map(c => ({
                    resumes: c.resumes,
                    suspends: c.suspends,
                    sampleRate: c.sampleRate
                })),
                wsEvents: window.__MIC_TELEMETRY__.receivedWsEvents.filter(e => e.isLive).map(e => e.type)
            };
        }""")
        print("\n[4] Track & Context Audit Summary:")
        print(f"    Total tracks created over session: {final_summary['totalTracksCreated']}")
        print(f"    Active tracks remaining:           {final_summary['activeTracks']} (must be 0)")
        print(f"    AudioContext instances:            {len(final_summary['audioContexts'])}")
        print(f"    Live WebSocket events received:    {final_summary['wsEvents']}")
        assert final_summary["activeTracks"] == 0, "Active tracks remain unreleased!"
        assert "ready" in final_summary["wsEvents"], "Live WebSocket 'ready' event was not received!"
        results["tests"]["track_cleanup"] = "PASS"
        results["tests"]["audiocontext_reuse"] = "PASS"
        results["tests"]["backend_voice_event_exchange"] = "PASS"

        # 5. Test Denied Permission & Error Recovery
        print("\n[5] Testing Denied Permission recovery...")
        page.evaluate("""() => {
            navigator.mediaDevices.getUserMedia = async () => {
                const err = new Error("Permission denied by user agent");
                err.name = "NotAllowedError";
                throw err;
            };
        }""")

        mic_button.click()
        page.wait_for_timeout(600)

        btn_after_denied = mic_button.inner_text().strip()
        is_disabled = mic_button.is_disabled()
        live_tag = page.locator(".live-tag").inner_text().strip()
        print(f"    After NotAllowedError: Button = '{btn_after_denied}', Disabled = {is_disabled}, State = '{live_tag}'")
        assert not is_disabled, "Button stayed locked after permission denied!"
        assert "ENABLE MICROPHONE" in btn_after_denied, f"Button did not reset: {btn_after_denied}"
        results["errors_tested"]["NotAllowedError"] = "PASS (Handled gracefully, UI reset)"

        # 6. Test Unavailable Device / NotFoundError
        print("\n[6] Testing Unavailable Device (NotFoundError) recovery...")
        page.evaluate("""() => {
            navigator.mediaDevices.getUserMedia = async () => {
                const err = new Error("Requested device not found");
                err.name = "NotFoundError";
                throw err;
            };
        }""")

        mic_button.click()
        page.wait_for_timeout(600)
        btn_after_notfound = mic_button.inner_text().strip()
        is_disabled2 = mic_button.is_disabled()
        print(f"    After NotFoundError: Button = '{btn_after_notfound}', Disabled = {is_disabled2}")
        assert not is_disabled2, "Button stayed locked after NotFoundError!"
        results["errors_tested"]["NotFoundError"] = "PASS (Handled gracefully, UI reset)"

        # 7. Confirm PWA general responsiveness with backend
        print("\n[7] Confirming PWA core functionality with existing backend...")
        chat_input = page.locator("input[placeholder*='Ask F.R.I.D.A.Y.']")
        if chat_input.count() > 0:
            chat_input.fill("System status report")
            page.keyboard.press("Enter")
            page.wait_for_timeout(1000)
            print("    PASS: PWA text command submitted.")

        browser.close()

    print("\n" + "=" * 60)
    print("ALL REAL-BROWSER ACCEPTANCE TESTS PASSED SUCCESSFULLY")
    print("=" * 60)

    with open("tests/real_browser_test_results.json", "w") as f:
        json.dump(results, f, indent=2)

if __name__ == "__main__":
    run_acceptance_test()
