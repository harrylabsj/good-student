"""WorkBuddy upload package contract checks."""

import asyncio
import json
import os
import runpy
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKBUDDY = REPO_ROOT / "packages" / "workbuddy"


def test_expert_photo_consent_distinguishes_host_processing_and_local_records():
    for path in ("agents/wrong-book-coach.md", "skills/good-student/SKILL.md"):
        text = (WORKBUDDY / "expert" / path).read_text()
        assert "照片由当前 WorkBuddy 会话配置的模型处理" in text
        assert "传输及保留取决于宿主和模型服务设置" in text
        assert "错题本的 SQLite 在本机" in text
        assert "数据只存在本机" not in text and "不上传原图到其他服务" not in text


def test_expert_keeps_visual_student_answers_separate_from_the_answer_key():
    for path in ("agents/wrong-book-coach.md", "skills/good-student/SKILL.md"):
        text = (WORKBUDDY / "expert" / path).read_text()
        assert all(x in text for x in ("逐字转写", "错拼", "词尾", "单位", "student_answer", "correct_answer"))


def test_skill_manifest_has_workbuddy_market_fields():
    text = (WORKBUDDY / "skill/skills/good-student/SKILL.md").read_text(encoding="utf-8")
    frontmatter = text.split("---", 2)[1]
    assert "display_name:" in frontmatter
    assert "description_zh:" in frontmatter
    assert "description_en:" in frontmatter
    assert "version:" in frontmatter
    assert "author:" in frontmatter


def test_connector_metadata_and_cli_config_are_publish_safe(tmp_path):
    import importlib.util

    metadata = json.loads((WORKBUDDY / "connector/connector-meta.json").read_text(encoding="utf-8"))
    assert metadata["source"] == "good-student"
    assert metadata["type"] == "cli"
    assert len(metadata["examples_zh"]) >= 2
    assert len(metadata["examples_en"]) >= 2
    assert "minWorkbuddyVersion" in metadata  # runtime python 自 5.0.0 起支持

    # 通过真实构建验证暂存产物：cli.json 注入 wheel 文件名，pkg/ 内置 wheel
    spec = importlib.util.spec_from_file_location(
        "build_workbuddy_packages", REPO_ROOT / "scripts/build_workbuddy_packages.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    staged = module.stage_connector(tmp_path)
    config = json.loads((staged / "cli.json").read_text(encoding="utf-8"))
    assert config["runtime"]["type"] == "python"
    assert set(config["init"]) == {"darwin", "linux", "win32"}
    wheels = list((staged / "pkg").glob("*.whl"))
    assert len(wheels) == 1
    assert f"./pkg/{wheels[0].name}" in config["init"]["darwin"]
    assert not (staged / "mcp.json").exists()
    blob = json.dumps(config).lower() + json.dumps(metadata).lower()
    for word in ("uvx", "token", "secret"):
        assert word not in blob


def test_same_platform_wheels_share_the_lowest_compatible_stable_abi(tmp_path):
    share = runpy.run_path(str(REPO_ROOT / "scripts/build_workbuddy_packages.py"))["share_abi3_wheels"]
    low = "crypto-1.0-cp39-abi3-manylinux_2_28_x86_64.whl"
    high = "crypto-1.0-cp311-abi3-manylinux_2_28_x86_64.whl"
    newer_version = "crypto-2.0-cp311-abi3-manylinux_2_28_x86_64.whl"
    other_platform = "crypto-1.0-cp311-abi3-macosx_11_0_arm64.whl"
    interpreter_specific = "crypto-1.0-cp311-cp311-manylinux_2_28_x86_64.whl"
    for name in (low, high, newer_version, other_platform, interpreter_specific):
        (tmp_path / name).touch()
    targets = [
        {"target": ["Linux", "x86_64", "3.10"], "wheels": [low]},
        {"target": ["Linux", "x86_64", "3.11"], "wheels": [high, interpreter_specific]},
        {"target": ["Linux", "x86_64", "3.12"], "wheels": [newer_version]},
        {"target": ["Darwin", "arm64", "3.11"], "wheels": [other_platform]},
    ]

    share(tmp_path, targets)

    assert [target["wheels"] for target in targets] == [
        [low], [low, interpreter_specific], [newer_version], [other_platform]
    ]
    assert {wheel.name for wheel in tmp_path.glob("*.whl")} == {
        low, newer_version, other_platform, interpreter_specific
    }


def test_built_archives_have_expected_roots(tmp_path):
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "build_workbuddy_packages", REPO_ROOT / "scripts/build_workbuddy_packages.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    archives = module.build(tmp_path)
    assert len(archives) == 3
    with zipfile.ZipFile(archives[0]) as archive:
        names = set(archive.namelist())
        assert "skills/good-student/SKILL.md" in names
    with zipfile.ZipFile(archives[1]) as archive:
        names = set(archive.namelist())
        assert "connector-meta.json" in names
        assert "cli.json" in names
        assert any(n.startswith("pkg/") and n.endswith(".whl") for n in names)
        assert "mcp.json" not in names
        assert "skills/good-student/SKILL.md" in names
    with zipfile.ZipFile(archives[2]) as archive:
        names = set(archive.namelist())
        assert ".codebuddy-plugin/plugin.json" in names
        assert ".mcp.json" in names
        assert "cli.json" not in names
        assert "bin/start_mcp.py" in names
        assert "bin/run_tool.py" in names
        assert "runtime-constraints.txt" in names
        assert "agents/wrong-book-coach.md" in names
        assert "avatars/expert.png" in names
        assert "skills/good-student/SKILL.md" in names
        assert "skills/good-student/references/error-registry.md" in names
        assert "skills/good-student/references/state-machines.md" in names
        assert any(n.startswith("pkg/") and n.endswith(".whl") for n in names)
        assert ".mcp.template.json" not in names
        assert "cli.template.json" not in names


def test_expert_manifest_matches_platform_constraints():
    plugin = json.loads(
        (WORKBUDDY / "expert/.codebuddy-plugin/plugin.json").read_text(encoding="utf-8")
    )
    assert plugin["expertType"] == "agent"
    assert plugin["agentName"] == "wrong-book-coach"
    assert 40 <= len(plugin["displayDescription"]["zh"]) <= 50
    assert len(plugin["tags"]) == 3
    assert len(plugin["quickPrompts"]) == 3
    assert plugin["defaultInitPrompt"] == plugin["quickPrompts"][0]
    assert plugin["categoryId"] == "15-Education"
    assert plugin["version"] == "1.2.1"
    assert plugin["quickPrompts"] == [
        {"zh": "拍照录入一道错题", "en": "Snap & add a wrong question"},
        {"zh": "今天复习错题", "en": "Review wrong questions today"},
        {"zh": "整理本周最易错", "en": "This week's top weak points"},
    ]
    assert "dependencies" not in plugin
    assert plugin["skills"] == ["./skills/good-student"]
    assert "token" not in json.dumps(plugin).lower()
    avatar = WORKBUDDY / "expert" / plugin["avatar"]
    assert avatar.is_file() and avatar.stat().st_size < 500 * 1024
    skill_text = (WORKBUDDY / "expert/skills/good-student/SKILL.md").read_text(encoding="utf-8")
    skill_frontmatter = skill_text.split("---", 2)[1]
    assert "version: 1.2.1" in skill_frontmatter


def test_expert_three_task_entries_and_wrong_card_contract():
    plugin_text = (WORKBUDDY / "expert/.codebuddy-plugin/plugin.json").read_text(encoding="utf-8")
    agent = (WORKBUDDY / "expert/agents/wrong-book-coach.md").read_text(encoding="utf-8")
    skill = (WORKBUDDY / "expert/skills/good-student/SKILL.md").read_text(encoding="utf-8")
    required = (
        "拍照录入一道错题", "今天复习错题", "整理本周最易错",
        "错题卡", "原题", "你的作答", "解法", "错因", "关键纠错点", "可选巩固题",
        "暂无已确认错题", "本周暂无新增错题", "来一道巩固题", "不计入复测",
        "good_student_review_questions", "good_student_weekly_brief",
    )
    for text in (agent, skill):
        for phrase in required:
            assert phrase in text, phrase
        for phrase in ("concept_gap", "概念不清", "步骤错误", "审题", "计算", "遗忘", "检查不足", "错因待确认"):
            assert phrase in text, phrase
    forbidden = (
        "间隔复习", "D+1", "D+3", "D+7", "已掌握", "已独立通过变式",
        "变式检验", "复习状态", "掌握率", "正确率", "复习次数",
    )
    for text in (plugin_text, agent, skill):
        for word in forbidden:
            assert word not in text, word


def test_expert_skill_uses_mcp_contract_with_local_runner_fallback():
    skill = (WORKBUDDY / "expert/skills/good-student/SKILL.md").read_text(encoding="utf-8")
    agent = (WORKBUDDY / "expert/agents/wrong-book-coach.md").read_text(encoding="utf-8")
    assert "good_student_ingest_candidates" in skill
    assert "good_student_confirm_questions" in skill
    assert "bin/run_tool.py" in skill
    assert "bin/run_tool.py" in agent
    assert "不要调用未随包安装的全局 `good-student` CLI 命令" in skill
    assert "good-student capabilities" not in skill
    assert "家长明确确认" in skill


def test_embedded_expert_local_tool_runner_covers_all_three_entries(tmp_path):
    """Verify bin/run_tool.py works offline end-to-end when stdio MCP is not loaded."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "build_workbuddy_packages", REPO_ROOT / "scripts/build_workbuddy_packages.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    staged = module.stage_expert(tmp_path / "expert fallback")
    runner = staged / "bin/run_tool.py"
    env = os.environ.copy()
    for key in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "GOOD_STUDENT_SCHEMA_DIR"):
        env.pop(key, None)
    env["GOOD_STUDENT_RUNTIME"] = str(tmp_path / "runtime")
    env["GOOD_STUDENT_DATA"] = str(tmp_path / "student-data")
    env["PIP_NO_INDEX"] = "1"
    env["PIP_NO_CACHE_DIR"] = "1"

    def run_tool(tool_name: str, payload: dict | None = None, *, via_file: bool = False) -> dict:
        cmd = [sys.executable, str(runner), tool_name]
        if via_file:
            args_path = tmp_path / f"{tool_name}.json"
            args_path.write_text(json.dumps(payload or {}, ensure_ascii=False), encoding="utf-8")
            cmd.extend(["--args-file", str(args_path)])
        elif payload is not None:
            cmd.append(json.dumps(payload, ensure_ascii=False))
        proc = subprocess.run(cmd, cwd=tmp_path, env=env, capture_output=True, text=True)
        assert proc.returncode == 0, f"{tool_name} failed: stdout={proc.stdout} stderr={proc.stderr}"
        result = json.loads(proc.stdout)
        assert result["ok"] is True, result
        return result["data"]

    assert run_tool("good_student_doctor")["ok"] is True
    created = run_tool("good_student_create_student", {"display_name": "测试同学", "grade": "五年级"})
    student_id = created["student"]["id"]
    students = run_tool("good_student_list_students")["students"]
    assert any(s["id"] == student_id for s in students)

    batch = {
        "schema_version": 1,
        "source": {"source_type": "text", "source_ref": "test-entry-1", "page_count": 1},
        "questions": [
            {
                "source_locator": "page-1-question-1",
                "subject": {"value": "数学", "confidence": 0.95},
                "grade": {"value": "五年级", "confidence": 0.9},
                "question_text": "计算：3/4 + 1/6 = ?",
                "student_answer": "4/10",
                "correct_answer": "11/12",
                "is_wrong": True,
                "knowledge_candidates": [{"label": "异分母分数加法", "confidence": 0.9}],
                "error_reason_candidates": [{"code": "concept_gap", "confidence": 0.8}],
                "extraction_confidence": 0.9,
                "needs_confirmation": True,
                "uncertain_fields": [],
            }
        ],
        "warnings": [],
    }
    run_tool("good_student_ingest_candidates", {"student_id": student_id, "batch": batch}, via_file=True)
    pending = run_tool("good_student_list_pending", {"student_id": student_id})["pending"]
    assert len(pending) == 1
    confirmed = run_tool(
        "good_student_confirm_questions",
        {"student_id": student_id, "items": [{"candidate_id": pending[0]["candidate_id"], "action": "confirm"}]},
    )
    assert len(confirmed["applied"]) == 1
    assert confirmed["applied"][0]["attempt_id"]

    reviewed = run_tool("good_student_review_questions", {"student_id": student_id})
    assert len(reviewed["questions"]) == 1
    assert reviewed["questions"][0]["question_text"] == "计算：3/4 + 1/6 = ?"

    brief = run_tool("good_student_weekly_brief", {"student_id": student_id})
    assert brief["new_wrong_count"] == 1
    assert "window" in brief


def test_embedded_expert_cold_and_warm_start_from_config(tmp_path):
    """Launch the generated config without installing anything in the child first."""
    import importlib.util

    import pytest
    from mcp.client.stdio import StdioServerParameters, stdio_client

    from mcp import ClientSession

    pytest.importorskip("mcp")
    spec = importlib.util.spec_from_file_location(
        "build_workbuddy_packages", REPO_ROOT / "scripts/build_workbuddy_packages.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    staged = module.stage_expert(tmp_path / "package with spaces")
    config = json.loads((staged / ".mcp.json").read_text())["mcpServers"]["good-student"]
    # WorkBuddy resolves ./ arguments to the mounted expert path on registration.
    assert config["args"] == ["./bin/start_mcp.py"]
    launcher = staged / config["args"][0]
    env = os.environ.copy()
    for key in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "GOOD_STUDENT_SCHEMA_DIR"):
        env.pop(key, None)
    env["GOOD_STUDENT_RUNTIME"] = str(tmp_path / "plugin data" / "runtime")
    env["GOOD_STUDENT_DATA"] = str(tmp_path / "student-data")
    env["PIP_NO_INDEX"] = "1"
    env["PIP_NO_CACHE_DIR"] = "1"
    # The GUI may run with only the system interpreter on PATH. On macOS,
    # this also exercises re-exec from the system Python to the bundled target.
    if sys.platform == "darwin" and Path("/opt/homebrew/bin/python3").exists():
        env["PATH"] = "/usr/bin:/bin"
    else:
        env["PATH"] = os.pathsep.join(p for p in env["PATH"].split(os.pathsep) if ".venv" not in p)
    server = StdioServerParameters(
        command=config["command"], args=[str(launcher)], env=env, cwd=str(tmp_path),
    )

    async def run_smoke(warm=False):
        async with stdio_client(server) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream, read_timeout_seconds=180) as session:
                await session.initialize()
                assert len((await session.list_tools()).tools) == 16

                async def call(name, args=None):
                    result = await session.call_tool(name, args or {})
                    assert not result.is_error, result
                    payload = json.loads(result.content[0].text)
                    assert payload["ok"], payload
                    return payload["data"]

                assert (await call("good_student_doctor"))["ok"] is True
                if warm:
                    students = await call("good_student_list_students")
                    assert any(s["display_name"] == "冷启动验收" for s in students["students"])
                else:
                    await call("good_student_create_student", {"display_name": "冷启动验收", "grade": "五年级"})

    asyncio.run(run_smoke())
    marker = next(Path(env["GOOD_STUDENT_RUNTIME"]).glob("*/.ready"))
    assert (marker.parent / "good_student" / "mcp_server.py").is_file()
    assert not (marker.parent / "pyvenv.cfg").exists()
    installed_at = marker.stat().st_mtime_ns
    # Reconnect offline without reinstalling or losing saved records.
    asyncio.run(run_smoke(warm=True))
    assert marker.stat().st_mtime_ns == installed_at


def test_incomplete_expert_reports_startup_error_on_stderr(tmp_path):
    package = tmp_path / "incomplete expert"
    (package / "bin").mkdir(parents=True)
    bootstrap = package / "bin/start_mcp.py"
    shutil.copy2(WORKBUDDY / "expert/bin/start_mcp.py", bootstrap)
    result = subprocess.run(
        [sys.executable, str(bootstrap)], cwd=tmp_path, capture_output=True, text=True,
    )
    assert result.returncode == 1
    assert result.stdout == ""
    assert "专家包缺少唯一的核心 wheel" in result.stderr
