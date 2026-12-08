"""Headless 1366x768 UI check for the v6 dashboard.

Runs against a live backend (``--simulate``) and writes screenshots to ``reports/``.
Usage: python tools/ui_check.py [http://127.0.0.1:8000]
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

CONTRAST_MIN_RATIO = 4.5  # normal text
CONTRAST_LARGE_RATIO = 3.0  # large text (18pt+) or bold text (14pt+)


def main() -> int:
    REPORTS = Path("reports")
    REPORTS.mkdir(exist_ok=True)
    failures: list[str] = []
    notes: dict[str, object] = {}
    errors: list[str] = []

    base_url = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1366, "height": 768})
        page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
        page.on("pageerror", lambda exc: errors.append(str(exc)))

        page.goto(base_url, wait_until="networkidle")
        page.wait_for_timeout(2000)

        # Check contrast for all elements with both color and background
        contrastFailures = page.evaluate(
            f"""() => {{
                const contrastRatio = (hex1, hex2) => {{
                    if (!hex1 || !hex2) return 0;
                    const lum = (r, g, b) => {{
                        const c = (v) => {{
                            v = v / 255.0;
                            return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4);
                        }};
                        return 0.2126 * c(r) + 0.7152 * c(g) + 0.0722 * c(b);
                    }};
                    const r1 = parseInt(hex1.slice(1,3), 16);
                    const g1 = parseInt(hex1.slice(3,5), 16);
                    const b1 = parseInt(hex1.slice(5,7), 16);
                    const r2 = parseInt(hex2.slice(1,3), 16);
                    const g2 = parseInt(hex2.slice(3,5), 16);
                    const b2 = parseInt(hex2.slice(5,7), 16);
                    const l1 = lum(r1, g1, b1);
                    const l2 = lum(r2, g2, b2);
                    return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
                }};

                const failures = [];
                for (const el of document.querySelectorAll('[id]')) {{
                    const cs = window.getComputedStyle(el);
                    const bg = cs.backgroundColor;
                    const fg = cs.color;
                    if (!bg || !fg || bg === 'rgba(0, 0, 0, 0)' || fg === 'rgba(0, 0, 0, 0)' ||
                        bg === 'transparent' || fg === 'transparent') continue;
                    const bgHex = bg.match(/rgb\\((\\d+),\\s*(\\d+),\\s*(\\d+)\\)/);
                    const fgHex = fg.match(/rgb\\((\\d+),\\s*(\\d+),\\s*(\\d+)\\)/);
                    if (!bgHex || !fgHex) continue;
                    const hexBg = '#' + parseInt(bgHex[1]).toString(16).padStart(2,'0') +
                                 parseInt(bgHex[2]).toString(16).padStart(2,'0') +
                                 parseInt(bgHex[3]).toString(16).padStart(2,'0');
                    const hexFg = '#' + parseInt(fgHex[1]).toString(16).padStart(2,'0') +
                                 parseInt(fgHex[2]).toString(16).padStart(2,'0') +
                                 parseInt(fgHex[3]).toString(16).padStart(2,'0');
                    const ratio = contrastRatio(hexBg, hexFg);
                    const isLarge = bgHex[1].length > 2 || parseInt(bgHex[1]) > 255/2;
                    const ratioNeeded = isLarge ? {CONTRAST_LARGE_RATIO} : {CONTRAST_MIN_RATIO};
                    if (ratio < ratioNeeded) {{
                        failures.push({{
                            element: el.id,
                            background: bg,
                            foreground: fg,
                            ratio: ratio.toFixed(2),
                            required: ratioNeeded,
                            category: isLarge ? 'large text' : 'normal text',
                        }});
                    }}
                }}
                return failures;
            }}"""
        )

        for f in contrastFailures:
            failures.append(
                f"Contrast failure: {f['element']} ({f['background']} on {f['foreground']}), "
                f"ratio {f['ratio']} < {f['required']} ({f['category']})"
            )

        # Existing checks
        metrics = page.evaluate(
            """() => {
                const canvas = document.querySelector('canvas');
                const rect = canvas ? canvas.getBoundingClientRect() : null;
                return {
                    w: innerWidth, h: innerHeight,
                    scroll: document.documentElement.scrollHeight,
                    map: rect && {x: rect.x, y: rect.y, w: rect.width, h: rect.height},
                    steps: document.querySelectorAll('button[data-step]').length,
                    duplicateIds: [...document.querySelectorAll('[id]')]
                        .map(e => e.id)
                        .filter((v, i, a) => a.indexOf(v) !== i),
                };
            }"""
        )
        notes["metrics"] = metrics
        if metrics["scroll"] > metrics["h"] + 2:
            failures.append(f"page scrolls: {metrics['scroll']} > {metrics['h']}")
        if metrics["steps"] != 5:
            failures.append(f"stepper has {metrics['steps']} steps, expected 5")
        if metrics["map"] is None or metrics["map"]["w"] < 600:
            failures.append(f"map is too small: {metrics['map']}")
        if metrics["map"] and metrics["map"]["w"] < 0.6 * metrics["w"]:
            failures.append("map is narrower than 60 % of the window")
        if metrics["duplicateIds"]:
            failures.append(f"duplicate ids: {metrics['duplicateIds']}")

        text = page.evaluate("document.body.innerText").lower()
        for word in ("edit layout", "certainty", "cell size", "session", "path loss", "3d view"):
            if word in text:
                failures.append(f"removed concept still visible: {word!r}")

        page.screenshot(path=str(REPORTS / "v6_ui_map_1366.png"))
        for step in (2, 3, 4, 5):
            page.click(f'[data-step="{step}"]')
            page.wait_for_timeout(900)
            page.screenshot(path=str(REPORTS / f"v6_ui_step{step}_1366.png"))

        page.click("text=Wi-Fi networks")
        page.wait_for_timeout(1200)
        page.screenshot(path=str(REPORTS / "v6_ui_wifi_1366.png"))

        png = page.request.get(f"{base_url}/api/export/png")
        csv = page.request.get(f"{base_url}/api/export/csv")
        notes["exports"] = {
            "png": png.status,
            "png_bytes": len(png.body()),
            "csv": csv.status,
            "csv_header": csv.text().splitlines()[-1][:80] if csv.ok else None,
        }
        if not png.ok or png.body()[:4] != b"\x89PNG":
            failures.append("PNG export failed")
        if not csv.ok or "median_dbm" not in csv.text():
            failures.append("CSV export failed")

        browser.close()

    notes["console_errors"] = errors
    if errors:
        failures.append(f"{len(errors)} console errors: {errors[:3]}")

    print(json.dumps({"failures": failures, "notes": notes}, indent=1))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
