#!/usr/bin/env python3
"""Build the three WorkBuddy upload archives from repository sources.

Archives:
- Skill archive: independently installable Skill market asset.
- Connector archive: CLI + Skill connector. The Good-student wheel is built
  from the repository and **bundled inside** the connector package
  (``pkg/*.whl``); ``cli.json`` declares WorkBuddy's managed Python runtime so
  installation runs ``python -m pip install ./pkg/<wheel>`` — no PyPI
  publishing and no uvx required. (jsonschema 等运行依赖由平台托管 pip 解析。)
- Expert archive: independently runnable WorkBuddy expert with an embedded
  Skill, stdio MCP declaration, isolated Python bootstrap, and bundled wheel.

The script validates the expert package against WorkBuddy platform constraints
(display description length, tag/quick prompt counts, avatar size, dependency
declaration) before zipping, so upload-time parse failures are caught early.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKBUDDY = ROOT / "packages" / "workbuddy"

_KEBAB_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
_CPYTHON_ABI3_WHEEL = re.compile(r"(.+)-cp3(\d+)-abi3-(.+)\.whl")


class ValidationError(RuntimeError):
    """A package violates a WorkBuddy platform constraint."""


def _write_zip(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(destination, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(p for p in source.rglob("*") if p.is_file()):
            archive.write(path, path.relative_to(source).as_posix())


def _png_dimensions(path: Path) -> tuple[int, int]:
    with path.open("rb") as handle:
        header = handle.read(24)
    if header[:8] != b"\x89PNG\r\n\x1a\n" or header[12:16] != b"IHDR":
        raise ValidationError(f"{path} 不是有效的 PNG 文件")
    width, height = struct.unpack(">II", header[16:24])
    return width, height


def _check(condition: bool, message: str) -> None:
    if not condition:
        raise ValidationError(message)


def _project_version() -> str:
    match = re.search(
        r'^version\s*=\s*"([^"]+)"',
        (ROOT / "pyproject.toml").read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    if not match:
        raise ValidationError("无法从 pyproject.toml 读取 version")
    return match.group(1)


def _build_wheel(work_dir: Path) -> Path:
    """从仓库构建 wheel，返回 wheel 路径。"""
    out_dir = work_dir / "wheel"
    out_dir.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [sys.executable, "-m", "build", "--wheel", "--outdir", str(out_dir), str(ROOT)],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise ValidationError(f"wheel 构建失败（需要 pip install build）：\n{proc.stderr[-2000:]}")
    wheels = list(out_dir.glob("*.whl"))
    _check(len(wheels) == 1, "wheel 构建产物不唯一")
    return wheels[0]


def stage_connector(work_dir: Path) -> Path:
    """把 connector/ 复制到暂存目录，注入 cli.json 与内置 wheel，返回暂存路径。"""
    staged = work_dir / "connector"
    shutil.copytree(WORKBUDDY / "connector", staged)
    (staged / "cli.template.json").unlink()

    wheel = _build_wheel(work_dir)
    pkg = staged / "pkg"
    pkg.mkdir(exist_ok=True)
    shutil.copy2(wheel, pkg / wheel.name)

    template = (WORKBUDDY / "connector" / "cli.template.json").read_text(encoding="utf-8")
    (staged / "cli.json").write_text(
        template.replace("${WHEEL_FILENAME}", wheel.name), encoding="utf-8"
    )
    return staged


def stage_expert(work_dir: Path) -> Path:
    """暂存可独立运行的专家包，注入内嵌 Skill、MCP 配置和核心 wheel。"""
    staged = work_dir / "expert"
    shutil.copytree(WORKBUDDY / "expert", staged)

    wheel = _build_wheel(work_dir)
    pkg = staged / "pkg"
    pkg.mkdir(exist_ok=True)
    shutil.copy2(wheel, pkg / wheel.name)
    bundle_expert_runtime(staged, wheel)

    # The expert has an MCP-specific Skill. Reuse only the shared state/error
    # references so CLI instructions from the standalone connector cannot
    # contradict the expert's MCP workflow.
    shared_refs = ROOT / "skills" / "good-student" / "references"
    expert_refs = staged / "skills" / "good-student" / "references"
    expert_refs.mkdir(parents=True, exist_ok=True)
    for reference in ("error-registry.md", "state-machines.md"):
        shutil.copy2(shared_refs / reference, expert_refs / reference)

    (staged / ".mcp.json").write_text(
        (staged / ".mcp.template.json").read_text(encoding="utf-8"), encoding="utf-8"
    )
    (staged / ".mcp.template.json").unlink()
    return staged


def bundle_expert_runtime(staged: Path, wheel: Path) -> None:
    """Bundle binary dependencies for the review sandbox and the build host."""
    import platform

    wheelhouse = staged / "wheelhouse"
    constraints = staged / "runtime-constraints.txt"
    targets = []
    common = [sys.executable, "-m", "pip", "--disable-pip-version-check", "download",
              "--only-binary=:all:", "--constraint", str(constraints)]
    linux_platforms = ["--platform", "manylinux_2_28_x86_64",
                       "--platform", "manylinux2014_x86_64", "--implementation", "cp"]
    host = [platform.system(), platform.machine(), f"{sys.version_info.major}.{sys.version_info.minor}"]
    linux_versions = ["3.11", "3.12"]
    linux_host = host[:2] == ["Linux", "x86_64"] and sys.implementation.name == "cpython"
    # A native download on a newer Linux runner can add a second abi3 wheel
    # for a newer glibc. Resolve the host against the same baseline instead.
    if linux_host and host[2] not in linux_versions:
        linux_versions.append(host[2])
    build_targets = [
        (["Linux", "x86_64", version], [*linux_platforms, "--python-version", version])
        for version in linux_versions
    ]
    if not linux_host:
        build_targets.append((host, []))
    wheelhouse.mkdir()
    with tempfile.TemporaryDirectory() as temp:
        for index, (target, args) in enumerate(build_targets):
            download = Path(temp) / str(index)
            subprocess.run([*common, *args, "--dest", str(download), f"{wheel}[mcp]"], check=True)
            names = []
            for dependency in sorted(download.glob("*.whl")):
                if dependency.name == wheel.name:
                    continue
                with zipfile.ZipFile(dependency) as archive:
                    _check(not any(member.split("/", 1)[0].endswith(".data") or member.endswith(".pth")
                                   for member in archive.namelist()),
                           f"离线 wheel 不能直接加载：{dependency.name}")
                names.append(dependency.name)
                shutil.copy2(dependency, wheelhouse / dependency.name)
            targets = [entry for entry in targets if entry["target"] != target]
            targets.append({"target": target, "wheels": names})
    share_abi3_wheels(wheelhouse, targets)
    (staged / "offline-targets.json").write_text(json.dumps(targets) + "\n", encoding="utf-8")


def share_abi3_wheels(wheelhouse: Path, targets: list[dict]) -> None:
    """Use the lowest compatible CPython stable ABI for an identical build and platform."""
    variants = {}
    for wheel in wheelhouse.glob("*.whl"):
        match = _CPYTHON_ABI3_WHEEL.fullmatch(wheel.name)
        if match:
            build, minor, platforms = match.groups()
            variants.setdefault((build, platforms), []).append((int(minor), wheel))

    replacements = {}
    for group in variants.values():
        group.sort()
        shared = group[0][1]
        for _, redundant in group[1:]:
            replacements[redundant.name] = shared.name
            redundant.unlink()
    for target in targets:
        target["wheels"] = [replacements.get(name, name) for name in target["wheels"]]



def validate_expert(source: Path) -> None:
    """Validate the expert package against WorkBuddy platform rules."""
    plugin_path = source / ".codebuddy-plugin" / "plugin.json"
    _check(plugin_path.is_file(), "缺少 .codebuddy-plugin/plugin.json")
    plugin = json.loads(plugin_path.read_text(encoding="utf-8"))

    _check(_KEBAB_RE.match(plugin.get("name", "")) is not None, "name 必须是小写 kebab-case")
    _check(plugin.get("expertType") == "agent", "expertType 必须为 agent")
    agent_name = plugin.get("agentName", "")
    agent_file = source / "agents" / f"{agent_name}.md"
    _check(agent_name and agent_file.is_file(), f"缺少 agents/{agent_name}.md")
    _check(agent_file.read_text(encoding="utf-8").lstrip().startswith("---"),
           f"agents/{agent_name}.md 缺少 YAML frontmatter")

    desc_zh = plugin.get("displayDescription", {}).get("zh", "")
    _check(40 <= len(desc_zh) <= 50,
           f"displayDescription.zh 必须 40-50 字，当前 {len(desc_zh)} 字")

    for field in ("displayName", "profession", "displayDescription", "defaultInitPrompt"):
        value = plugin.get(field, {})
        _check(bool(value.get("zh")) and bool(value.get("en")),
               f"{field} 必须同时提供 zh 和 en")

    tags = plugin.get("tags", [])
    _check(len(tags) == 3, f"tags 必须固定 3 个，当前 {len(tags)} 个")
    quick = plugin.get("quickPrompts", [])
    _check(len(quick) == 3, f"quickPrompts 必须固定 3 个，当前 {len(quick)} 个")
    init = plugin.get("defaultInitPrompt", {})
    _check(init.get("zh") == quick[0].get("zh") and init.get("en") == quick[0].get("en"),
           "defaultInitPrompt 必须与第一条 quickPrompt 一致")

    _check(plugin.get("categoryId", "").startswith("15-"), "categoryId 应为 15-Education")
    _check("dependencies" not in plugin,
           "专家通过根目录 .mcp.json 声明 MCP；兼容 WorkBuddy 本地清单校验")
    _check(plugin.get("skills") == ["./skills/good-student"],
           "专家必须预加载内嵌 good-student Skill")

    mcp = json.loads((source / ".mcp.json").read_text(encoding="utf-8"))
    _check("preAuth" not in mcp, "专家启动不得依赖连接器 preAuth 安装流程")
    servers = mcp.get("mcpServers", {})
    _check(set(servers) == {"good-student"}, ".mcp.json 必须仅声明 good-student Server")
    server = servers["good-student"]
    _check(server.get("type") == "stdio", "内嵌 MCP 必须使用 stdio")
    _check(server.get("command") == "python3", "MCP 必须从 Python 启动包内引导脚本")
    _check(server.get("args") == ["./bin/start_mcp.py"],
           "MCP 引导脚本必须使用 WorkBuddy 可解析的包内相对路径")
    _check("cwd" not in server and "${CODEBUDDY_PLUGIN_" not in json.dumps(server),
           "MCP 配置不得依赖仅在 CodeBuddy 插件环境中验证的占位符")
    _check((source / "bin/start_mcp.py").is_file(), "专家包缺少 MCP 冷启动引导脚本")
    _check((source / "bin/run_tool.py").is_file(), "专家包缺少 MCP 未加载时的本地工具执行器")
    _check((source / "runtime-constraints.txt").is_file(), "专家包缺少经验证的依赖版本约束")
    _check(server.get("x-workbuddy", {}).get("auth", {}).get("type") == "none",
           "本地 MCP 必须声明无需认证")

    wheels = list((source / "pkg").glob("*.whl"))
    _check(len(wheels) == 1, "专家 pkg/ 必须有且仅有一个内置 wheel")
    _check((source / "offline-targets.json").is_file() and any((source / "wheelhouse").glob("*.whl")),
           "专家包缺少离线运行依赖")
    _check(not (source / "cli.json").exists(), "专家包不应携带无效的 CLI 预安装配置")
    _check((source / "skills" / "good-student" / "SKILL.md").is_file(),
           "专家包缺少内嵌 good-student Skill")
    skill_text = (source / "skills" / "good-student" / "SKILL.md").read_text(encoding="utf-8")
    _check("good_student_ingest_candidates" in skill_text,
           "专家 Skill 必须指导调用 MCP 候选录入工具")
    _check("bin/run_tool.py" in skill_text,
           "专家 Skill 必须提供 MCP 未加载时的 bin/run_tool.py 本地回退路径")
    _check("good-student` CLI" in skill_text,
           "专家 Skill 必须明确排除未随包安装的全局 CLI，避免调用方式冲突")
    _check("good-student capabilities" not in skill_text,
           "专家 MCP Skill 不得把全局 CLI 命令当作工具调用")

    avatar = source / plugin.get("avatar", "")
    _check(avatar.is_file(), f"缺少头像 {plugin.get('avatar')}")
    _check(avatar.stat().st_size < 500 * 1024,
           f"头像超过 500KB：{avatar.stat().st_size} bytes")
    _check(_png_dimensions(avatar) == (512, 512), "头像必须是 512×512 PNG")


def validate_connector(source: Path) -> None:
    """校验**暂存后**的连接器目录（含构建期生成的 cli.json 与 pkg/*.whl）。"""
    meta = json.loads((source / "connector-meta.json").read_text(encoding="utf-8"))
    _check(_KEBAB_RE.match(meta.get("source", "")) is not None, "connector source 必须 kebab-case")
    _check(meta.get("type") == "cli", "connector type 必须为 cli（CLI + Skill 方案）")
    for field in ("name", "name_zh", "name_en", "description", "description_zh", "description_en"):
        _check(bool(meta.get(field)), f"connector-meta.json 缺少 {field}")
    for field in ("examples_zh", "examples_en"):
        examples = meta.get(field, [])
        _check(2 <= len(examples) <= 5, f"{field} 建议 2-5 条，当前 {len(examples)} 条")
    _check("minWorkbuddyVersion" in meta,
           "使用 runtime python（5.0.0）必须声明 minWorkbuddyVersion")

    cli = json.loads((source / "cli.json").read_text(encoding="utf-8"))
    _check(cli.get("runtime", {}).get("type") == "python", "cli.json 必须声明 python 托管运行时")
    init = cli.get("init", {})
    _check(set(init) == {"darwin", "linux", "win32"}, "cli.json init 必须覆盖 darwin/linux/win32")
    wheels = list((source / "pkg").glob("*.whl"))
    _check(len(wheels) == 1, "pkg/ 必须有且仅有一个内置 wheel")
    for platform, command in init.items():
        _check(f"./pkg/{wheels[0].name}" in command,
               f"init.{platform} 必须安装内置 wheel ./pkg/{wheels[0].name}")
    forbidden = ("uvx", "token", "secret", "password")
    blob = json.dumps(cli).lower() + json.dumps(meta).lower()
    for word in forbidden:
        _check(word not in blob, f"连接器配置不得包含 {word}")
    _check(not (source / "mcp.json").exists(), "CLI 方案不得再携带 mcp.json")
    _check((source / "icon.svg").is_file(), "缺少 icon.svg")
    _check((source / "skills" / "good-student" / "SKILL.md").is_file(),
           "缺少连接器内嵌 Skill（CLI 方案强烈推荐）")


def validate_skill(source: Path) -> None:
    skill = source / "skills" / "good-student" / "SKILL.md"
    _check(skill.is_file(), "缺少 skills/good-student/SKILL.md")
    text = skill.read_text(encoding="utf-8")
    _check(text.lstrip().startswith("---"), "SKILL.md 缺少 YAML frontmatter")
    for field in ("name:", "description:", "description_zh:", "description_en:", "version:", "author:"):
        _check(field in text, f"SKILL.md frontmatter 缺少 {field}")


def build(output_dir: Path) -> list[Path]:
    with tempfile.TemporaryDirectory() as tmp:
        staged_connector = stage_connector(Path(tmp))
        staged_expert = stage_expert(Path(tmp))
        validate_skill(WORKBUDDY / "skill")
        validate_connector(staged_connector)
        validate_expert(staged_expert)
        _check(
            (staged_expert / "skills/good-student/references/error-registry.md").read_bytes()
            == (ROOT / "skills/good-student/references/error-registry.md").read_bytes(),
            "专家 Skill 的 error-registry.md 与共享源不一致",
        )
        _check(
            (staged_expert / "skills/good-student/references/state-machines.md").read_bytes()
            == (ROOT / "skills/good-student/references/state-machines.md").read_bytes(),
            "专家 Skill 的 state-machines.md 与共享源不一致",
        )
        archives = [
            (WORKBUDDY / "skill", output_dir / "good-student-workbuddy-skill.zip"),
            (staged_connector, output_dir / "good-student-workbuddy-connector.zip"),
            (staged_expert, output_dir / "good-student-workbuddy-expert.zip"),
        ]
        built = []
        for source, destination in archives:
            _write_zip(source, destination)
            if source == staged_expert:
                _check(destination.stat().st_size < 20_000_000, "专家包超过平台 20 MB 上传限制")
            built.append(destination)
    return built


def main() -> int:
    parser = argparse.ArgumentParser(description="构建并校验 WorkBuddy Skill、CLI 连接器、专家上传包")
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=WORKBUDDY / "dist",
        help="输出目录，默认 packages/workbuddy/dist",
    )
    args = parser.parse_args()
    try:
        built = build(args.output_dir)
    except ValidationError as exc:
        parser.exit(1, f"校验失败：{exc}\n")
    for archive in built:
        print(archive)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
