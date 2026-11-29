import os
import sys
import time
import traceback
from playwright.sync_api import sync_playwright

artifact_dir = r"C:\Users\User\.gemini\antigravity\brain\b78c0ed9-8229-4462-ba8e-a2287dd6d32f"
card_screenshot = os.path.join(artifact_dir, "screenshot_scanner_result_card.png")
workspace_screenshot = os.path.join(artifact_dir, "screenshot_holographic_workspace_3d.png")
img_path = os.path.abspath("test_scan_object.png")

print(f"Using test image: {img_path}")
print(f"Artifact destination: {artifact_dir}")

def run():
    with sync_playwright() as p:
        browser = p.chromium.launch(
            executable_path=r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            headless=True,
            args=["--enable-webgl", "--ignore-gpu-blocklist", "--no-sandbox"]
        )
        context = browser.new_context(viewport={"width": 1400, "height": 900})
        page = context.new_page()

        page.on("console", lambda msg: print(f"[Browser Console] {msg.type}: {msg.text}"))
        page.on("pageerror", lambda err: print(f"[Browser PageError] {err}"))

        print("Navigating to http://localhost:5173...")
        page.goto("http://localhost:5173")
        page.wait_for_load_state("domcontentloaded")

        # Set auth tokens in localStorage
        page.evaluate("""() => {
            localStorage.setItem('friday_hud_token_only', JSON.stringify({
                token: 'my-super-secret-friday-token-1234567890',
                speakerToken: '',
                role: 'MASTER',
                masterVerified: true
            }));
        }""")
        page.reload()
        page.wait_for_load_state("networkidle")
        print("HUD loaded with authenticated session.")

        # Click on 3D Object Scanner in sidebar
        scanner_btn = page.locator('button:has-text("3D Object Scanner")')
        if scanner_btn.count() == 0:
            print("Sidebar scanner button not found directly, checking all buttons...")
            for b in page.locator("button").all():
                txt = b.inner_text()
                if "3D Object Scanner" in txt or "Scanner" in txt:
                    print(f"Found match: {txt}")
                    scanner_btn = b
                    break
        scanner_btn.first.click()
        print("Clicked 3D Object Scanner.")
        page.wait_for_timeout(1000)

        # Switch to UNIVERSAL OBJECT mode if available
        univ_btn = page.locator('button:has-text("UNIVERSAL OBJECT")')
        if univ_btn.count() > 0:
            univ_btn.click()
            print("Switched to UNIVERSAL OBJECT mode.")
            page.wait_for_timeout(500)

        # Upload test image
        file_input = page.locator('input[type="file"]')
        file_input.set_input_files(img_path)
        print(f"Set input files to {img_path}")
        page.wait_for_timeout(2000)

        # Click Generate 3D Model button
        gen_btn = page.locator('button:has-text("GENERATE 3D")')
        print(f"Generate button count: {gen_btn.count()}")
        if gen_btn.count() > 0:
            print(f"Clicking Generate button: '{gen_btn.first.inner_text()}'")
            gen_btn.first.click()
        else:
            print("Generate button not found!")
            return False

        # Wait for 9-stage reconstruction to finish and Result Card to appear
        print("Waiting for reconstruction to complete and Result Card modal...")
        view_workspace_btn = page.locator('button:has-text("VIEW IN 3D HOLOGRAPHIC WORKSPACE")')
        view_workspace_btn.wait_for(state="visible", timeout=60000)
        print("Result Card is VISIBLE!")

        # Take screenshot of Result Card
        page.wait_for_timeout(1500)
        page.screenshot(path=card_screenshot)
        print(f"SUCCESS: Saved Result Card screenshot to {card_screenshot}")

        # Click VIEW IN 3D HOLOGRAPHIC WORKSPACE
        print("Clicking 'VIEW IN 3D HOLOGRAPHIC WORKSPACE'...")
        view_workspace_btn.click()

        # Wait for navigation to HologramView and R3F canvas
        print("Waiting for Holographic Workspace...")
        page.wait_for_timeout(3000)
        canvas = page.locator("canvas")
        canvas.first.wait_for(state="visible", timeout=15000)
        print("Three.js WebGL Canvas is VISIBLE in Holographic Workspace!")

        # Wait for GLB download and shader compilation
        page.wait_for_timeout(5000)

        # Take screenshot of Holographic Workspace with rendered 3D Model
        page.screenshot(path=workspace_screenshot)
        print(f"SUCCESS: Saved Holographic Workspace screenshot to {workspace_screenshot}")

        browser.close()
        print("End-to-End Visual Verification COMPLETED SUCCESSFULLY!")
        return True

if __name__ == "__main__":
    try:
        success = run()
        sys.exit(0 if success else 1)
    except Exception as e:
        traceback.print_exc()
        sys.exit(1)

