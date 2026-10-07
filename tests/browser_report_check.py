"""Opt-in real-browser regression: uv run --with playwright python tests/browser_report_check.py.

Build apps/report first. The default uses deterministic guide inputs; --artifact
and --data inspect an existing run read-only. Screenshots stay in --evidence-dir.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import shutil
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlencode
from urllib.request import urlopen

from playwright.sync_api import sync_playwright
from test_multi_config import EXAMPLE, split_configs

from ohlryn.backtest.report_session import ReportSession
from ohlryn.cli import main


def hashes(root: Path) -> dict[str, str]:
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in root.rglob("*")
        if p.is_file()
    }


def check(
    artifact: Path, data: Path, chromium: str | None, evidence: Path, workspace: Path | None = None
) -> None:
    before = hashes(artifact)
    evidence.mkdir(parents=True, exist_ok=True)
    with ReportSession(artifact, data_dir=data, workspace=workspace) as session:

        def get(route, scope=None):
            with urlopen(
                session.url + "api/" + route + ("?" + urlencode(scope) if scope else "")
            ) as response:
                assert response.status == 200
                return json.load(response)

        manifest = get("manifest")
        charts = manifest["pair_strategies"]
        indicator_counts = []
        for chart in charts:
            candles = get("candles", chart)
            assert candles["data"]
            declarations = candles.get("charts", {})
            names = [
                *declarations.get("main_plot", {}),
                *(name for pane in declarations.get("sub_plots", {}).values() for name in pane),
            ]
            if workspace:
                assert names, candles.get("indicator_unavailable")
                assert not candles.get("indicator_unavailable"), candles
            for name in names:
                assert any(row.get(name) is not None for row in candles["data"]), name
            indicator_counts.append(len(names))
            if candles.get("has_more"):
                earlier = get("candles", {**chart, "before": candles["data"][0]["timestamp"]})
                assert earlier["data"]
                assert earlier["data"][-1]["timestamp"] < candles["data"][0]["timestamp"]
                for name in names:
                    assert name in earlier["data"][-1] or name in candles.get(
                        "indicator_unavailable", {}
                    )
        get("summary")
        print("HTTP price/summary checks", flush=True)
        full_mdd = get("mdd")
        assert len(full_mdd["points"]) <= 2000
        first, last = full_mdd["points"][0]["timestamp"], full_mdd["points"][-1]["timestamp"]
        pair, strategy = charts[0]["pair"], charts[0]["strategy"]
        scopes = [
            {"pairs": pair},
            {"strategies": strategy},
            {"pairs": pair, "strategies": strategy},
        ]
        for scope in scopes:
            summary, equity, trades = (
                get("summary", scope),
                get("equity", scope),
                get("export", scope)["trades"],
            )
            if summary["curve_basis"] == "canonical_account":
                continue
            assert equity["state"] == "present"
            assert summary["trade_count"] == len(trades)
            initial = session.projection.spec["account"]["initial_cash"]
            pnl = sum(t["pnl"] for t in trades)
            assert math.isclose(equity["points"][-1]["equity"], initial + pnl, abs_tol=1e-5)
            assert math.isclose(summary["roi"], pnl / initial * 100, abs_tol=1e-7)
            assert math.isclose(get("mdd", scope)["max_drawdown_pct"], summary["mdd"], abs_tol=1e-7)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, executable_path=chromium)
            try:
                page = browser.new_page(viewport={"width": 1600, "height": 1100})
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.on(
                    "console",
                    lambda message: (
                        errors.append(message.text) if message.type == "error" else None
                    ),
                )
                page.set_default_timeout(120_000)
                page.goto(session.url)
                page.get_by_role("heading", name="MDD Analysis").wait_for()
                chart = page.get_by_label("Asset value and drawdown chart")
                chart.wait_for()

                left = datetime.fromisoformat(first).timestamp()
                right = datetime.fromisoformat(last).timestamp()

                def full_range():
                    page.wait_for_function(
                        "([a,b]) => { const e=document.querySelector('.mdd-chart'); "
                        "return e && Number(e.dataset.visibleFrom)<=a "
                        "&& Number(e.dataset.visibleTo)>=b }",
                        arg=[left, right],
                    )

                full_range()
                page.screenshot(path=str(evidence / "overview.png"), full_page=True)
                page.set_viewport_size({"width": 900, "height": 1000})
                full_range()
                page.get_by_label("Display timezone").select_option("Asia/Seoul")
                full_range()
                # Direct chart zoom must also reset when no episode is selected.
                chart.scroll_into_view_if_needed()
                box = chart.bounding_box()
                assert box is not None
                page.mouse.move(box["x"] + box["width"] * 0.6, box["y"] + box["height"] * 0.4)
                page.mouse.wheel(0, -500)
                page.wait_for_function(
                    "a => { const e=document.querySelector('.mdd-chart'); "
                    "return Number(e.dataset.visibleFrom)>=a }",
                    arg=left + 60,
                )
                page.get_by_role("button", name="Full range", exact=True).click()
                full_range()
                # Focus an episode, then restore the complete data window.
                views = page.get_by_role("button", name="View MDD period", exact=False)
                if views.count():
                    views.first.click()
                    page.get_by_role("button", name="Full range", exact=True).click()
                    full_range()
                for mode in ("lowest", "trade", "equity"):
                    with page.expect_response(
                        lambda r, mode=mode: "/api/mdd?" in r.url and "mode=" + mode in r.url
                    ) as response:
                        page.get_by_label("MDD mode").select_option(mode)
                    assert response.value.status == 200
                    page.wait_for_selector(".mdd-panel:not(.pending) .mdd-chart")
                for scope in scopes:
                    page.get_by_role("button", name="All pairs", exact=True).click()
                    page.get_by_role("button", name="All strategies", exact=True).click()
                    if "pairs" in scope:
                        page.get_by_role("button", name="Toggle pair " + pair, exact=True).click()
                    if "strategies" in scope:
                        page.get_by_role(
                            "button", name="Toggle strategy " + strategy, exact=True
                        ).click()
                    page.get_by_label("Updating report").wait_for(state="hidden")
                    page.wait_for_selector(".mdd-panel:not(.pending) .mdd-chart")
                    assert page.get_by_label("Accounting and availability").inner_text()
                print("Browser filter/mode checks", flush=True)
                page.screenshot(path=str(evidence / "selection.png"), full_page=True)
                page.get_by_role("button", name="All pairs", exact=True).click()
                page.get_by_role("button", name="All strategies", exact=True).click()
                page.get_by_label("Updating report").wait_for(state="hidden")
                page.wait_for_selector(".mdd-panel:not(.pending) .mdd-chart")
                full_range()
                page.get_by_role("heading", name="Trades (net PnL)").locator(
                    "xpath=ancestor::section"
                ).locator("tbody tr").first.click()
                page.get_by_role("button", name="View price chart", exact=True).click()
                page.wait_for_selector(".candle-chart canvas")
                toggles = page.get_by_role("button", name="Toggle indicator", exact=False)
                if any(indicator_counts):
                    toggles.first.wait_for()
                    assert toggles.count() >= 2
                    first_toggle = toggles.first
                    assert first_toggle.get_attribute("aria-pressed") == "true"
                    first_toggle.click()
                    assert first_toggle.get_attribute("aria-pressed") == "false"
                    first_toggle.click()
                    assert first_toggle.get_attribute("aria-pressed") == "true"
                page.screenshot(path=str(evidence / "strategy.png"), full_page=True)
                if workspace and any(c["strategy"] == "grid" for c in charts):
                    page.get_by_role("button", name="All pairs", exact=True).click()
                    page.get_by_role("button", name="All strategies", exact=True).click()
                    page.get_by_role("button", name="Toggle strategy grid", exact=True).click()
                    page.get_by_label("Updating report").wait_for(state="hidden")
                    page.get_by_role(
                        "button", name="Toggle indicator sma", exact=False
                    ).first.wait_for()
                    assert page.get_by_role(
                        "button", name="Toggle indicator grid_", exact=False
                    ).count()
                    page.screenshot(path=str(evidence / "grid.png"), full_page=True)
                assert not errors, errors
            finally:
                browser.close()
        print(
            f"PASS: {len(charts)} price charts; full range/resize/timezone/modes; "
            "3 filter reconciliations/roundtrip; trade price navigation; "
            "indicator values/toggles; no browser errors"
        )
    assert hashes(artifact) == before, "viewer changed artifact"


def run():
    parser = argparse.ArgumentParser()
    parser.add_argument("--artifact", type=Path)
    parser.add_argument("--data", type=Path)
    parser.add_argument("--chromium")
    parser.add_argument("--workspace", type=Path)
    parser.add_argument("--evidence-dir", type=Path, default=Path("/tmp/ohlryn-report-browser"))
    args = parser.parse_args()
    if args.artifact:
        if not args.data:
            parser.error("--artifact requires --data")
        check(args.artifact, args.data, args.chromium, args.evidence_dir, args.workspace)
    else:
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
        'main_plot': {'fast_ma': {'type': 'line', 'color': 'blue'}},
        'sub_plots': {'slow': {'slow_ma': {'type': 'scatter', 'color': 'orange'}}},
    }
    can_short = False""",
                    1,
                )
            )
            for config in configs:
                document = json.loads(config.read_text())
                document["workspace"]["path"] = str(workspace)
                config.write_text(json.dumps(document))
            assert (
                main(
                    [
                        "backtest",
                        "--config",
                        *map(str, configs),
                        "--data",
                        str(EXAMPLE / "data"),
                        "--output",
                        str(root / "runs"),
                        "--run-id",
                        "browser",
                        "--no-report",
                    ]
                )
                == 0
            )
            check(root / "runs/browser", EXAMPLE / "data", args.chromium, args.evidence_dir)


if __name__ == "__main__":
    run()
