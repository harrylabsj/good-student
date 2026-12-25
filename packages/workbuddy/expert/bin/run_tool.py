"""Run any bundled good-student tool directly when the stdio MCP is not loaded.

Uses the exact same offline wheelhouse, cache, Service layer, and SQLite
database as ``bin/start_mcp.py``, without requiring a global ``good-student``
CLI installation or network access.

Usage:
    python3 ./bin/run_tool.py <tool_name> '<json_args>'
    python3 ./bin/run_tool.py <tool_name> --args-file path/to/args.json
    python3 ./bin/run_tool.py <tool_name> --args-stdin
    python3 ./bin/run_tool.py --list
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def installation_lock(path: Path):
    with path.open("a+b") as handle:
        os.chmod(path, 0o600)
        if os.name == "nt":
            import msvcrt

            handle.write(b"0")
            handle.flush()

            def acquire():
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)

            def release():
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            def acquire():
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

            def release():
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

        deadline = time.monotonic() + 150
        while True:
            try:
                acquire()
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise RuntimeError("另一个工具进程正在准备本地运行环境，请稍后重试") from None
                time.sleep(0.2)
        try:
            yield
        finally:
            release()


def runtime_environment() -> dict[str, str]:
    env = os.environ.copy()
    for key in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"):
        env.pop(key, None)
    return env


def runtime_target() -> list[str]:
    return [platform.system(), platform.machine(), f"{sys.version_info.major}.{sys.version_info.minor}"]


def prefer_bundled_interpreter(targets: list[dict], argv: list[str]) -> None:
    """Re-exec with an installed Python matching the bundled offline wheels."""
    current = runtime_target()
    supported = [entry["target"] for entry in targets]
    if current in supported or os.name == "nt":
        return

    names = [f"python{target[2]}" for target in supported if target[:2] == current[:2]]
    search_path = os.pathsep.join(filter(None, [os.environ.get("PATH"), "/opt/homebrew/bin", "/usr/local/bin"]))
    checked = {Path(sys.executable).resolve()}
    for name in [*names, "python3"]:
        for directory in search_path.split(os.pathsep):
            if not Path(directory).is_absolute():
                continue
            located = shutil.which(name, path=directory)
            if not located:
                continue
            candidate = Path(located).resolve()
            if candidate in checked:
                continue
            checked.add(candidate)
            try:
                probe = subprocess.run(
                    [
                        str(candidate),
                        "-I",
                        "-c",
                        "import json, platform, sys; print(json.dumps([platform.system(), platform.machine(), "
                        "f'{sys.version_info.major}.{sys.version_info.minor}']))",
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                    env=runtime_environment(),
                    timeout=3,
                )
                target = json.loads(probe.stdout)
            except (OSError, ValueError, subprocess.SubprocessError):
                continue
            if target in supported:
                os.execve(
                    str(candidate),
                    [str(candidate), "-I", str(Path(__file__).resolve()), *argv],
                    runtime_environment(),
                )


def unpack_offline_runtime(wheels: list[Path], destination: Path) -> None:
    with tempfile.TemporaryDirectory(dir=destination.parent) as temporary:
        site = Path(temporary) / "site"
        site.mkdir()
        for wheel in wheels:
            with zipfile.ZipFile(wheel) as archive:
                for member in archive.namelist():
                    root = member.split("/", 1)[0]
                    if root.endswith(".data") or member.endswith(".pth"):
                        raise ValueError(f"离线 wheel 包含不支持的安装文件：{wheel.name}: {member}")
                archive.extractall(site)
        (site / ".ready").touch()
        if destination.exists():
            shutil.rmtree(destination)
        site.rename(destination)


def prepare_runtime(package_root: Path, argv: list[str]) -> tuple[Path, bool]:
    wheels = list((package_root / "pkg").glob("good_student-*.whl"))
    if len(wheels) != 1:
        raise RuntimeError("专家包缺少唯一的核心 wheel，请重新安装专家包")
    wheel = wheels[0]
    constraints = package_root / "runtime-constraints.txt"
    wheelhouse = package_root / "wheelhouse"
    targets_path = package_root / "offline-targets.json"
    targets = json.loads(targets_path.read_text(encoding="utf-8"))
    prefer_bundled_interpreter(targets, argv)
    if sys.version_info < (3, 10):
        raise RuntimeError("未找到与包内依赖匹配的 Python；本地工具需要 Python 3.10 或更新版本")
    target_platform = runtime_target()
    offline_names = next((entry["wheels"] for entry in targets if entry["target"] == target_platform), None)
    offline_wheels = [wheel, *(wheelhouse / name for name in offline_names)] if offline_names is not None else None

    fingerprint = hashlib.sha256()
    artifacts = [constraints, targets_path, *(offline_wheels or [wheel])]
    for artifact in artifacts:
        fingerprint.update(artifact.name.encode("utf-8"))
        fingerprint.update(artifact.read_bytes())
    digest = fingerprint.hexdigest()[:20]
    cache = Path(os.environ.get("GOOD_STUDENT_RUNTIME") or Path.home() / ".cache/good-student-mcp")
    cache.mkdir(parents=True, exist_ok=True)
    os.chmod(cache, 0o700)
    target = cache / f"{digest}-py{sys.version_info.major}{sys.version_info.minor}"

    if offline_wheels is not None:
        with installation_lock(cache / "bootstrap.lock"):
            if not (target / ".ready").is_file():
                unpack_offline_runtime(offline_wheels, target)
        return target, True

    # Fallback: if host Python already has jsonschema, unpack only the core wheel
    # so the tool works offline even on an unlisted Python minor version.
    try:
        import jsonschema  # noqa: F401

        core_target = cache / f"{digest}-core-py{sys.version_info.major}{sys.version_info.minor}"
        with installation_lock(cache / "bootstrap.lock"):
            if not (core_target / ".ready").is_file():
                unpack_offline_runtime([wheel], core_target)
        return core_target, True
    except ImportError:
        pass

    import venv

    interpreter = target / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    marker = target / ".ready"
    with installation_lock(cache / "bootstrap.lock"):
        if not marker.is_file() or not interpreter.is_file():
            venv.EnvBuilder(with_pip=True).create(target)
            subprocess.run(
                [
                    str(interpreter),
                    "-m",
                    "pip",
                    "install",
                    "--no-input",
                    "--disable-pip-version-check",
                    "--quiet",
                    "--constraint",
                    str(constraints),
                    str(wheel),
                ],
                check=True,
                env=runtime_environment(),
                stdout=sys.stderr,
                stderr=sys.stderr,
                timeout=120,
            )
            marker.write_text(digest, encoding="ascii")
    return interpreter, False


TOOL_NAMES = (
    "good_student_capabilities",
    "good_student_list_students",
    "good_student_create_student",
    "good_student_record_scores",
    "good_student_list_scores",
    "good_student_ingest_candidates",
    "good_student_list_pending",
    "good_student_confirm_questions",
    "good_student_review_questions",
    "good_student_analyze",
    "good_student_create_plan",
    "good_student_record_reassessment",
    "good_student_weekly_brief",
    "good_student_export_student",
    "good_student_delete_student",
    "good_student_doctor",
)


def _dispatch(tool_name: str, params: dict) -> dict:
    from good_student.service import Service

    if tool_name.startswith("mcp__good-student__"):
        tool_name = tool_name[len("mcp__good-student__") :]

    svc = Service()
    try:
        if tool_name == "good_student_capabilities":
            response = svc.capabilities()
            if response["ok"]:
                response["data"]["tools"] = [*response["data"]["tools"], "good_student_review_questions"]
            return response
        if tool_name == "good_student_list_students":
            return svc.list_students()
        if tool_name == "good_student_create_student":
            return svc.create_student(
                params["display_name"],
                params.get("grade"),
                params.get("active_subjects"),
                params.get("goals"),
                params.get("idempotency_key"),
            )
        if tool_name == "good_student_record_scores":
            return svc.record_scores(
                params["student_id"],
                params["records"],
                params.get("idempotency_key"),
            )
        if tool_name == "good_student_list_scores":
            return svc.list_scores(
                params["student_id"],
                subject=params.get("subject"),
                assessment_type=params.get("assessment_type"),
                term=params.get("term"),
                from_date=params.get("from_date"),
                to_date=params.get("to_date"),
            )
        if tool_name == "good_student_ingest_candidates":
            return svc.ingest_candidates(
                params["student_id"],
                params["batch"],
                params.get("host", "core"),
                params.get("ttl_hours", 24),
                params.get("captured_at"),
                params.get("idempotency_key"),
            )
        if tool_name == "good_student_list_pending":
            return svc.list_pending(params["student_id"])
        if tool_name == "good_student_confirm_questions":
            items = params["items"]
            idempotency_key = params.get("idempotency_key")
            if idempotency_key is None:
                content = json.dumps(items, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                idempotency_key = "mcp-confirm-" + hashlib.sha256(content.encode("utf-8")).hexdigest()
            return svc.confirm_questions(params["student_id"], items, idempotency_key)
        if tool_name == "good_student_review_questions":
            return svc.review_questions(
                params["student_id"],
                params.get("attempt_id"),
                params.get("search", ""),
                params.get("limit", 5),
            )
        if tool_name == "good_student_analyze":
            return svc.analyze(params["student_id"], params.get("persist_snapshot", True))
        if tool_name == "good_student_create_plan":
            return svc.create_plan(params["student_id"], params.get("idempotency_key"))
        if tool_name == "good_student_record_reassessment":
            return svc.record_reassessment(
                params["student_id"],
                params["kc_id"],
                params["correct_count"],
                params["total_count"],
                params.get("is_new_variant", True),
                params.get("no_hints", True),
                params.get("action_id"),
                params.get("time_seconds"),
                params.get("self_reported_confidence"),
                params.get("completed_at"),
                params.get("idempotency_key"),
            )
        if tool_name == "good_student_weekly_brief":
            return svc.weekly_brief(params["student_id"])
        if tool_name == "good_student_export_student":
            return svc.export_student(params["student_id"])
        if tool_name == "good_student_delete_student":
            return svc.delete_student(
                params["student_id"],
                params.get("confirm_phrase"),
                params.get("idempotency_key"),
            )
        if tool_name == "good_student_doctor":
            return svc.doctor()
        return {
            "ok": False,
            "error": {
                "code": "invalid_argument",
                "message": f"未知工具：{tool_name}。可用工具：{', '.join(TOOL_NAMES)}",
            },
        }
    finally:
        svc.close()


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="run_tool.py",
        description="Run bundled good-student tools locally when stdio MCP is not loaded.",
    )
    parser.add_argument("--list", action="store_true", help="List available tool names and exit.")
    parser.add_argument("tool_name", nargs="?", help="Tool name (e.g. good_student_list_students)")
    parser.add_argument("json_args", nargs="?", default=None, help="JSON object string of tool arguments")
    parser.add_argument("--args-file", default=None, help="Path to a JSON file containing tool arguments")
    parser.add_argument("--args-stdin", action="store_true", help="Read JSON tool arguments from stdin")
    return parser.parse_args(argv)


def _emit(payload: dict) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if payload.get("ok") else 1


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = _parse_args(raw_argv)
    if args.list:
        return _emit({"ok": True, "data": {"tools": list(TOOL_NAMES)}})
    if not args.tool_name:
        return _emit(
            {
                "ok": False,
                "error": {"code": "invalid_argument", "message": "请提供 tool_name 或 --list"},
            }
        )

    package_root = Path(__file__).resolve().parents[1]
    if os.environ.get("GOOD_STUDENT_TOOL_EXEC") == "1":
        runtime, in_process = None, True
    else:
        try:
            runtime, in_process = prepare_runtime(package_root, raw_argv)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
            return _emit(
                {
                    "ok": False,
                    "error": {"code": "runtime_unavailable", "message": f"本地工具启动失败：{exc}"},
                }
            )

    if not in_process:
        env = runtime_environment()
        env["GOOD_STUDENT_TOOL_EXEC"] = "1"
        os.execve(str(runtime), [str(runtime), str(Path(__file__).resolve()), *raw_argv], env)

    if runtime is not None and str(runtime) not in sys.path:
        sys.path.insert(0, str(runtime))

    try:
        if args.args_file:
            raw_json = Path(args.args_file).read_text(encoding="utf-8")
        elif args.args_stdin:
            raw_json = sys.stdin.read()
        elif args.json_args is not None:
            raw_json = args.json_args
        else:
            raw_json = "{}"
        params = json.loads(raw_json) if raw_json.strip() else {}
        if not isinstance(params, dict):
            raise ValueError("工具参数必须是 JSON 对象")
    except (OSError, ValueError) as exc:
        return _emit(
            {
                "ok": False,
                "error": {"code": "invalid_argument", "message": f"参数解析失败：{exc}"},
            }
        )

    try:
        result = _dispatch(args.tool_name, params)
    except KeyError as exc:
        result = {
            "ok": False,
            "error": {"code": "invalid_argument", "message": f"缺少必填参数：{exc}"},
        }
    except Exception as exc:  # pragma: no cover - defensive fallback
        result = {
            "ok": False,
            "error": {"code": "internal_error", "message": f"工具执行失败：{exc}"},
        }
    return _emit(result)


if __name__ == "__main__":
    raise SystemExit(main())
