import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "harness"))
import bench  # noqa: E402


def write_hyperfine_1(path, rows):
    payload = {"results": []}
    for row in rows:
        times = row.get("times", [row["median"]])
        memory = row.get("memory_usage_byte")
        result = {
            "command": row["command"],
            "mean": row.get("mean", row["median"]),
            "stddev": row.get("stddev", 0.0),
            "median": row["median"],
            "min": row["min"],
            "max": row.get("max", max(times)),
            "user": row.get("user", row.get("mean", row["median"])),
            "system": row.get("system", 0.0),
            "times": times,
            "exit_codes": row.get("exit_codes", [0] * len(times)),
        }
        if memory is not None:
            result["memory_usage_byte"] = memory if isinstance(memory, list) else [memory]
        payload["results"].append(result)
    path.write_text(json.dumps(payload) + "\n")


def write_hyperfine_2(path, rows):
    payload = {
        "schema_version": 2,
        "metadata": {
            "hyperfine_version": "2.0.0",
            "start_time": "2026-11-14T00:00:00Z",
            "platform": {"os": "Darwin", "architecture": "arm64"},
        },
        "primary_metric": "time_wall_clock",
        "results": [],
    }
    for row in rows:
        measurements = row.get("measurements")
        if measurements is None:
            measurements = [{"time_wall_clock": row["median"]} for _ in range(3)]
            if "memory" in row:
                for measurement in measurements:
                    measurement["memory_peak_resident"] = row["memory"]
        result = {
            "command": row["command"],
            "name": row["name"],
            "measurements": measurements,
            "summary": {
                "time_wall_clock": {
                    "mean": row.get("mean", row["median"]),
                    "median": row["median"],
                    "min": row["min"],
                    "stddev": row.get("stddev", 0.0),
                    "max": row.get("max", row["median"]),
                }
            },
        }
        if "memory" in row:
            result["summary"]["memory_peak_resident"] = {
                "mean": row["memory"],
                "stddev": 0.0,
                "median": row["memory"],
                "min": row["memory"],
                "max": row["memory"],
            }
        payload["results"].append(result)
    path.write_text(json.dumps(payload) + "\n")


def make_run(
    root,
    version,
    case_rows,
    baseline_rows,
    memory=True,
    env_overrides=None,
    complete_overrides=None,
):
    environment = {
        "timestamp_utc": "2026-11-14T000000Z",
        "date": "2026-11-14",
        "arx": "1.28.0",
        "arx_commit": "test",
        "clang": "test",
        "hyperfine": version,
        "python": "test",
        "os": "test",
        "cpu": "test",
    }
    environment.update(env_overrides or {})
    run = root / f"{environment['timestamp_utc']}_{version}"
    run.mkdir()
    (run / "environment.json").write_text(json.dumps(environment) + "\n")

    if isinstance(case_rows, dict):
        cases = []
        for key, rows in case_rows.items():
            if isinstance(key, tuple) and len(key) == 2:
                suite_name, case_id = key
            else:
                suite_name, separator, case_id = str(key).partition("/")
                if not separator:
                    case_id = suite_name
                    suite_name = "fake"
            cases.append((str(suite_name), str(case_id), rows))
    else:
        cases = [("fake", "case", case_rows)]

    labels = set()
    for suite_name, case_id, rows in cases:
        suite = run / suite_name
        suite.mkdir(parents=True, exist_ok=True)
        case_path = suite / f"{case_id}.json"
        if version == "1.x":
            write_hyperfine_1(case_path, rows)
        else:
            write_hyperfine_2(case_path, rows)
        labels.update(row.get("name") or row["command"] for row in rows)

    complete = {
        "schema_version": 1,
        "status": "complete",
        "finished_utc": environment["timestamp_utc"],
        "timestamp_utc": environment["timestamp_utc"],
        "cases": [f"{suite}/{case}" for suite, case, _ in cases],
        "labels": sorted(labels),
        "quick": False,
    }
    complete.update(complete_overrides or {})
    (run / "complete.json").write_text(json.dumps(complete) + "\n")

    baseline_path = run / "_baseline.json"
    if baseline_rows is not None:
        if version == "1.x":
            write_hyperfine_1(baseline_path, baseline_rows)
        else:
            write_hyperfine_2(baseline_path, baseline_rows)
    if not memory:
        paths = [run / suite / f"{case}.json" for suite, case, _ in cases]
        if baseline_path.is_file():
            paths.append(baseline_path)
        for path in paths:
            data = json.loads(path.read_text())
            for result in data["results"]:
                result.pop("memory_usage_byte", None)
                result.get("summary", {}).pop("memory_peak_resident", None)
            path.write_text(json.dumps(data) + "\n")
    return run


def make_fake_suite(root, expected="42"):
    suite = root / "fake"
    (suite / "python").mkdir(parents=True)
    (suite / "benchmark.toml").write_text(
        'name = "fake"\n'
        'description = "Python-only smoke suite"\n'
        "\n"
        "[references]\n"
        'python = "python/fib.py"\n'
        "\n"
        "[[case]]\n"
        'id = "small"\n'
        'args = []\n'
        'input = "7"\n'
        f'expected = "{expected}"\n'
        "runs = 1\n"
        "warmup = 1\n"
    )
    (suite / "python" / "fib.py").write_text(
        "from pathlib import Path\n"
        'print("42" if Path("input.txt").read_text().strip() == "7" else "0")\n'
    )
    return suite
