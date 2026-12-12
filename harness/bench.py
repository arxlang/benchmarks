#!/usr/bin/env python3
"""Generic harness for the Arx benchmarks repository.

  python3 harness/bench.py list
  python3 harness/bench.py check  [SUITE ...] [--case ID] [--lang L,L]
  python3 harness/bench.py run    [SUITE ...] [--case ID] [--lang L,L] [--quick] [--ci]
  python3 harness/bench.py report [RESULTS_DIR]

A suite is a folder in suites/ containing benchmark.toml. Languages are defined in the LANGS
registry below; a language is used when its toolchain is installed. Requires Python >= 3.11,
hyperfine and the toolchains of the languages being run.
"""
from __future__ import annotations

import argparse
import io
import json
import math
import os
import platform
import shlex
import shutil
import statistics
import subprocess
import sys
import tomllib
from contextlib import redirect_stdout
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parent.parent
SUITES = ROOT / "suites"
BUILD = ROOT / "build"
RESULTS = ROOT / "results"
BASELINES = ROOT / "harness" / "baselines"
C_OPT_LEVELS = ("O0", "O2")
RUST_OPT_LEVELS = ("0", "2")
def resolve_numba_python() -> str:
    explicit = os.environ.get("NUMBA_PYTHON", "").strip()
    if explicit:
        return explicit
    if getattr(sys, "executable", ""):
        return sys.executable
    return shutil.which("python3") or "python3"


NUMBA_PY = resolve_numba_python()

_built: set = set()


def sh(cmd: list[str]) -> str:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        return (r.stdout or r.stderr).strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def run_checked(cmd: list[str], what: str) -> None:
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit(f"{what} failed (exit {r.returncode}):\n  {shlex.join(cmd)}\n{r.stderr.strip()}")


def require(*tools: str) -> None:
    missing = [t for t in tools if shutil.which(t) is None]
    if missing:
        sys.exit("missing required tools on PATH: " + ", ".join(missing))


# ----------------------------------------------------------------------------- languages
# build(src, outdir) compiles if needed and returns {label: argv}. Case arguments are appended
# to argv by the harness (Arx programs take none).

def _build_once(key: tuple, cmd: list[str], what: str) -> None:
    if key not in _built:
        run_checked(cmd, what)
        _built.add(key)


def build_arx(src: Path, out: Path) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    binary = out / f"arx-{src.stem}"
    _build_once(("arx", str(src), str(binary)), ["arx", str(src), "--output-file", str(binary)],
                f"arx compile {src.name}")
    return {"arx": [str(binary)]}


def build_c(src: Path, out: Path) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    cmds = {}
    for opt in C_OPT_LEVELS:
        for checked in (False, True):
            label = f"c-{opt}" + ("-checked" if checked else "")
            binary = out / label
            cmd = ["clang", f"-{opt}", *(["-DCHECKED"] if checked else []), "-o", str(binary), str(src)]
            _build_once(("c", str(src), str(binary)), cmd, f"clang {label}")
            cmds[label] = [str(binary)]
    return cmds


def build_python(src: Path, out: Path) -> dict:
    return {"python": [sys.executable, str(src)]}

def build_rust(src: Path, out: Path) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    cmds = {}
    for opt in RUST_OPT_LEVELS:
        for checked in (False, True):
            label = f"rust-O{opt}" + ("-checked" if checked else "")
            binary = out / label
            cmd = ["rustc", "-C", f"opt-level={opt}", "-C", f"overflow-checks={'on' if checked else 'off'}",
                   "-C", "debuginfo=0", "-o", str(binary), str(src)]
            _build_once(("rust", str(src), str(binary)), cmd, f"rustc {label}")
            cmds[label] = [str(binary)]
    return cmds

def build_go(src: Path, out: Path) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    binary = out / f"go-{src.stem}"
    _build_once(("go", str(src), str(binary)), ["go", "build", "-o", str(binary), str(src)],
                f"go build {src.name}")
    return {"go": [str(binary)]}


def build_lua(src: Path, out: Path) -> dict:
    return {"lua": ["lua", str(src)]}


def build_java(src: Path, out: Path) -> dict:
    classes = out / f"java-{src.stem}"
    classes.mkdir(parents=True, exist_ok=True)
    _build_once(("java", str(src), str(classes)), ["javac", "-d", str(classes), str(src)],
                f"javac {src.name}")
    base = ["java", "-cp", str(classes), src.stem]
    return {"java": base, "java-checked": ["java", "-Dchecked=true", "-cp", str(classes), src.stem]}


def build_julia(src: Path, out: Path) -> dict:
    base = ["julia", "--startup-file=no", "-O2", str(src)]
    return {"julia": base, "julia-checked": [*base, "--checked"]}


def build_numba(src: Path, out: Path) -> dict:
    return {"numba": [NUMBA_PY, str(src)]}


@dataclass(frozen=True)
class Lang:
    name: str
    tools: tuple
    version_cmd: tuple
    build: Callable[[Path, Path], dict]
    baseline: str  # file in harness/baselines/


LANGS = {
    "arx": Lang("arx", ("arx",), ("arx", "--version"), build_arx, "empty.x"),
    "c": Lang("c", ("clang",), ("clang", "--version"), build_c, "empty.c"),
    "python": Lang("python", (), (sys.executable, "--version"), build_python, "empty.py"),
    "rust": Lang("rust", ("rustc",), ("rustc", "--version"), build_rust, "empty.rs"),
    "go": Lang("go", ("go",), ("go", "version"), build_go, "empty.go"),
    "lua": Lang("lua", ("lua",), ("lua", "-v"), build_lua, "empty.lua"),
    "java": Lang("java", ("javac", "java"), ("java", "-version"), build_java, "Empty.java"),
    "julia": Lang("julia", ("julia",), ("julia", "--version"), build_julia, "empty.jl"),
    "numba": Lang("numba", (NUMBA_PY,), (NUMBA_PY, "-c",
                  "import sys, numba; print('numba', numba.__version__, '(Python', sys.version.split()[0] + ')')"),
                  build_numba, "empty_numba.py"),
}


def family(label: str) -> str:
    """Baseline key for a result label (arx-* share the arx baseline; -checked uses its sibling's)."""
    if label.startswith("arx"):
        return "arx"
    return label.removesuffix("-checked")


def select_langs(spec: str | None) -> dict:
    wanted = [s.strip() for s in spec.split(",")] if spec else list(LANGS)
    unknown = [w for w in wanted if w not in LANGS]
    if unknown:
        sys.exit(f"unknown language(s): {', '.join(unknown)}; available: {', '.join(LANGS)}")
    chosen = {}
    for w in wanted:
        missing = [t for t in LANGS[w].tools if shutil.which(t) is None]
        if missing:
            if spec:
                sys.exit(f"--lang {w}: missing tools on PATH: {', '.join(missing)}")
            print(f"SKIP {w}: missing {', '.join(missing)}", file=sys.stderr)
            continue
        chosen[w] = LANGS[w]
    if not chosen:
        sys.exit("no usable languages")
    clang_path = shutil.which("clang") or ""
    if "c" in chosen and sys.platform == "darwin" and any(m in clang_path for m in ("conda", "mamba", "miniforge")):
        print(f"WARNING: clang is {clang_path}; conda clang failed to link Arx output on macOS "
              "in testing. Put Apple's /usr/bin/clang first on PATH.", file=sys.stderr)
    return chosen


# ----------------------------------------------------------------------------- suites
def load_suites(names: list[str]) -> dict:
    found = {}
    for manifest in sorted(SUITES.glob("*/benchmark.toml")):
        with manifest.open("rb") as f:
            data = tomllib.load(f)
        data["dir"] = manifest.parent
        found[manifest.parent.name] = data
    if not names:
        return found
    unknown = [n for n in names if n not in found]
    if unknown:
        sys.exit(f"unknown suite(s): {', '.join(unknown)}; available: {', '.join(found)}")
    return {n: found[n] for n in names}


def select(suites: dict, case_id: str | None) -> list:
    plan = [(s, c) for s in suites.values() for c in s["case"] if not case_id or c["id"] == case_id]
    if not plan:
        sys.exit("no matching cases")
    return plan


def case_dir(suite: dict, case: dict) -> Path:
    """Working directory for a case; holds input.txt when the case defines `input`."""
    d = BUILD / suite["dir"].name / "cases" / case["id"]
    d.mkdir(parents=True, exist_ok=True)
    if "input" in case:
        (d / "input.txt").write_text(str(case["input"]) + "\n")
    return d


def commands(suite: dict, case: dict, langs: dict) -> dict:
    out = BUILD / suite["dir"].name
    refs = suite.get("references", {})
    args = [str(a) for a in case.get("args", [])]
    cmds = {}
    if "arx" in langs:
        for label, src in case.get("arx", {}).items():
            cmds[label] = langs["arx"].build(suite["dir"] / src, out)["arx"]
    for name, lang in langs.items():
        if name == "arx" or name not in refs:
            continue
        for label, argv in lang.build(suite["dir"] / refs[name], out).items():
            cmds[label] = [*argv, *args]
    return cmds


def prepare(plan: list, langs: dict) -> list:
    prepared = []
    for suite, case in plan:
        cmds = commands(suite, case, langs)
        if not cmds:
            print(f"SKIP {suite['dir'].name}/{case['id']}: no implementation for the selected languages",
                  file=sys.stderr)
            continue
        prepared.append((suite, case, cmds))
    if not prepared:
        sys.exit("nothing to run")
    return prepared


def resolve_run_counts(case: dict, ci: bool = False, quick: bool = False) -> tuple[int, int]:
    """Resolve benchmark run and warmup counts, with quick taking precedence."""
    if quick:
        return 3, 1
    if ci:
        overrides = case.get("ci", {})
        if not isinstance(overrides, dict):
            overrides = {}
        return (
            overrides.get("runs", case.get("runs", 10)),
            overrides.get("warmup", case.get("warmup", 2)),
        )
    return case.get("runs", 10), case.get("warmup", 2)


def verify(suite: dict, case: dict, cmds: dict) -> None:
    # Also serves as the first launch of each fresh binary (macOS checks new executables).
    cwd = case_dir(suite, case)
    for label, cmd in cmds.items():
        r = subprocess.run(cmd, capture_output=True, text=True, cwd=cwd)
        got = r.stdout.strip()
        if r.returncode != 0 or got != case["expected"]:
            sys.exit(f"WRONG OUTPUT [{suite['dir'].name}/{case['id']}] {label}: "
                     f"exit {r.returncode}, got {got!r}, expected {case['expected']!r}\n{r.stderr.strip()}")
    print(f"OK  {suite['dir'].name}/{case['id']}: {', '.join(cmds)}")


# ----------------------------------------------------------------------------- baseline
def baseline_commands(langs: dict) -> dict:
    out = BUILD / "_baseline"
    cmds = {}
    for lang in langs.values():
        cmds.update({
            k: v
            for k, v in lang.build(BASELINES / lang.baseline, out).items()
            if not k.endswith("-checked")
        })
    return cmds


def baseline_dir() -> Path:
    d = BUILD / "_baseline" / "cwd"
    d.mkdir(parents=True, exist_ok=True)
    return d


def verify_baseline(cmds: dict) -> None:
    for label, cmd in cmds.items():
        r = subprocess.run(cmd, capture_output=True, text=True, cwd=baseline_dir())
        if r.returncode != 0 or r.stdout.strip():
            sys.exit(f"baseline {label} misbehaved: exit {r.returncode}, stdout {r.stdout!r}\n{r.stderr.strip()}")
    print(f"OK  baseline: {', '.join(cmds)}")


# ----------------------------------------------------------------------------- environment
def _cpu_model_from_text(text: str) -> str:
    for line in text.splitlines():
        if line.lower().startswith("model name"):
            name = line.split(":", 1)[1].strip()
            if name:
                return name
    return ""


def cpu_name() -> str:
    if sys.platform == "darwin":
        return sh(["sysctl", "-n", "machdep.cpu.brand_string"])
    if sys.platform.startswith("linux"):
        try:
            with open("/proc/cpuinfo") as cpuinfo:
                model = _cpu_model_from_text(cpuinfo.read())
                if model:
                    return model
        except OSError:
            pass
        model = _cpu_model_from_text(sh(["lscpu"]))
        if model:
            return model
    return platform.processor().strip() or platform.machine().strip()


def environment(langs: dict) -> dict:
    arx_repo = os.environ.get("ARX_REPO")
    arx_install = os.environ.get("BENCH_ARX_INSTALL", "").strip()
    clang_version = sh(["clang", "--version"]).splitlines()
    now = datetime.now(timezone.utc)
    versions = {}
    for name, lang in langs.items():
        lines = sh(list(lang.version_cmd)).splitlines()
        versions[name] = lines[0] if lines else ""
    env = {
        "date": now.date().isoformat(),
        "timestamp_utc": now.strftime("%Y-%m-%dT%H%M%SZ"),
        "arx": sh(["arx", "--version"]),
        "arx_commit": sh(["git", "-C", arx_repo, "rev-parse", "--short", "HEAD"]) if arx_repo else "",
        "arx_path": shutil.which("arx"),
        "clang": clang_version[0] if clang_version else "",
        "clang_path": shutil.which("clang"),
        "languages": versions,
        "hyperfine": sh(["hyperfine", "--version"]),
        "python": platform.python_version(),
        "os": platform.platform(),
        "machine": platform.machine(),
        "cpu": cpu_name(),
        "cpu_count": os.cpu_count(),
        "harness_commit": sh(["git", "-C", str(ROOT), "rev-parse", "--short", "HEAD"]),
        "harness_dirty": bool(sh(["git", "-C", str(ROOT), "status", "--porcelain"])),
    }
    if arx_install:
        env["arx_install"] = arx_install
    return env


# ----------------------------------------------------------------------------- commands
def hyperfine(cmds: dict, runs: int, warmup: int, export: Path, cwd: Path) -> None:
    hf = ["hyperfine", "-N", "--warmup", str(warmup), "--runs", str(runs), "--export-json", str(export)]
    for label, cmd in cmds.items():
        hf += ["--command-name", label, shlex.join(cmd)]
    subprocess.run(hf, check=True, cwd=cwd)


def cmd_list(args) -> None:
    print("languages:")
    for name, lang in LANGS.items():
        missing = [t for t in lang.tools if shutil.which(t) is None]
        print(f"  - {name}: {'missing ' + ', '.join(missing) if missing else 'available'}")
    for name, s in load_suites([]).items():
        print(f"{name}: {s.get('description', '')}")
        for c in s["case"]:
            print(f"  - {c['id']} (args {c.get('args', [])}, input {c.get('input', '-')}, expected {c['expected']})")


def cmd_check(args) -> None:
    plan = select(load_suites(args.suites), args.case)
    langs = select_langs(args.lang)
    prepared = prepare(plan, langs)
    for suite, case, cmds in prepared:
        verify(suite, case, cmds)
    verify_baseline(baseline_commands(langs))


def cmd_run(args) -> None:
    plan = select(load_suites(args.suites), args.case)
    langs = select_langs(args.lang)
    require("hyperfine")
    prepared = prepare(plan, langs)
    base_cmds = baseline_commands(langs)
    verify_baseline(base_cmds)
    env = environment(langs)
    base = BUILD / "quick-results" if args.quick else RESULTS
    name = f"{env['timestamp_utc']}_{platform.system().lower()}-{platform.machine()}_arx-{env['arx'] or 'none'}"
    final = base / name
    if final.exists():
        sys.exit(f"{final} already exists; refusing to overwrite an earlier run")
    base.mkdir(parents=True, exist_ok=True)
    outdir = base / f".{name}.partial"  # hidden until the run completes
    if outdir.exists():
        shutil.rmtree(outdir)
    outdir.mkdir()
    (outdir / "environment.json").write_text(json.dumps(env, indent=2) + "\n")

    print("\n== baseline (empty programs) ==", flush=True)
    hyperfine(base_cmds, 3 if args.quick else 10, 1 if args.quick else 2, outdir / "_baseline.json", baseline_dir())

    for suite, case, cmds in prepared:
        verify(suite, case, cmds)
        sdir = outdir / suite["dir"].name
        sdir.mkdir(exist_ok=True)
        runs, warmup = resolve_run_counts(case, ci=getattr(args, "ci", False), quick=args.quick)
        print(f"\n== {suite['dir'].name}/{case['id']} ==", flush=True)
        hyperfine(cmds, runs, warmup, sdir / f"{case['id']}.json", case_dir(suite, case))
    marker = {
        "schema_version": 1,
        "status": "complete",
        "finished_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H%M%SZ"),
        "timestamp_utc": env["timestamp_utc"],
        "cases": [f"{suite['dir'].name}/{case['id']}" for suite, case, _ in prepared],
        "labels": sorted({label for _, _, cmds in prepared for label in cmds}),
        "quick": bool(args.quick),
    }
    (outdir / "complete.json").write_text(json.dumps(marker, indent=2) + "\n")
    outdir.rename(final)
    print(f"\nresults written to {final}")


def parse_row(r: dict) -> tuple:
    name = r.get("name") or r["command"]
    if "summary" in r:  # hyperfine 2.x
        tw = r["summary"]["time_wall_clock"]
        med, mn, sd = tw["median"], tw["min"], tw.get("stddev") or 0.0
        mem = r["summary"].get("memory_peak_resident", {}).get("median")
    else:  # hyperfine 1.x
        med, mn, sd = r["median"], r["min"], r.get("stddev") or 0.0
        mem = r.get("memory_usage_byte")
        if isinstance(mem, list):
            mem = statistics.median(mem) if mem and all(
                isinstance(value, (int, float)) and not isinstance(value, bool) for value in mem
            ) else None
    mib = mem / (1024 * 1024) if isinstance(mem, (int, float)) else None
    return name, med, mn, sd, mib

def run_timestamp(d: Path) -> str:
    """Sortable UTC timestamp of a run, taken from its recorded data, not its directory name."""
    for fname, key in (("complete.json", "timestamp_utc"), ("environment.json", "timestamp_utc")):
        f = d / fname
        if f.exists():
            try:
                data = json.loads(f.read_text())
                v = data.get(key) if isinstance(data, dict) else None
            except (OSError, UnicodeError, json.JSONDecodeError):
                v = None
            if v:
                return v
    env = d / "environment.json"
    if env.exists():  # runs made before timestamps were recorded only have a date
        try:
            data = json.loads(env.read_text())
        except (OSError, UnicodeError, json.JSONDecodeError):
            return ""
        date = data.get("date", "") if isinstance(data, dict) else ""
        return f"{date}T000000Z" if date else ""
    return ""


def is_complete(d: Path) -> bool:
    """A run is complete only if it has a completion marker with status "complete"."""
    if not (d / "environment.json").exists() or d.name.startswith("."):
        return False
    marker = d / "complete.json"
    if marker.exists():
        try:
            data = json.loads(marker.read_text())
            return isinstance(data, dict) and data.get("status") == "complete"
        except (OSError, UnicodeError, json.JSONDecodeError):
            return False
    return False


def complete_runs(root: Path = RESULTS) -> list[Path]:
    """Return complete direct child runs in ascending recorded timestamp order."""
    return sorted(
        (p for p in root.glob("*") if p.is_dir() and is_complete(p)),
        key=lambda d: (run_timestamp(d), d.name),
    )


def _read_json_object(path: Path, description: str) -> dict:
    try:
        data = json.loads(path.read_text())
    except (OSError, UnicodeError, json.JSONDecodeError) as err:
        sys.exit(f"could not read {description} {path}: {err}")
    if not isinstance(data, dict):
        sys.exit(f"invalid {description} {path}: expected a JSON object")
    return data


def _load_result_rows(path: Path) -> list[dict]:
    payload = _read_json_object(path, "result JSON")
    results = payload.get("results")
    if not isinstance(results, list) or not results:
        sys.exit(f"invalid result JSON {path}: expected a non-empty results list")

    parsed = []
    labels = set()
    for index, row in enumerate(results, start=1):
        if not isinstance(row, dict):
            sys.exit(f"invalid result JSON {path}: result {index} is not an object")
        try:
            label, median, minimum, stddev, memory = parse_row(row)
        except (KeyError, TypeError, ValueError, OverflowError) as err:
            sys.exit(f"invalid result JSON {path}: could not parse result {index}: {err}")
        values = (median, minimum, stddev)
        if (
            not isinstance(label, str)
            or not label.strip()
            or any(
                not isinstance(value, (int, float))
                or isinstance(value, bool)
                for value in values
            )
        ):
            sys.exit(f"invalid result JSON {path}: result {index} has invalid values")
        try:
            finite = all(math.isfinite(value) for value in values)
            if memory is not None:
                finite = finite and math.isfinite(memory)
        except (OverflowError, TypeError):
            finite = False
        if not finite:
            sys.exit(f"invalid result JSON {path}: result {index} has non-finite values")
        if median < 0:
            sys.exit(f"invalid result JSON {path}: result {index} has a negative median")
        if label in labels:
            sys.exit(f"invalid result JSON {path}: duplicate label {label!r}")
        labels.add(label)
        parsed.append({
            "label": label,
            "median": median,
            "min": minimum,
            "stddev": stddev,
            "memory": memory,
        })
    return parsed


def load_run(d: Path) -> dict:
    """Load a completed run and parse its optional baseline and case result rows."""
    if not is_complete(d):
        sys.exit(f"{d} is not a complete run (no complete.json); refusing to compare it")

    environment = _read_json_object(d / "environment.json", "environment JSON")
    complete = _read_json_object(d / "complete.json", "completion JSON")
    baseline_path = d / "_baseline.json"
    baseline_rows = _load_result_rows(baseline_path) if baseline_path.is_file() else None
    baselines = (
        {family(row["label"]): row["median"] for row in baseline_rows}
        if baseline_rows is not None
        else {}
    )

    cases = {}
    for suite_dir in sorted(
        (p for p in d.iterdir() if p.is_dir() and not p.name.startswith("."))
    ):
        for result_path in sorted(
            (
                p for p in suite_dir.iterdir()
                if p.is_file()
                and p.suffix == ".json"
                and not p.name.startswith(".")
                and p.name != "_baseline.json"
            ),
            key=lambda p: p.stem,
        ):
            cases[(suite_dir.name, result_path.stem)] = _load_result_rows(result_path)

    return {
        "directory": d,
        "environment": environment,
        "complete": complete,
        "baseline_present": baseline_rows is not None,
        "baselines": baselines,
        "cases": cases,
    }


def cmd_report(args) -> None:
    if args.dir:
        d = Path(args.dir)
    else:
        runs = complete_runs(RESULTS)
        if not runs:
            sys.exit("no complete results found")
        d = runs[-1]
    if not is_complete(d):
        sys.exit(f"{d} is not a complete run (no complete.json); refusing to report it")
    env = json.loads((d / "environment.json").read_text())
    langs = env.get("languages")
    extra = " | " + ", ".join(f"{k}: {v}" for k, v in langs.items()) if langs else ""
    print(f"Environment: {env['cpu']} | {env['os']} | arx {env['arx']} {env['arx_commit']} | "
          f"{env['clang']} | {env['hyperfine']} | Python {env['python']}{extra}\n")

    base = {}
    bf = d / "_baseline.json"
    if bf.exists():
        for row in json.loads(bf.read_text())["results"]:
            name, med, *_ = parse_row(row)
            base[name] = med

    for sdir in sorted(p for p in d.iterdir() if p.is_dir()):
        print(f"#### {sdir.name}\n")
        for f in sorted(sdir.glob("*.json")):
            parsed = [parse_row(r) for r in json.loads(f.read_text())["results"]]
            best = min(x[1] for x in parsed)
            has_mem = any(x[4] is not None for x in parsed)
            head = ["implementation", "median (s)", "min (s)", "stddev (s)"]
            if has_mem:
                head.append("memory (MiB)")
            if base:
                head += ["startup (s)", "net (s)"]
            head.append("vs fastest (wall)")
            print(f"**{f.stem}**\n\n| " + " | ".join(head) + " |\n|" + "---|" * len(head))
            for name, med, mn, sd, mib in parsed:
                row = [name, f"{med:.4f}", f"{mn:.4f}", f"{sd:.4f}"]
                if has_mem:
                    row.append(f"{mib:.1f}" if mib is not None else "-")
                if base:
                    b = base.get(family(name))
                    row += [f"{b:.4f}", f"{max(med - b, 0.0):.4f}"] if b is not None else ["-", "-"]
                row.append(f"{med / best:.1f}x")
                print("| " + " | ".join(row) + " |")
            print()


def _display_value(value: object) -> str:
    if value is None or value == "":
        return "-"
    if isinstance(value, bool):
        return str(value).lower()
    return str(value)


def _run_display_timestamp(run: dict) -> str:
    environment = run["environment"]
    complete = run["complete"]
    return (
        complete.get("timestamp_utc")
        or environment.get("timestamp_utc")
        or run_timestamp(run["directory"])
    )


def _compare_environment(base: dict, candidate: dict, metric: str) -> list[str]:
    base_env = base["environment"]
    candidate_env = candidate["environment"]
    fields = [
        ("directory", base["directory"].name, candidate["directory"].name),
        ("timestamp", _run_display_timestamp(base), _run_display_timestamp(candidate)),
        ("arx", base_env.get("arx"), candidate_env.get("arx")),
        ("arx_commit", base_env.get("arx_commit"), candidate_env.get("arx_commit")),
    ]
    if base_env.get("arx_install") or candidate_env.get("arx_install"):
        fields.append(
            (
                "arx_install",
                base_env.get("arx_install"),
                candidate_env.get("arx_install"),
            )
        )
    fields.extend(
        [
            ("os", base_env.get("os"), candidate_env.get("os")),
            ("machine", base_env.get("machine"), candidate_env.get("machine")),
            ("cpu", base_env.get("cpu"), candidate_env.get("cpu")),
            ("cpu_count", base_env.get("cpu_count"), candidate_env.get("cpu_count")),
            ("clang", base_env.get("clang"), candidate_env.get("clang")),
            ("hyperfine", base_env.get("hyperfine"), candidate_env.get("hyperfine")),
            (
                "harness_commit",
                base_env.get("harness_commit"),
                candidate_env.get("harness_commit"),
            ),
            (
                "harness_dirty",
                base_env.get("harness_dirty"),
                candidate_env.get("harness_dirty"),
            ),
            ("quick", base["complete"].get("quick"), candidate["complete"].get("quick")),
        ]
    )

    warnings = []
    for field in ("cpu", "cpu_count", "os", "machine"):
        if base_env.get(field) != candidate_env.get(field):
            warnings.append(f"Warning: {field} differs between runs.")
    if base_env.get("harness_commit") != candidate_env.get("harness_commit"):
        warnings.append("Warning: harness_commit differs between runs.")
    if base_env.get("harness_dirty") is True or candidate_env.get("harness_dirty") is True:
        warnings.append("Warning: at least one run has harness_dirty: true.")
    if base["complete"].get("quick") is True or candidate["complete"].get("quick") is True:
        warnings.append("Warning: at least one run is a quick run.")
    if base_env.get("hyperfine") != candidate_env.get("hyperfine"):
        warnings.append("Warning: Hyperfine versions differ between runs.")
    if metric == "net":
        if not base["baseline_present"]:
            warnings.append(
                "Warning: base run is missing _baseline.json; net values may be unavailable."
            )
        if not candidate["baseline_present"]:
            warnings.append(
                "Warning: candidate run is missing _baseline.json; net values may be unavailable."
            )

    print("| field | base | candidate |")
    print("|---|---|---|")
    for field, base_value, candidate_value in fields:
        print(
            f"| {field} | {_display_value(base_value)} | "
            f"{_display_value(candidate_value)} |"
        )
    return warnings


def _filtered_case_rows(rows: list[dict], languages: set[str] | None) -> list[dict]:
    if languages is None:
        return rows
    return [
        row for row in rows
        if {
            row["label"],
            family(row["label"]),
            row["label"].split("-", 1)[0],
        } & languages
    ]


def _effective_time(run: dict, row: dict, metric: str) -> float | None:
    if metric == "wall":
        return row["median"]
    baseline = run["baselines"].get(family(row["label"]))
    if baseline is None:
        return None
    return max(row["median"] - baseline, 0.0)


def _format_seconds(value: float | None) -> str:
    if value is None:
        return "-"
    return f"{0.0 if value == 0 else value:.4f}"


def _format_memory(value: float) -> str:
    return f"{0.0 if value == 0 else value:.1f}"


def _signed_fixed(value: float, digits: int, suffix: str = "") -> str:
    rounded = round(value, digits)
    if rounded == 0:
        rounded = 0.0
    return f"{rounded:+.{digits}f}{suffix}"


def cmd_compare(args) -> None:
    threshold = args.threshold
    if threshold is not None and (not math.isfinite(threshold) or threshold < 0):
        sys.exit("--threshold must be finite and greater than or equal to 0")

    if bool(args.base) != bool(args.candidate):
        sys.exit("provide both base and candidate directories, or neither")
    if args.base and args.candidate:
        base_path, candidate_path = Path(args.base), Path(args.candidate)
    else:
        runs = complete_runs(RESULTS)
        if len(runs) < 2:
            sys.exit(
                "compare needs at least two complete runs; provide both directories "
                "or run benchmarks"
            )
        base_path, candidate_path = runs[-2:]

    base = load_run(base_path)
    candidate = load_run(candidate_path)
    metric = args.metric
    languages = (
        {part.strip() for part in args.lang.split(",") if part.strip()}
        if args.lang
        else None
    )

    case_keys = sorted(set(base["cases"]) | set(candidate["cases"]))
    if args.case:
        case_keys = [
            key for key in case_keys
            if args.case in {key[1], f"{key[0]}/{key[1]}"}
        ]

    case_plans = []
    for key in case_keys:
        base_rows = _filtered_case_rows(base["cases"].get(key, []), languages)
        candidate_rows = _filtered_case_rows(candidate["cases"].get(key, []), languages)
        if base_rows or candidate_rows:
            case_plans.append((key, base_rows, candidate_rows))
    if not case_plans:
        sys.exit("no cases or implementations match the compare filters")

    print("# Benchmark comparison\n")
    print("## Environment\n")
    environment_output = io.StringIO()
    with redirect_stdout(environment_output):
        warnings = _compare_environment(base, candidate, metric)

    matched_count = 0
    unmatched_count = 0
    no_baseline_count = 0
    regressions = []
    missing_baseline_warnings = set()
    if threshold is None:
        counts = {"faster": 0, "slower": 0, "same": 0}
    else:
        counts = {"improved": 0, "ok": 0, "regressed": 0, "n/a": 0}

    case_output = io.StringIO()
    with redirect_stdout(case_output):
        for (suite, case_id), base_rows, candidate_rows in case_plans:
            key = (suite, case_id)
            case_name = f"{suite}/{case_id}"
            print(f"\n## {case_name}\n")
            if key not in base["cases"]:
                print("only in candidate\n")
                unmatched_count += len(candidate_rows)
                continue
            if key not in candidate["cases"]:
                print("only in base\n")
                unmatched_count += len(base_rows)
                continue

            base_by_label = {row["label"]: row for row in base_rows}
            candidate_by_label = {row["label"]: row for row in candidate_rows}
            labels = list(base_by_label)
            labels.extend(label for label in candidate_by_label if label not in base_by_label)
            has_memory = any(
                row["memory"] is not None
                for row in (*base_rows, *candidate_rows)
            )
            headers = ["impl", "base (s)", "candidate (s)", "delta (s)", "change", "ratio"]
            if has_memory:
                headers.append("mem (MiB)")
            headers.append("status")
            print("| " + " | ".join(headers) + " |")
            print("|" + "---|" * len(headers))

            for label in labels:
                base_row = base_by_label.get(label)
                candidate_row = candidate_by_label.get(label)
                if base_row is None or candidate_row is None:
                    status = "only in candidate" if base_row is None else "only in base"
                    unmatched_count += 1
                    available_run = candidate if base_row is None else base
                    available_row = candidate_row if base_row is None else base_row
                    available_value = _effective_time(available_run, available_row, metric)
                    base_text = _format_seconds(available_value) if base_row else "-"
                    candidate_text = _format_seconds(available_value) if candidate_row else "-"
                    values = [label, base_text, candidate_text, "-", "-", "-"]
                    if has_memory:
                        values.append("-")
                    values.append(status)
                    print("| " + " | ".join(values) + " |")
                    continue

                matched_count += 1
                base_value = _effective_time(base, base_row, metric)
                candidate_value = _effective_time(candidate, candidate_row, metric)
                if base_value is None or candidate_value is None:
                    no_baseline_count += 1
                    for side, run in (("base", base), ("candidate", candidate)):
                        if not run["baseline_present"]:
                            continue
                        baseline_family = family(label)
                        if baseline_family not in run["baselines"]:
                            warning_key = (side, baseline_family)
                            if warning_key not in missing_baseline_warnings:
                                warnings.append(
                                    f"Warning: {side} has no startup baseline for "
                                    f"family {baseline_family!r}."
                                )
                                missing_baseline_warnings.add(warning_key)
                    delta_text = change_text = ratio_text = "-"
                    status = "no baseline"
                else:
                    delta = candidate_value - base_value
                    delta_text = _signed_fixed(delta, 4)
                    if base_value == 0.0:
                        change_text = ratio_text = "-"
                        if threshold is None:
                            status = (
                                "faster" if candidate_value < base_value
                                else "slower" if candidate_value > base_value
                                else "same"
                            )
                            counts[status] += 1
                        elif candidate_value == 0.0:
                            status = "ok"
                            counts[status] += 1
                        else:
                            status = "n/a"
                            counts["n/a"] += 1
                            warnings.append(
                                f"Warning: percentage change is undefined for zero base "
                                f"value for {case_name} ({label})."
                            )
                    else:
                        percent = delta / base_value * 100
                        percent = 0.0 if percent == 0 else percent
                        change_text = _signed_fixed(percent, 1, "%")
                        ratio_text = f"{candidate_value / base_value:.2f}x"
                        if threshold is None:
                            status = (
                                "faster" if candidate_value < base_value
                                else "slower" if candidate_value > base_value
                                else "same"
                            )
                            counts[status] += 1
                        elif percent > threshold:
                            status = "REGRESSION"
                            counts["regressed"] += 1
                            regressions.append((case_name, label, percent))
                        elif percent < -threshold:
                            status = "improved"
                            counts["improved"] += 1
                        else:
                            status = "ok"
                            counts["ok"] += 1

                values = [
                    label,
                    _format_seconds(base_value),
                    _format_seconds(candidate_value),
                    delta_text,
                    change_text,
                    ratio_text,
                ]
                if has_memory:
                    base_memory = base_row["memory"]
                    candidate_memory = candidate_row["memory"]
                    if base_memory is None or candidate_memory is None:
                        memory_text = "-"
                    else:
                        memory_delta = candidate_memory - base_memory
                        memory_text = (
                            f"{_format_memory(base_memory)} -> {_format_memory(candidate_memory)} "
                            f"({_signed_fixed(memory_delta, 1)})"
                        )
                    values.append(memory_text)
                values.append(status)
                print("| " + " | ".join(values) + " |")

    print(environment_output.getvalue(), end="")
    if warnings:
        print("\n## Warnings\n")
        for warning in warnings:
            print(warning)
    print(case_output.getvalue(), end="")

    print("\n### Summary\n")
    print(f"- matched: {matched_count}")
    if threshold is None:
        print(
            f"- faster: {counts['faster']}; slower: {counts['slower']}; "
            f"same: {counts['same']}"
        )
    else:
        print(
            f"- improved: {counts['improved']}; ok: {counts['ok']}; "
            f"regressed: {counts['regressed']}; n/a: {counts['n/a']}"
        )
    print(f"- unmatched: {unmatched_count}")
    if no_baseline_count:
        print(f"- no baseline: {no_baseline_count}")
    if regressions:
        print("- regressions:")
        for case_name, label, percent in regressions:
            print(f"  - {case_name} ({label}): {percent:+.1f}%")
        raise SystemExit(1)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("list").set_defaults(fn=cmd_list)
    for name, fn in (("check", cmd_check), ("run", cmd_run)):
        s = sub.add_parser(name)
        s.add_argument("suites", nargs="*")
        s.add_argument("--case")
        s.add_argument("--lang", help="comma-separated languages (default: all installed)")
        if name == "run":
            s.add_argument("--quick", action="store_true", help="3 runs, 1 warm-up; writes to build/quick-results")
            s.add_argument("--ci", action="store_true", help="use optional CI runs and warmup overrides")
        s.set_defaults(fn=fn)
    r = sub.add_parser("report")
    r.add_argument("dir", nargs="?")
    r.set_defaults(fn=cmd_report)
    c = sub.add_parser("compare")
    c.add_argument("base", nargs="?")
    c.add_argument("candidate", nargs="?")
    c.add_argument("--metric", choices=("wall", "net"), default="wall")
    c.add_argument(
        "--lang",
        help="comma-separated languages, implementation labels, or families",
    )
    c.add_argument("--case", help="case ID or suite/case ID")
    c.add_argument("--threshold", type=float, help="percent slower allowed before flagging a regression")
    c.set_defaults(fn=cmd_compare)
    args = p.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
