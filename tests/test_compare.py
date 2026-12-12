import contextlib
import io
import json
import sys
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

from support import bench, make_run


def result(label, median, memory=None, legacy=False):
    row = {
        "command": label if legacy else f"/bench/{label}",
        "median": median,
        "min": median,
        "stddev": 0.0,
    }
    if not legacy:
        row["name"] = label
    if memory is not None:
        row["memory_usage_byte" if legacy else "memory"] = memory
    return row


def make_complete_run(
    root,
    version,
    timestamp,
    cases,
    baselines=None,
    env_overrides=None,
    complete_overrides=None,
):
    return make_run(
        root,
        version,
        cases,
        baselines,
        env_overrides={"timestamp_utc": timestamp, **(env_overrides or {})},
        complete_overrides=complete_overrides,
    )


def compare_args(base=None, candidate=None, **options):
    return Namespace(
        base=base,
        candidate=candidate,
        metric=options.get("metric", "wall"),
        lang=options.get("lang"),
        case=options.get("case"),
        threshold=options.get("threshold"),
    )


class CompareTests(unittest.TestCase):
    def test_compare_hyperfine_2_reports_delta_change_ratio_and_memory(self):
        """Prevents same-version comparisons from omitting deltas and memory changes."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            base = make_complete_run(
                root,
                "2.x",
                "2026-11-14T000000Z",
                {"fake/case": [result("python", 1.0, 1048576)]},
                [result("python", 0.1)],
            )
            candidate = make_complete_run(
                root,
                "2.x",
                "2026-11-15T000000Z",
                {"fake/case": [result("python", 1.1, 1572864)]},
                [result("python", 0.1)],
            )
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                bench.cmd_compare(compare_args(str(base), str(candidate)))
            text = output.getvalue()
            self.assertIn("# Benchmark comparison", text)
            self.assertIn("+0.1000", text)
            self.assertIn("+10.0%", text)
            self.assertIn("1.10x", text)
            self.assertIn("1.0 -> 1.5 (+0.5)", text)
            self.assertIn("matched: 1", text)

    def test_compare_hyperfine_1_to_2_without_memory_column(self):
        """Prevents legacy command labels from breaking cross-format comparisons."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            base = make_complete_run(
                root,
                "1.x",
                "2026-11-14T000000Z",
                {"fake/case": [result("python", 2.0, legacy=True)]},
                [result("python", 0.5, legacy=True)],
            )
            candidate = make_complete_run(
                root,
                "2.x",
                "2026-11-15T000000Z",
                {"fake/case": [result("python", 1.5)]},
                [result("python", 0.5)],
            )
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                bench.cmd_compare(compare_args(str(base), str(candidate)))
            text = output.getvalue()
            self.assertIn("-0.5000", text)
            self.assertIn("-25.0%", text)
            self.assertIn("0.75x", text)
            self.assertNotIn("mem (MiB)", text)

    def test_compare_auto_selects_latest_two_complete_runs(self):
        """Prevents latest-run selection from relying on directory-name sorting."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            make_complete_run(
                root, "2.x", "2026-11-14T000000Z",
                {"fake/case": [result("python", 1.0)]},
            )
            legacy = make_complete_run(
                root, "legacy", "2026-11-13T000000Z",
                {"fake/case": [result("python", 1.1)]},
            )
            legacy.rename(root / "2026-11-14_legacy")
            legacy = root / "2026-11-14_legacy"
            environment_path = legacy / "environment.json"
            environment = json.loads(environment_path.read_text())
            environment.pop("timestamp_utc")
            environment["date"] = "2026-11-13"
            environment_path.write_text(json.dumps(environment) + "\n")
            complete_path = legacy / "complete.json"
            complete = json.loads(complete_path.read_text())
            complete.pop("timestamp_utc")
            complete_path.write_text(json.dumps(complete) + "\n")
            make_complete_run(
                root, "2.x", "2026-11-15T000000Z",
                {"fake/case": [result("python", 0.9)]},
            )
            with patch.object(bench, "RESULTS", root):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    bench.cmd_compare(compare_args())
            text = output.getvalue()
            self.assertIn("2026-11-14T000000Z_2.x", text)
            self.assertIn("2026-11-15T000000Z_2.x", text)
            self.assertNotIn("2026-11-14_legacy", text)
            self.assertIn("faster: 1", text)

    def test_compare_auto_selection_requires_two_runs(self):
        """Prevents automatic comparison from indexing fewer than two runs."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            make_complete_run(
                root, "2.x", "2026-11-14T000000Z",
                {"fake/case": [result("python", 1.0)]},
            )
            with patch.object(bench, "RESULTS", root):
                with self.assertRaisesRegex(SystemExit, "at least two complete runs"):
                    bench.cmd_compare(compare_args())

    def test_compare_rejects_a_single_explicit_directory(self):
        """Prevents ambiguous one-sided explicit run selection."""
        with self.assertRaisesRegex(SystemExit, "both base and candidate"):
            bench.cmd_compare(compare_args(base="/tmp/base"))

    def test_environment_timestamp_prefers_completion_marker(self):
        """Prevents the displayed timestamp from disagreeing with run ordering."""
        run = {
            "directory": Path("/tmp/run"),
            "environment": {"timestamp_utc": "environment-time"},
            "complete": {"timestamp_utc": "completion-time"},
        }
        self.assertEqual(bench._run_display_timestamp(run), "completion-time")
        run["complete"].pop("timestamp_utc")
        self.assertEqual(bench._run_display_timestamp(run), "environment-time")

    def test_arx_install_is_shown_only_when_nonempty(self):
        """Prevents empty Arx install metadata from cluttering the environment table."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            base = make_complete_run(
                root,
                "2.x",
                "2026-11-14T000000Z",
                {"fake/case": [result("python", 1.0)]},
                env_overrides={"arx_install": ""},
            )
            candidate = make_complete_run(
                root,
                "2.x",
                "2026-11-15T000000Z",
                {"fake/case": [result("python", 1.0)]},
                env_overrides={"arx_install": ""},
            )
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                bench.cmd_compare(compare_args(str(base), str(candidate)))
            self.assertNotIn("| arx_install |", output.getvalue())

            environment_path = candidate / "environment.json"
            environment = json.loads(environment_path.read_text())
            environment["arx_install"] = "arxlang==1.30.0"
            environment_path.write_text(json.dumps(environment) + "\n")
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                bench.cmd_compare(compare_args(str(base), str(candidate)))
            self.assertIn("| arx_install | - | arxlang==1.30.0 |", output.getvalue())

    def test_partial_languages_and_case_changes_are_unmatched_not_regressions(self):
        """Prevents added or removed implementations and cases from being regressions."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            base = make_complete_run(
                root,
                "2.x",
                "2026-11-14T000000Z",
                {
                    "fake/shared": [
                        result("c-O2", 1.0),
                        result("python", 2.0),
                    ],
                    "fake/removed": [result("python", 3.0)],
                },
            )
            candidate = make_complete_run(
                root,
                "2.x",
                "2026-11-15T000000Z",
                {
                    "fake/shared": [
                        result("c-O2", 1.0),
                        result("rust-O2", 1.5),
                    ],
                    "fake/added": [result("rust-O2", 2.0)],
                },
            )
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                bench.cmd_compare(
                    compare_args(
                        str(base),
                        str(candidate),
                        threshold=0,
                    )
                )
            text = output.getvalue()
            self.assertIn("only in base", text)
            self.assertIn("only in candidate", text)
            self.assertIn("matched: 1", text)
            self.assertIn("unmatched: 4", text)
            self.assertIn("regressed: 0", text)
            self.assertIn("| python | 2.0000 | - |", text)
            self.assertIn("| rust-O2 | - | 1.5000 |", text)

    def test_language_filters_match_families_and_implementation_labels(self):
        """Prevents language filters from excluding C and Rust implementation variants."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            rows = [
                result("arx-while", 1.0),
                result("c-O0", 1.1),
                result("c-O2", 1.2),
                result("c-O2-checked", 1.3),
                result("rust-O0", 1.4),
                result("rust-O2", 1.5),
            ]
            base = make_complete_run(
                root, "2.x", "2026-11-14T000000Z", {"fake/case": rows}
            )
            candidate = make_complete_run(
                root, "2.x", "2026-11-15T000000Z", {"fake/case": rows}
            )
            expected = {
                "c": {"c-O0", "c-O2", "c-O2-checked"},
                "arx,c": {"arx-while", "c-O0", "c-O2", "c-O2-checked"},
                "rust": {"rust-O0", "rust-O2"},
                "c-O2": {"c-O2", "c-O2-checked"},
                "arx-while": {"arx-while"},
            }
            for language_filter, included in expected.items():
                with self.subTest(lang=language_filter):
                    output = io.StringIO()
                    with contextlib.redirect_stdout(output):
                        bench.cmd_compare(
                            compare_args(
                                str(base),
                                str(candidate),
                                lang=language_filter,
                            )
                        )
                    text = output.getvalue()
                    for label in included:
                        self.assertIn(f"| {label} |", text)
                    for label in {row["name"] for row in rows} - included:
                        self.assertNotIn(f"| {label} |", text)

    def test_language_and_case_filters_and_unmatched_filter_error(self):
        """Prevents compare filters from silently selecting unrelated rows."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            base = make_complete_run(
                root,
                "2.x",
                "2026-11-14T000000Z",
                {
                    "fake/selected": [
                        result("arx-range", 1.0),
                        result("arx-old", 1.1),
                        result("python", 2.0),
                    ],
                    "fake/other": [result("arx", 3.0)],
                },
            )
            candidate = make_complete_run(
                root,
                "2.x",
                "2026-11-15T000000Z",
                {
                    "fake/selected": [
                        result("arx-range", 0.9),
                        result("arx-new", 0.8),
                        result("python", 2.0),
                    ],
                    "fake/other": [result("arx", 2.0)],
                },
            )
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                bench.cmd_compare(
                    compare_args(
                        str(base),
                        str(candidate),
                        lang="arx",
                        case="fake/selected",
                    )
                )
            text = output.getvalue()
            self.assertIn("fake/selected", text)
            self.assertNotIn("fake/other", text)
            self.assertIn("| arx-range |", text)
            self.assertIn("| arx-old |", text)
            self.assertIn("| arx-new |", text)
            self.assertNotIn("| python |", text)
            self.assertIn("only in base", text)
            self.assertIn("only in candidate", text)
            with self.assertRaisesRegex(SystemExit, "no cases or implementations"):
                bench.cmd_compare(
                    compare_args(
                        str(base),
                        str(candidate),
                        lang="julia",
                    )
                )
            with self.assertRaisesRegex(SystemExit, "no cases or implementations"):
                bench.cmd_compare(
                    compare_args(
                        str(base),
                        str(candidate),
                        case="missing",
                    )
                )

    def test_net_metric_subtracts_each_runs_baseline(self):
        """Prevents net comparisons from reusing one run's startup measurement."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            base = make_complete_run(
                root,
                "2.x",
                "2026-11-14T000000Z",
                {"fake/case": [result("python", 1.4)]},
                [result("python", 0.4)],
            )
            candidate = make_complete_run(
                root,
                "2.x",
                "2026-11-15T000000Z",
                {"fake/case": [result("python", 1.8)]},
                [result("python", 0.5)],
            )
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                bench.cmd_compare(
                    compare_args(str(base), str(candidate), metric="net")
                )
            text = output.getvalue()
            self.assertIn("| python | 1.0000 | 1.3000 | +0.3000 | +30.0% | 1.30x", text)
            self.assertNotIn("missing _baseline.json", text)

    def test_net_metric_warns_and_marks_missing_baselines(self):
        """Prevents net comparisons from treating absent baselines as zero."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            base = make_complete_run(
                root,
                "2.x",
                "2026-11-14T000000Z",
                {"fake/case": [result("python", 1.0)]},
                baselines=None,
            )
            candidate = make_complete_run(
                root,
                "2.x",
                "2026-11-15T000000Z",
                {"fake/case": [result("python", 1.1)]},
                [result("python", 0.1)],
            )
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                bench.cmd_compare(
                    compare_args(str(base), str(candidate), metric="net")
                )
            text = output.getvalue()
            self.assertIn("base run is missing _baseline.json", text)
            self.assertIn("## Warnings", text)
            self.assertIn("| python | - | 1.0000 | - | - | - | no baseline |", text)
            self.assertIn("- no baseline: 1", text)
            self.assertEqual(text.count("base has no startup baseline"), 0)

    def test_net_metric_warns_when_a_label_lacks_a_baseline(self):
        """Prevents labels without matching baseline families from getting net values."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            base = make_complete_run(
                root,
                "2.x",
                "2026-11-14T000000Z",
                {
                    "fake/case": [result("python", 1.0)],
                    "fake/second": [result("python", 1.2)],
                },
                [result("c-O2", 0.1)],
            )
            candidate = make_complete_run(
                root,
                "2.x",
                "2026-11-15T000000Z",
                {
                    "fake/case": [result("python", 1.1)],
                    "fake/second": [result("python", 1.3)],
                },
                [result("python", 0.1)],
            )
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                bench.cmd_compare(
                    compare_args(str(base), str(candidate), metric="net")
                )
            text = output.getvalue()
            self.assertIn("base has no startup baseline for family 'python'", text)
            self.assertEqual(text.count("base has no startup baseline for family 'python'"), 1)
            self.assertIn("| no baseline |", text)

    def test_threshold_zero_base_with_positive_candidate_is_unmeasurable(self):
        """Prevents a zero base value from being counted as an ordinary threshold pass."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            base = make_complete_run(
                root, "2.x", "2026-11-14T000000Z",
                {"fake/case": [result("python", 0.0), result("arx", 0.0)]},
            )
            candidate = make_complete_run(
                root, "2.x", "2026-11-15T000000Z",
                {"fake/case": [result("python", 0.5), result("arx", 0.0)]},
            )
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                bench.cmd_compare(
                    compare_args(str(base), str(candidate), threshold=5)
                )
            text = output.getvalue()
            self.assertIn("| n/a |", text)
            self.assertIn("| ok |", text)
            self.assertIn("percentage change is undefined for zero base value", text)
            self.assertIn("n/a: 1", text)
            self.assertIn("ok: 1", text)

    def test_zero_base_value_avoids_division_by_zero(self):
        """Prevents a zero baseline measurement from crashing ratio formatting."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            base = make_complete_run(
                root, "2.x", "2026-11-14T000000Z",
                {"fake/case": [result("python", 0.0)]},
            )
            candidate = make_complete_run(
                root, "2.x", "2026-11-15T000000Z",
                {"fake/case": [result("python", 0.5)]},
            )
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                bench.cmd_compare(compare_args(str(base), str(candidate)))
            self.assertIn("| python | 0.0000 | 0.5000 | +0.5000 | - | - | slower |", output.getvalue())

    def test_threshold_zero_and_exact_boundary_pass(self):
        """Prevents equality at a threshold from being classified as regression."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            base = make_complete_run(
                root, "2.x", "2026-11-14T000000Z",
                {"fake/case": [result("python", 100.0)]},
            )
            candidate = make_complete_run(
                root, "2.x", "2026-11-15T000000Z",
                {"fake/case": [result("python", 105.0)]},
            )
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                bench.cmd_compare(
                    compare_args(str(base), str(candidate), threshold=5)
                )
            self.assertIn("+5.0%", output.getvalue())
            self.assertIn("| ok |", output.getvalue())

            faster = make_complete_run(
                root,
                "2.x",
                "2026-11-16T000000Z",
                {"fake/case": [result("python", 99.0)]},
            )
            faster_output = io.StringIO()
            with contextlib.redirect_stdout(faster_output):
                bench.cmd_compare(
                    compare_args(str(base), str(faster), threshold=0)
                )
            self.assertIn("| improved |", faster_output.getvalue())

    def test_threshold_regression_prints_report_then_exits_one(self):
        """Prevents regressions from exiting before the complete report is printed."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            base = make_complete_run(
                root, "2.x", "2026-11-14T000000Z",
                {"fake/case": [result("python", 100.0)]},
            )
            candidate = make_complete_run(
                root, "2.x", "2026-11-15T000000Z",
                {"fake/case": [result("python", 106.0)]},
            )
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                with self.assertRaises(SystemExit) as raised:
                    bench.cmd_compare(
                        compare_args(str(base), str(candidate), threshold=5)
                    )
            self.assertEqual(raised.exception.code, 1)
            text = output.getvalue()
            self.assertIn("### Summary", text)
            self.assertIn("REGRESSION", text)
            self.assertIn("fake/case (python): +6.0%", text)

    def test_negative_threshold_is_rejected(self):
        """Prevents negative regression tolerances from creating confusing results."""
        with self.assertRaisesRegex(SystemExit, "greater than or equal to 0"):
            bench.cmd_compare(compare_args(threshold=-0.1))
        for threshold in (float("nan"), float("inf")):
            with self.subTest(threshold=threshold):
                with self.assertRaisesRegex(SystemExit, "threshold must be finite"):
                    bench.cmd_compare(compare_args(threshold=threshold))

    def test_environment_comparability_warnings(self):
        """Prevents environment changes and quick or dirty runs from going unnoticed."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            base = make_complete_run(
                root,
                "2.x",
                "2026-11-14T000000Z",
                {"fake/case": [result("python", 1.0)]},
                env_overrides={
                    "cpu": "CPU A",
                    "os": "OS A",
                    "harness_commit": "abc",
                    "harness_dirty": True,
                },
            )
            candidate = make_complete_run(
                root,
                "2.x-other",
                "2026-11-15T000000Z",
                {"fake/case": [result("python", 1.0)]},
                env_overrides={
                    "cpu": "CPU B",
                    "os": "OS B",
                    "harness_commit": "def",
                },
                complete_overrides={"quick": True},
            )
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                bench.cmd_compare(compare_args(str(base), str(candidate)))
            text = output.getvalue()
            self.assertIn("Warning: cpu differs", text)
            self.assertIn("Warning: os differs", text)
            self.assertIn("Warning: harness_commit differs", text)
            self.assertIn("harness_dirty: true", text)
            self.assertIn("quick run", text)
            self.assertIn("Hyperfine versions differ", text)
            self.assertLess(text.index("## Environment"), text.index("## Warnings"))
            self.assertLess(text.index("## Warnings"), text.index("## fake/case"))

    def test_incomplete_and_partial_runs_are_rejected(self):
        """Prevents incomplete or hidden partial data from being compared."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            partial = root / ".partial"
            partial.mkdir()
            (partial / "environment.json").write_text("{}")
            (partial / "complete.json").write_text('{"status":"complete"}')
            with self.assertRaisesRegex(SystemExit, "not a complete run"):
                bench.load_run(partial)

    def test_empty_and_corrupt_case_json_are_rejected_clearly(self):
        """Prevents malformed result files from causing opaque parser failures."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run = make_complete_run(
                root,
                "2.x",
                "2026-11-14T000000Z",
                {"fake/case": [result("python", 1.0)]},
            )
            case_path = run / "fake" / "case.json"
            case_path.write_text('{"results":[]}\n')
            with self.assertRaisesRegex(SystemExit, "non-empty results list"):
                bench.load_run(run)
            case_path.write_text("{bad json")
            with self.assertRaisesRegex(SystemExit, "could not read result JSON"):
                bench.load_run(run)

    def test_duplicate_labels_in_case_json_are_rejected(self):
        """Prevents ambiguous implementation rows from silently overwriting each other."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run = make_complete_run(
                root,
                "2.x",
                "2026-11-14T000000Z",
                {"fake/case": [result("python", 1.0), result("python", 1.1)]},
            )
            with self.assertRaisesRegex(SystemExit, "duplicate label 'python'"):
                bench.load_run(run)

    def test_result_validation_rejects_empty_nonfinite_and_negative_values(self):
        """Prevents invalid timings and labels from entering comparison calculations."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            empty_label = result("python", 1.0)
            empty_label.update({"command": "", "name": ""})
            invalid_values = (
                ("empty-label", empty_label, "invalid values"),
                ("nonfinite", result("python", float("nan")), "non-finite"),
                ("negative", result("python", -1.0), "negative median"),
            )
            for name, row, message in invalid_values:
                with self.subTest(name=name):
                    run = make_complete_run(
                        root,
                        "2.x",
                        f"2026-11-{14 + len(list(root.iterdir())):02d}T000000Z",
                        {"fake/case": [row]},
                    )
                    with self.assertRaisesRegex(SystemExit, message):
                        bench.load_run(run)

    def test_negative_zero_values_are_normalized_in_output(self):
        """Prevents negative zero from appearing in timing and memory formatting."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            base = make_complete_run(
                root, "2.x", "2026-11-14T000000Z",
                {"fake/case": [result("python", 0.0, 0.0)]},
            )
            candidate = make_complete_run(
                root, "2.x", "2026-11-15T000000Z",
                {"fake/case": [result("python", -0.0, -0.0)]},
            )
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                bench.cmd_compare(compare_args(str(base), str(candidate)))
            text = output.getvalue()
            self.assertNotIn("-0.0000", text)
            self.assertNotIn("-0.0%", text)
            self.assertNotIn("(-0.0)", text)
            self.assertIn("0.0 -> 0.0 (+0.0)", text)

    def test_tiny_negative_deltas_round_to_positive_zero(self):
        """Prevents rounded negative deltas from displaying as negative zero."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            base = make_complete_run(
                root,
                "2.x",
                "2026-11-14T000000Z",
                {"fake/case": [result("python", 0.1, 1048576)]},
            )
            candidate = make_complete_run(
                root,
                "2.x",
                "2026-11-15T000000Z",
                {"fake/case": [result("python", 0.09999, 1027604.48)]},
            )
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                bench.cmd_compare(compare_args(str(base), str(candidate)))
            text = output.getvalue()
            self.assertIn("+0.0000", text)
            self.assertIn("+0.0%", text)
            self.assertIn("(+0.0)", text)
            self.assertNotIn("-0.0000", text)
            self.assertNotIn("-0.0%", text)
            self.assertNotIn("(-0.0)", text)

    def test_main_parses_compare_arguments(self):
        """Prevents the compare parser from diverging from the command implementation."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            base = make_complete_run(
                root, "2.x", "2026-11-14T000000Z",
                {"fake/case": [result("c-O2", 1.0), result("python", 2.0)]},
            )
            candidate = make_complete_run(
                root, "2.x", "2026-11-15T000000Z",
                {"fake/case": [result("c-O2", 0.9), result("python", 2.0)]},
            )
            output = io.StringIO()
            with patch.object(bench, "RESULTS", root), patch.object(
                sys,
                "argv",
                [
                    "bench.py",
                    "compare",
                    str(base),
                    str(candidate),
                    "--lang",
                    "c",
                    "--threshold",
                    "5",
                ],
            ), contextlib.redirect_stdout(output):
                bench.main()
            self.assertIn("| c-O2 |", output.getvalue())
            self.assertNotIn("| python |", output.getvalue())

    def test_checked_in_runs_compare_as_a_real_data_smoke_test(self):
        """Prevents legacy checked-in runs from becoming unreadable by compare."""
        root = Path(__file__).resolve().parent.parent / "results"
        base = root / "2026-11-05_darwin-arm64_arx-1.27.0"
        candidate = root / "2026-11-09T211943Z_darwin-arm64_arx-1.28.0"
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            bench.cmd_compare(compare_args(str(base), str(candidate)))
        text = output.getvalue()
        self.assertIn("Warning: harness_commit differs", text)
        self.assertIn("fibonacci/recursive_35", text)
        self.assertIn("| arx |", text)
        self.assertIn("matched:", text)


if __name__ == "__main__":
    unittest.main()
