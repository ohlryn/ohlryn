"""Opt-in Chrome stress: build apps/report, then uv run --with playwright this file.

--url reuses an already opened report. --artifact/--data are read-only inputs;
local receipts/screenshots are written to --evidence-dir, never to the artifact.
--pair and --strategy select a chart with enough history for sustained paging.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlencode
from urllib.request import urlopen

from playwright.sync_api import sync_playwright
from test_multi_config import EXAMPLE, split_configs

from ohlryn.backtest.report_session import ReportSession
from ohlryn.cli import main


def hashes(root):
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in root.rglob("*")
        if p.is_file()
    }


def expose_charts(page):
    """Observe real chart APIs only in this test browser, without changing application files."""
    assets = Path(__file__).parents[1] / "ohlryn/backtest/report_static/assets"

    def route_handler(route):
        source = (assets / route.request.url.rsplit("/", 1)[1]).read_text()
        pattern = (
            r"([A-Za-z_$][\w$]*)\.panes\(\)\.forEach\("
            r"([A-Za-z_$][\w$]*)=>\2\.setPreserveEmptyPane\(!0\)\)"
        )

        def observe(match):
            chart = match.group(1)
            return (
                f"((globalThis.__reportCharts??=[]).includes({chart})||"
                f"globalThis.__reportCharts.push({chart}),{match.group(0)})"
            )

        source, count = re.subn(pattern, observe, source)
        assert count == 1, "update the test observer for the current compiled chart seam"
        route.fulfill(status=200, content_type="text/javascript", body=source)

    page.route("**/assets/index-*.js", route_handler)


def subplot_check(playwright, chromium, evidence):
    with TemporaryDirectory() as temp:
        root = Path(temp)
        configs, _ = split_configs(root)
        workspace = root / "workspace"
        shutil.copytree(EXAMPLE / "workspace", workspace)
        source = workspace / "strategies/crossover.py"
        source.write_text(
            source.read_text().replace(
                "    can_short = False",
                """    charts = {
        'main_plot': {'fast_ma': {'type': 'line'}},
        'sub_plots': {'a_slow': {'slow_ma': {'type': 'line'}},
                      'b_price': {'close': {'type': 'line'}}},
    }
    can_short = False""",
                1,
            )
        )
        for config in configs:
            doc = json.loads(config.read_text())
            doc["workspace"]["path"] = str(workspace)
            config.write_text(json.dumps(doc))
        flags = [
            "backtest",
            "--config",
            *map(str, configs),
            "--data",
            str(EXAMPLE / "data"),
            "--output",
            str(root / "runs"),
            "--run-id",
            "panes",
            "--no-report",
        ]
        # sync_playwright owns an event loop in this thread; production backtest owns its own.
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(main, flags).result() == 0
        with ReportSession(root / "runs/panes", data_dir=EXAMPLE / "data") as session:
            browser = playwright.chromium.launch(headless=True, executable_path=chromium)
            try:
                page = browser.new_page()
                expose_charts(page)
                page.goto(session.url + "?tab=strategy&pairs=DEMO%2FUSDT&strategies=crossover-spot")
                toggle = page.get_by_role("button", name="Toggle indicator slow_ma", exact=True)
                toggle.wait_for()

                def panes():
                    return page.evaluate(
                        "__reportCharts[0].panes().map(p=>p.getSeries().map(s=>s.options().title))"
                    )

                assert panes()[1:] == [["slow_ma"], ["close"]], panes()
                for _ in range(5):
                    toggle.click()
                    assert panes()[1:] == [[], ["close"]]
                    toggle.click()
                    assert panes()[1:] == [["slow_ma"], ["close"]], panes()
                page.screenshot(path=str(evidence / "subplots.png"), full_page=True)
                print(
                    "PASS: real application subplot indexes survive five hide/show cycles",
                    flush=True,
                )
            finally:
                browser.close()


def stress(playwright, url, chromium, evidence, steps, *, pair, strategy):
    def get(route, query=None):
        with urlopen(
            url + "api/" + route + ("?" + urlencode(query) if query else ""), timeout=600
        ) as response:
            assert response.status == 200
            return json.load(response)

    manifest = get("manifest")
    scope = {"pair": pair, "strategy": strategy, "limit": "1500"}
    assert any(
        c["pair"] == pair and c["strategy"] == strategy for c in manifest["pair_strategies"]
    ), "pair and strategy must identify a chart in the report"
    # Warm original receipts/analysis before timing repeated pages.
    first = get("candles", scope)
    assert first["data"] and not first["indicator_unavailable"]
    before = first["data"][0]["timestamp"]
    timings = []
    for _ in range(5):
        start = time.perf_counter()
        older = get("candles", {**scope, "before": before})
        timings.append(time.perf_counter() - start)
        assert older["data"] and older["data"][-1]["timestamp"] < before
    print("warm paging seconds:", [round(t, 4) for t in timings], flush=True)
    browser = playwright.chromium.launch(headless=True, executable_path=chromium)
    records, requests, pending, errors = [], [], set(), []
    peak_pending = 0
    try:
        page = browser.new_page(viewport={"width": 1400, "height": 1100})
        expose_charts(page)
        page.on("pageerror", lambda error: errors.append(error.stack))
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        page.on("crash", lambda: errors.append("renderer crash"))

        def started(request):
            nonlocal peak_pending
            if "/api/candles?" in request.url:
                pending.add(request)
                peak_pending = max(peak_pending, len(pending))
                requests.append(request.url.split("/api/")[1])

        page.on("request", started)
        page.on("requestfinished", lambda r: pending.discard(r))
        page.on("requestfailed", lambda r: pending.discard(r))
        cdp = page.context.new_cdp_session(page)
        cdp.send("Performance.enable")
        page.goto(url + "?" + urlencode({"tab": "strategy", "strategies": strategy}))
        chart = page.get_by_label(f"{pair} strategy chart")
        chart.locator("canvas").first.wait_for(timeout=120000)

        def sample(step):
            metrics = {m["name"]: m["value"] for m in cdp.send("Performance.getMetrics")["metrics"]}
            row = {
                "step": step,
                "requests": len(requests),
                "inflight": len(pending),
                "heap_MB": round(metrics["JSHeapUsedSize"] / 1e6, 1),
                "canvases": page.locator("canvas").count(),
                "chart_instances": page.evaluate("(__reportCharts??[]).length"),
            }
            row["ranges"] = page.evaluate(
                "(__reportCharts??[]).map(c=>({logical:c.timeScale().getVisibleLogicalRange(),time:c.timeScale().getVisibleRange(),data:c.panes()[0].getSeries()[0].data().length}))"
            )
            records.append(row)
            print(json.dumps(row), flush=True)

        sample(0)
        for step in range(steps):
            box = chart.bounding_box()
            assert box
            page.mouse.move(box["x"] + box["width"] * 0.08, box["y"] + box["height"] * 0.5)
            page.mouse.down()
            page.mouse.move(box["x"] + box["width"] * 0.98, box["y"] + box["height"] * 0.5, steps=3)
            page.mouse.up()
            if step % 50 == 0:
                sample(step + 1)
            assert not errors, errors
            assert records[-1]["heap_MB"] < 500, "stop before excessive test memory pressure"
        page.wait_for_timeout(10000)
        sample("idle")
        assert records[-1]["chart_instances"] == 2, "paging recreated chart instances"
        assert len(requests) >= 30, "continuous pan stalled instead of loading historical pages"
        assert peak_pending <= 2, "more than one pending request per chart"
        assert max(r["heap_MB"] for r in records) < 250, "continuous input allocation regressed"
        assert not errors, errors
        page.screenshot(path=str(evidence / "strategy-chart.png"), full_page=True)
    finally:
        (evidence / "stress.json").write_text(
            json.dumps(
                {
                    "records": records,
                    "warm_seconds": timings,
                    "requests": len(requests),
                    "unique_requests": len(set(requests)),
                    "peak_pending": peak_pending,
                    "errors": errors,
                },
                indent=2,
            )
        )
        browser.close()
    print("PASS: continuous in-flight pan, retained charts, bounded memory, no errors", flush=True)


def run():
    parser = argparse.ArgumentParser()
    parser.add_argument("--artifact", type=Path, required=True)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--workspace", type=Path)
    parser.add_argument("--url")
    parser.add_argument("--chromium")
    parser.add_argument("--pair", required=True)
    parser.add_argument("--strategy", required=True)
    parser.add_argument("--steps", type=int, default=500)
    parser.add_argument(
        "--evidence-dir", type=Path, default=Path("/tmp/ohlryn-report-scroll-fixed")
    )
    args = parser.parse_args()
    args.evidence_dir.mkdir(exist_ok=True, parents=True)
    before = hashes(args.artifact)
    with sync_playwright() as playwright:
        subplot_check(playwright, args.chromium, args.evidence_dir)
        if args.url:
            stress(
                playwright,
                args.url,
                args.chromium,
                args.evidence_dir,
                args.steps,
                pair=args.pair,
                strategy=args.strategy,
            )
        else:
            with ReportSession(
                args.artifact, data_dir=args.data, workspace=args.workspace
            ) as session:
                stress(
                    playwright,
                    session.url,
                    args.chromium,
                    args.evidence_dir,
                    args.steps,
                    pair=args.pair,
                    strategy=args.strategy,
                )
    assert hashes(args.artifact) == before, "viewer changed original artifact"


if __name__ == "__main__":
    run()
