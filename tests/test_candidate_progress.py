"""Operator-visible candidate progress and private child event transport."""

import io
import json
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from ohlryn.application.live.candidate_progress import CandidateProgress, run_streamed


def test_redirected_progress_has_five_ordered_stages_and_sparse_updates():
    output = io.StringIO()
    progress = CandidateProgress("demo", stream=output, tty=False)
    progress.start(1, "Checking target environment")
    progress.done(1, "Target environment checked")
    progress.start(2, "Checking existing local inputs")
    for index in range(1, 37):
        progress.event(
            {
                "stage": "data",
                "location": "local",
                "activity": "BTC/USDT 1h",
                "current": index,
                "total": 36,
                "status": "existing",
            }
        )
    progress.done(2, "36/36 existing, no download")
    progress.start(3, "Running simulation")
    progress.event(
        {
            "stage": "backtest",
            "location": "local",
            "activity": "Running backtest simulation",
            "current": 63,
            "total": 100,
            "status": "running",
        }
    )
    progress.done(3, "Local backtest verified")
    progress.start(4, "Checking server data")
    progress.done(4, "Server data and imports verified")
    progress.start(5, "Sealing local candidate")
    progress.done(5, "Candidate sealed")
    lines = output.getvalue().splitlines()
    assert all(f"[{n}/5]" in output.getvalue() for n in range(1, 6))
    assert len(lines) < 25
    assert "BTC/USDT" not in output.getvalue()
    assert "\x1b" not in output.getvalue()


def test_tty_clears_temporary_detail_and_keeps_finished_stage():
    output = io.StringIO()
    progress = CandidateProgress("demo", stream=output, tty=True)
    progress.start(3, "Running simulation")
    progress.event(
        {
            "stage": "backtest",
            "location": "local",
            "activity": "Running backtest simulation",
            "current": 10,
            "total": 100,
            "status": "running",
        }
    )
    progress.last_print = 0
    progress.log("Building wheel...")
    progress.done(3, "Local backtest verified")
    assert "\r" in output.getvalue()
    assert "\x1b[1A" in output.getvalue()
    assert "[3/5] Run local backtest" in output.getvalue()
    assert "Done · Local backtest verified" in output.getvalue()
    assert "elapsed" in output.getvalue().splitlines()[-1]


@pytest.mark.parametrize("tty", [True, False])
def test_a_tools_own_output_shows_only_with_verbose(tty):
    """git's and uv's lines are not progress: they appear with --verbose only."""

    quiet, verbose = io.StringIO(), io.StringIO()
    for stream, wanted in ((quiet, False), (verbose, True)):
        progress = CandidateProgress("demo", stream=stream, tty=tty, verbose=wanted)
        progress.start(1, "Resolving installed engine")
        progress.last_print = 0
        progress.log("remote: Enumerating objects: 1055, done.\n")
        progress.done(1, "capsules prepared")
    assert "Enumerating objects" not in quiet.getvalue()
    assert "remote: Enumerating objects: 1055, done." in verbose.getvalue()


def test_verbose_lines_say_how_far_into_the_stage_they_came():
    import re

    output = io.StringIO()
    progress = CandidateProgress("demo", stream=output, tty=False, verbose=True)
    progress.start(4, "Verify target")
    progress.event(
        {"location": "local", "activity": "Shipping capsule to server", "status": "step"}
    )
    assert re.search(
        r"^  +\d+\.\ds local: Shipping capsule to server · step$", output.getvalue(), re.M
    )


def test_tty_failure_is_explicit():
    output = io.StringIO()
    progress = CandidateProgress("demo", stream=output, tty=True)
    progress.start(3, "Running simulation")
    progress.fail(3, "local", "BTC/USDT 1h: missing candle\nsecond line")
    lines = output.getvalue().split("\n")
    start = next(i for i, line in enumerate(lines) if "Failed at" in line)
    assert lines[start].endswith("Failed at [3/5] Run local backtest (local)")
    assert lines[start + 1 : start + 6] == [
        "  Cause: BTC/USDT 1h: missing candle",
        "         second line",
        "  Running bot: unchanged; no candidate was sealed and nothing was deployed",
        "  Next: fix the cause above and run build-candidate again",
        "        --verbose shows each command's own output",
    ]


def test_verbose_shows_per_series_detail():
    output = io.StringIO()
    progress = CandidateProgress("demo", stream=output, tty=False, verbose=True)
    progress.start(4, "Checking server data")
    progress.event(
        {
            "stage": "data",
            "location": "server",
            "activity": "BTC/USDT 1h",
            "current": 1,
            "total": 2,
            "status": "updated",
        }
    )
    assert "server: BTC/USDT 1h · updated" in output.getvalue()


def test_streamed_child_keeps_json_stdout_and_reports_live_stderr():
    events = []
    script = (
        "import json,sys; "
        "print('ohlryn-progress:' + json.dumps("
        "{'stage':'data','location':'server','activity':'BTC/USDT 1h',"
        "'current':1,'total':1,'status':'updated'}), file=sys.stderr, flush=True); "
        "print(json.dumps({'data_digest':'abc'}))"
    )
    result = run_streamed([sys.executable, "-c", script], events.append)
    assert json.loads(result.stdout) == {"data_digest": "abc"}
    assert events == [
        {
            "stage": "data",
            "location": "server",
            "activity": "BTC/USDT 1h",
            "current": 1,
            "total": 1,
            "status": "updated",
        }
    ]


def test_streamed_child_passes_diagnostics_to_temporary_display():
    logs = []
    script = "import sys; print('Building wheel...', file=sys.stderr, flush=True)"
    run_streamed([sys.executable, "-c", script], lambda event: None, log=logs.append)
    assert logs == ["Building wheel...\n"]


def test_compact_performance_marks_unavailable_metric_without_inventing_zero():
    from ohlryn.application.live.operator_summary import compact_performance_lines

    summary = {
        "reports": [
            {
                "definition_id": "generic-summary",
                "metrics": {
                    "mtm_mdd": {"state": "undefined", "reason": "no equity", "value": None},
                    "trade_count": {"state": "present", "value": 0, "unit": "count"},
                },
            }
        ]
    }
    assert compact_performance_lines(summary) == [
        "Performance: CAGR n/a  |  MDD n/a (no equity)  |  Trades 0",
        "(a verification run over this period, not a performance evaluation)",
    ]


def test_compact_performance_reads_two_decimals_a_period_in_days_and_its_return():
    from ohlryn.application.live.operator_summary import compact_performance_lines

    def present(value, unit):
        return {"state": "present", "value": value, "unit": unit}

    summary = {
        "period": {"start": "2026-05-15T00:00:00+00:00", "end": "2026-10-12T00:00:00+00:00"},
        "reports": [
            {
                "definition_id": "growth-profile",
                "metrics": {"cagr": present(79.6309948027, "percent")},
            },
            {
                "definition_id": "generic-summary",
                "metrics": {
                    "roi": present(27.1049, "percent"),
                    "mtm_mdd": present(-27.4026149061, "percent"),
                    "trade_count": present(518, "count"),
                },
            },
        ],
    }
    assert compact_performance_lines(summary, indent="  ") == [
        "  Period: 2026-05-15 to 2026-10-12 (150 days)",
        "  Performance: Return 27.10%  |  CAGR 79.63%  |  MDD -27.40%  |  Trades 518",
        "  (a verification run over this period, not a performance evaluation)",
    ]


@pytest.mark.parametrize(
    ("server_files", "expected"),
    [
        ({"a": "1", "b": "2"}, "Same files and contents on both sides"),
        ({"a": "1", "b": "9"}, "Normal: 1 of 2 files differ; each side refreshes its own copy"),
        ({"a": "1"}, "Check: 1 of 2 files exist on only one side"),
    ],
)
def test_the_data_line_says_whether_local_and_server_differing_matters(server_files, expected):
    from ohlryn.application.live.operator_summary import data_relation_line

    line = data_relation_line({"files": {"a": "1", "b": "2"}}, {"files": server_files})
    assert line.startswith(expected)


def test_streamed_child_failure_keeps_location_and_reason():
    script = (
        "import sys; print('candidate-data error: BTC/USDT 1h: missing', "
        "file=sys.stderr, flush=True); sys.exit(2)"
    )
    with pytest.raises(subprocess.CalledProcessError, match="BTC/USDT 1h: missing"):
        run_streamed([sys.executable, "-c", script], lambda event: None)


def test_streamed_child_timeout_survives_early_stderr_eof():
    script = "import os,time; os.close(2); time.sleep(2)"
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        run_streamed([sys.executable, "-c", script], lambda event: None, timeout=0.2)
    assert time.monotonic() - started < 1.5


def test_streamed_child_non_utf8_stderr_does_not_stall():
    script = "import os; os.write(2, b'\\xff\\n')"
    result = run_streamed([sys.executable, "-c", script], lambda event: None, timeout=1)
    assert "�" in result.stderr


def test_cli_completion_shows_key_metrics_data_and_next_plan(tmp_path, monkeypatch, capsys):
    from ohlryn.application.live.build_candidate import BuiltCandidate
    from ohlryn.cli import main

    bot = SimpleNamespace(is_local=True, candidate_root=tmp_path)
    manifest = SimpleNamespace(bot=lambda _name: bot)
    monkeypatch.setattr(
        "ohlryn.application.live.deploy.load_deploy_manifest", lambda _path: manifest
    )
    monkeypatch.setattr(
        "ohlryn.application.live.build_candidate.build_candidate_for_bot",
        lambda _bot, *, server, progress, **_options: BuiltCandidate(
            "capsule-digest",
            "candidate-digest",
            {
                "reports": [
                    {
                        "definition_id": "growth-profile",
                        "definition_version": 1,
                        "metrics": {"cagr": {"unit": "percent", "state": "present", "value": 12}},
                    },
                    {
                        "definition_id": "generic-summary",
                        "definition_version": 1,
                        "metrics": {
                            "mtm_mdd": {"unit": "percent", "state": "present", "value": -8},
                            "trade_count": {"unit": "count", "state": "present", "value": 42},
                        },
                    },
                ]
            },
            {"data_digest": "local-digest", "files": {"one": "abc"}},
        ),
    )
    argv = ["build-candidate", "--deploy", str(tmp_path / "deploy.toml"), "--bot", "demo"]
    assert main(argv) == 0
    captured = capsys.readouterr()
    assert "Candidate ready (not deployed) · built in " in captured.out
    assert "Candidate: candidate-di\n" in captured.out
    assert "--candidate candidate-digest" in captured.out
    assert "Local: 1 files · local-diges" in captured.out
    assert "CAGR 12%  |  MDD -8%  |  Trades 42" in captured.out
    assert "not deployed" in captured.out
    assert "deploy plan" in captured.out
    assert "Next: ohlryn deploy apply" in captured.out
    assert "Optional preview: ohlryn deploy plan" in captured.out
    assert "report growth-profile" not in captured.out
    assert "ohlryn-progress:" not in captured.out

    assert main([*argv, "--verbose"]) == 0
    verbose = capsys.readouterr().out
    assert "Full report metrics:" in verbose
    assert "cagr: 12 percent" in verbose


def test_cli_failure_names_stage_and_refuses_seal(tmp_path, monkeypatch, capsys):
    from ohlryn.application.live.errors import LiveConfigError
    from ohlryn.cli import main

    bot = SimpleNamespace(is_local=True, candidate_root=tmp_path)
    manifest = SimpleNamespace(bot=lambda _name: bot)
    monkeypatch.setattr(
        "ohlryn.application.live.deploy.load_deploy_manifest", lambda _path: manifest
    )

    def fail(_bot, *, server, progress, **_options):
        progress.start(3, "Running local backtest")
        raise LiveConfigError("BTC/USDT 1h: missing candle")

    monkeypatch.setattr("ohlryn.application.live.build_candidate.build_candidate_for_bot", fail)
    argv = ["build-candidate", "--deploy", str(tmp_path / "deploy.toml"), "--bot", "demo"]
    assert main(argv) == 2
    captured = capsys.readouterr()
    assert "Failed at [3/5] Run local backtest (local)" in captured.err
    assert "  Cause: BTC/USDT 1h: missing candle" in captured.err
    assert "nothing was deployed" in captured.err
    assert "candidate candidate-digest" not in captured.out
