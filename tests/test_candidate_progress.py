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
    assert "Done in 0s · Local backtest verified" in output.getvalue()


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


def test_the_table_marks_an_unavailable_metric_without_inventing_zero():
    from ohlryn.application.live.operator_summary import performance_table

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
    assert performance_table([(None, summary)], indent="") == [
        "Period  Days  Trades  Return  CAGR  MDD",
        "n/a      n/a       0     n/a   n/a  n/a",
        "MDD n/a: no equity",
    ]
    assert performance_table([(None, None)], indent="")[1] == "(no saved run summary)"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (27.1049, "27.10%"),
        (-27.4026149061, "-27.40%"),
        (999.994, "999.99%"),
        (1_000.0, "11.0x"),
        (9_800.0, "99.0x"),
        (2_074_086.58, "20,742x"),
    ],
)
def test_a_return_reads_in_percent_until_it_is_a_multiple(value, expected):
    from ohlryn.application.live.operator_summary import total_return

    assert total_return(value) == expected


def test_numbers_digests_and_moments_read_the_same_everywhere():
    from ohlryn.application.live.operator_summary import count, moment, percent, short_digest

    assert count(7944) == "7,944"
    assert percent(1234.5) == "1,234.50%"
    assert short_digest("0f665c8b1e651bc3e2d5") == "0f665c8b1e65"
    assert short_digest("0f665c8b1e651bc3e2d5", verbose=True) == "0f665c8b1e651bc3e2d5"
    assert moment("2026-10-16T21:32:47.349163+00:00") == "2026-10-16 21:32 UTC"
    assert moment("2026-10-16T21:38:22Z") == "2026-10-16 21:38 UTC"
    assert moment("2026-10-17T06:38:22+09:00") == "2026-10-16 21:38 UTC"
    assert moment("not a time") == "not a time"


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


def _summary(cagr, mdd, trades):
    return {
        "period": {"start": "2026-05-15T00:00:00+00:00", "end": "2026-10-12T00:00:00+00:00"},
        "reports": [
            {
                "definition_id": "growth-profile",
                "definition_version": 1,
                "metrics": {"cagr": {"unit": "percent", "state": "present", "value": cagr}},
            },
            {
                "definition_id": "generic-summary",
                "definition_version": 1,
                "metrics": {
                    "mtm_mdd": {"unit": "percent", "state": "present", "value": mdd},
                    "trade_count": {"unit": "count", "state": "present", "value": trades},
                },
            },
        ],
    }


def test_cli_completion_leads_with_the_verdict_then_the_backtest_then_what_next(
    tmp_path, monkeypatch, capsys
):
    from ohlryn.application.live.build_candidate import BuiltCandidate
    from ohlryn.cli import main

    bot = SimpleNamespace(is_local=False, server="prod", candidate_root=tmp_path)
    manifest = SimpleNamespace(bot=lambda _name: bot, server=lambda _name: object())
    monkeypatch.setattr(
        "ohlryn.application.live.deploy.load_deploy_manifest", lambda _path: manifest
    )
    local = {"data_digest": "local-digest", "files": {"one": "abc", "two": "def"}}
    server_inputs = {"data_digest": "server-digest", "files": {"one": "abc", "two": "xyz"}}

    def build(_bot, *, server, progress, **_options):
        progress.start(1, "Checking target environment")
        progress.done(1, "engine wheel reused", engine_wheel="reused")
        return BuiltCandidate(
            "capsule-digest", "candidate-digest", _summary(12, -8, 1234), local, server_inputs
        )

    monkeypatch.setattr("ohlryn.application.live.build_candidate.build_candidate_for_bot", build)
    manifest_path = tmp_path / "deploy.toml"
    argv = ["build-candidate", "--deploy", str(manifest_path), "--bot", "demo"]
    assert main(argv) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[1].startswith("Candidate ready (not deployed) · built in ")
    assert lines[1].endswith(" · candidate-di")
    assert lines[2:] == [
        "Verification backtest (local; a check, not a forecast):",
        "  Period                    Days  Trades  Return    CAGR     MDD",
        "  2026-05-15 -> 2026-10-12   150   1,234     n/a  12.00%  -8.00%",
        f"Next: ohlryn deploy apply --deploy {manifest_path} --bot demo "
        "--candidate candidate-digest",
        f"Optional preview: ohlryn deploy plan --deploy {manifest_path} --bot demo "
        "--candidate candidate-digest",
    ]

    assert main([*argv, "--verbose"]) == 0
    verbose = capsys.readouterr().out
    assert "Candidate: candidate-digest\n" in verbose
    assert "Capsule: capsule-digest\n" in verbose
    assert "  Local: 2 files · local-digest\n" in verbose
    assert "  Normal: 1 of 2 files differ" in verbose
    assert "Full report metrics:" in verbose
    assert "cagr: 12 percent" in verbose

    # Files that exist on one side only are worth a look by default.
    server_inputs = {"data_digest": "server-digest", "files": {"one": "abc"}}
    assert main(argv) == 0
    assert "  Check: 1 of 2 files exist on only one side" in capsys.readouterr().out

    records = sorted((tmp_path / "build-records").iterdir())
    assert len(records) == 3
    record = json.loads(records[0].read_text())
    assert record["kind"] == "candidate-build-record"
    assert record["status"] == "succeeded"
    assert record["candidate_digest"] == "candidate-digest"
    assert record["stages"] == [
        {
            "stage": 1,
            "name": "Prepare capsules",
            "seconds": record["stages"][0]["seconds"],
            "detail": "engine wheel reused",
            "outcome": {"engine_wheel": "reused"},
        }
    ]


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
    (record,) = (tmp_path / "build-records").iterdir()
    failed = json.loads(record.read_text())
    assert (failed["status"], failed["candidate_digest"]) == ("failed", None)
    assert failed["failure"]["stage"] == 3
    assert failed["failure"]["reason"] == "BTC/USDT 1h: missing candle"


def test_a_build_record_that_cannot_be_written_does_not_fail_the_build(
    tmp_path, monkeypatch, capsys
):
    from ohlryn.application.live.build_candidate import BuiltCandidate
    from ohlryn.cli import main

    bot = SimpleNamespace(is_local=True, candidate_root=tmp_path)
    manifest = SimpleNamespace(bot=lambda _name: bot)
    monkeypatch.setattr(
        "ohlryn.application.live.deploy.load_deploy_manifest", lambda _path: manifest
    )

    def build(_bot, *, progress, **_options):
        progress.start(1, "Checking target environment")
        return BuiltCandidate("capsule", "candidate", _summary(1, -1, 1))

    monkeypatch.setattr("ohlryn.application.live.build_candidate.build_candidate_for_bot", build)
    # A file where the record directory belongs: the record cannot be written.
    (tmp_path / "build-records").write_text("not a directory")

    argv = ["build-candidate", "--deploy", str(tmp_path / "deploy.toml"), "--bot", "demo"]
    assert main(argv) == 0
    captured = capsys.readouterr()
    assert "build record not kept:" in captured.err
    assert "Candidate ready (not deployed)" in captured.out
