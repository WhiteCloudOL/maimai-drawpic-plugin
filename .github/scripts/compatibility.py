"""生成兼容补丁，验证与发布均从同一个 main 提交构建。"""

from argparse import ArgumentParser
from pathlib import Path
from typing import Any, Dict, List, Tuple
import json
import os
import re
import subprocess


HOST = "Mai-with-u/MaiBot"
SDK = "Mai-with-u/maibot-plugin-sdk"
PLUGIN = "WhiteCloudOL/maimai-drawpic-plugin"
MANIFEST = Path("_manifest.json")
README = Path("README.md")
CHANGES = Path("changelog.md")
STATE = Path(".github/compatibility.json")
FILES = (MANIFEST, README, CHANGES, STATE)


def command(*args: str) -> str:
    return subprocess.check_output(args, text=True, encoding="utf-8").strip()


def read(path: Path) -> Dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def version(text: str) -> Tuple[int, int, int]:
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", text):
        raise ValueError(f"不支持的版本号 {text!r}")
    major, minor, patch = map(int, text.split("."))
    return major, minor, patch


def latest(repo: str) -> str:
    item = json.loads(command("gh", "api", f"repos/{repo}/releases/latest"))
    if item["draft"] or item["prerelease"]:
        raise ValueError(f"{repo} 未返回正式版本")
    tag = item["tag_name"]
    version(tag.removeprefix("v"))
    return tag


def host_entry(tag: str, sdk: str) -> Dict[str, str]:
    sha = command("gh", "api", f"repos/{HOST}/commits/{tag}", "--jq", ".sha")
    if not re.fullmatch("[0-9a-f]{40}", sha):
        raise ValueError("无效的宿主提交")
    return {"version": tag.removeprefix("v"), "sdk": sdk, "commit": sha}


def sdk_matrix(low: str, old: str, new: str) -> List[str]:
    numbers = {low, new}
    if version(new) > version(old):
        # 即使错过若干天的日检，也要逐一验证中间正式版本。
        tags = command(
            "gh",
            "api",
            "--paginate",
            f"repos/{SDK}/releases?per_page=100",
            "--jq",
            ".[] | select(.draft == false and .prerelease == false) | .tag_name",
        )
        for tag in tags.splitlines():
            number = tag.removeprefix("v")
            if re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", number) and version(old) < version(number) < version(new):
                numbers.add(number)
    return sorted(numbers, key=version)


def ceilings(manifest: Dict[str, Any], host: str, sdk: str) -> Tuple[str, str]:
    host_max = manifest["host_application"]["max_version"]
    sdk_max = manifest["sdk"]["max_version"]
    major, minor, _ = version(host)
    if (major, minor) > version(host_max)[:2]:
        host_max = f"{major}.{minor}.99"
    return host_max, max(sdk_max, sdk, key=version)


def remote(ref: str) -> str:
    result = command("git", "ls-remote", "--refs", "origin", ref)
    return result.split()[0] if result else ""


def verification_plan() -> Dict[str, Any]:
    """对当前提交执行只读验证，不生成候选版本或写入发布状态。"""
    manifest = read(MANIFEST)
    host, sdk = manifest["host_application"], manifest["sdk"]
    minimum = "v" + host["min_version"]
    latest_tag = latest(HOST)
    high_tag = latest_tag if (
        version(host["min_version"]) <= version(latest_tag.removeprefix("v")) <= version(host["max_version"])
    ) else minimum
    low = host_entry(minimum, sdk["min_version"])
    high = host_entry(high_tag, sdk["max_version"]) if high_tag != minimum else {**low, "sdk": sdk["max_version"]}
    return {
        "base": command("git", "rev-parse", "HEAD"),
        "version": manifest["version"],
        "verify_only": True,
        "sdks": sorted(set(sdk[key] for key in ("min_version", "max_version")), key=version),
        "hosts": {"include": [low] if low == high else [low, high]},
    }


def event_plan(event: str) -> Dict[str, Any]:
    if event in {"push", "pull_request"}:
        return verification_plan()
    if event not in {"schedule", "workflow_dispatch"}:
        raise ValueError("未知的兼容检查触发方式")
    proposal = plan()
    if not proposal and event == "workflow_dispatch":
        return verification_plan()
    return proposal


def plan() -> Dict[str, Any]:
    manifest = read(MANIFEST)
    current = manifest["version"]
    major, minor, patch = version(current)
    previous = latest(PLUGIN)
    base = command("git", "rev-parse", "HEAD")
    # 仅恢复已经原子推送、但创建 Release 中断的同一份补丁。
    if current != previous.removeprefix("v"):
        state = read(STATE) if STATE.exists() else {}
        if (
            state.get("version") != current
            or state.get("previous") != previous
            or version(current) <= version(previous.removeprefix("v"))
            or remote(f"refs/tags/v{current}") != base
        ):
            raise ValueError("main 版本和最新发行版不一致，停止自动发布")
        return {**state, "base": base, "resume": True}

    host_tag = latest(HOST)
    host = host_tag.removeprefix("v")
    sdk = latest(SDK).removeprefix("v")
    host_max, sdk_max = ceilings(manifest, host, sdk)
    old_sdk = manifest["sdk"]["max_version"]
    print(f"MaiBot {host} / SDK {sdk}，目标上限 {host_max} / {sdk_max}")
    if (host_max, sdk_max) == (manifest["host_application"]["max_version"], old_sdk):
        return {}
    if remote(f"refs/tags/v{major}.{minor}.{patch + 1}"):
        raise ValueError("候选标签已存在，停止自动发布")
    min_sdk = manifest["sdk"]["min_version"]
    low = host_entry("v" + manifest["host_application"]["min_version"], min_sdk)
    high = host_entry(host_tag, sdk_max)
    return {
        "base": base,
        "previous": previous,
        "version": f"{major}.{minor}.{patch + 1}",
        "host_max": host_max,
        "sdk_max": sdk_max,
        "sdks": sdk_matrix(min_sdk, old_sdk, sdk_max),
        "hosts": {"include": [low] if low == high else [low, high]},
        "resume": False,
    }


def version_range(low: str, high: str, *, badge: bool = False) -> str:
    if low == high:
        return low
    return low + ("%E2%80%93" if badge else "–") + high


def check() -> None:
    manifest = read(MANIFEST)
    readme = README.read_text(encoding="utf-8")
    if manifest["id"] != "maimai-drawpic-plugin" or manifest["manifest_version"] != 2:
        raise ValueError("插件清单不匹配")
    for key, badge in (("host_application", "MaiBot"), ("sdk", "Plugin%20SDK")):
        low, high = (manifest[key][field] for field in ("min_version", "max_version"))
        if version(low) > version(high) or f"{badge}-{version_range(low, high, badge=True)}-" not in readme:
            raise ValueError(f"{key} 版本范围或 README 徽章不一致")
    if version(manifest["host_application"]["min_version"]) < (1, 5, 0) or version(manifest["sdk"]["min_version"]) < (2, 24, 0):
        raise ValueError("不能降低已验证的最低运行版本")
    if version(manifest["host_application"]["max_version"])[2] != 99:
        raise ValueError("宿主兼容上限的补丁号必须保持 99")
    number = manifest["version"]
    sections = re.findall(r"^## ([0-9]+\.[0-9]+\.[0-9]+)$", CHANGES.read_text(encoding="utf-8"), re.M)
    if not sections or sections[0] != number or sections.count(number) != 1 or f"Plugin-{number}-" not in readme:
        raise ValueError("清单、README 和更新日志版本不一致")
    dependencies = {
        dep["name"] + dep["version_spec"] for dep in manifest["dependencies"] if dep["type"] == "python_package"
    }
    if dependencies != set(Path("requirements.txt").read_text(encoding="utf-8").splitlines()):
        raise ValueError("清单与 requirements.txt 的依赖不一致")
    for page in read(Path("webui.json"))["pages"]:
        if not Path(page["entry"]).is_file():
            raise ValueError("缺少 WebUI 入口")


def update_files(proposal: Dict[str, Any]) -> None:
    manifest = read(MANIFEST)
    old = manifest["version"]
    new = proposal["version"]
    readme = README.read_text(encoding="utf-8").replace(f"Plugin-{old}-", f"Plugin-{new}-")
    manifest["version"] = new
    for key, target in (("host_application", "host_max"), ("sdk", "sdk_max")):
        bounds = manifest[key]
        previous, updated = bounds["max_version"], proposal[target]
        if version(updated) < version(previous):
            raise ValueError("不能降低兼容上限")
        badge = "MaiBot" if key == "host_application" else "Plugin%20SDK"
        minimum = bounds["min_version"]
        readme = readme.replace(
            f"{badge}-{version_range(minimum, previous, badge=True)}-",
            f"{badge}-{version_range(minimum, updated, badge=True)}-",
        )
        bounds["max_version"] = updated
    changes = CHANGES.read_text(encoding="utf-8")
    title, rest = changes.split("\n\n", 1)
    pending = ""
    if rest.startswith("## 未发布\n"):
        pending, rest = rest.removeprefix("## 未发布\n").split("\n## ", 1)
        rest = "## " + rest
    if not rest.startswith(f"## {old}\n"):
        raise ValueError("更新日志开头与当前插件版本不匹配")
    entry = f"- 兼容上限更新为 MaiBot {proposal['host_max']}、插件 SDK {proposal['sdk_max']}。"
    pending = pending.strip()
    if pending.startswith("### 主要功能\n"):
        pending = f"### 主要功能\n\n{entry}\n" + pending.removeprefix("### 主要功能\n").lstrip()
    else:
        pending = f"### 主要功能\n\n{entry}\n\n{pending}".strip()
    CHANGES.write_text(f"{title}\n\n## {new}\n\n{pending}\n\n{rest}", encoding="utf-8")
    README.write_text(readme, encoding="utf-8")
    for path, value in ((MANIFEST, manifest), (STATE, proposal)):
        path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def notes(proposal: Dict[str, Any]) -> str:
    manifest = read(MANIFEST)
    old, new = proposal["previous"], "v" + proposal["version"]
    section = CHANGES.read_text(encoding="utf-8").split(f"\n## {proposal['version']}\n", 1)[1].split("\n## ", 1)[0]
    # Release 位于独立页面，仓库相对链接需要固定到发布标签。
    section = re.sub(
        r"\]\((?:\./)?((?:docs|clients|assets)/[^\s)]+)\)",
        lambda match: f"](https://github.com/{PLUGIN}/blob/{new}/{match[1]})",
        section,
    )
    features, _, fixes = section.partition("### 细节与修复")
    features = features.strip().removeprefix("### 主要功能").strip()
    host, sdk = manifest["host_application"], manifest["sdk"]
    requirements = (
        f"运行要求为 MaiBot **{version_range(host['min_version'], host['max_version'])}**、"
        f"插件 SDK **{version_range(sdk['min_version'], sdk['max_version'])}**。升级后请重载插件并刷新 WebUI。"
    )
    return (
        f"# Features\n\n{features}\n\n# Fixes\n\n{fixes.strip() or '本次仅更新兼容范围。'}\n\n"
        f"{requirements}\n\n**Full Changelog** [{old}...{new}](https://github.com/{PLUGIN}/compare/{old}...{new})\n"
    )


def prepare(proposal: Dict[str, Any]) -> None:
    if command("git", "rev-parse", "HEAD") != proposal["base"]:
        raise ValueError("当前代码与待测提交不一致")
    check()
    if not proposal.get("verify_only") and not proposal["resume"]:
        update_files(proposal)
        check()
        command("git", "add", "--", *map(str, FILES))
    if read(MANIFEST)["version"] != proposal["version"]:
        raise ValueError("插件版本与候选版本不一致")


def publish(proposal: Dict[str, Any]) -> None:
    if proposal.get("verify_only"):
        raise ValueError("只读验证不能发布")
    prepare(proposal)
    tag = "v" + proposal["version"]
    ref = f"refs/tags/{tag}"
    branch = "refs/heads/main"
    base = proposal["base"]
    if remote(branch) != base or latest(PLUGIN) != proposal["previous"]:
        raise ValueError("测试期间 main 或最新发行版已变化")
    body = notes(proposal)
    if not proposal["resume"]:
        if remote(ref):
            raise ValueError("标签已存在")
        command(
            "git",
            "-c",
            "user.name=github-actions[bot]",
            "-c",
            "user.email=41898282+github-actions[bot]@users.noreply.github.com",
            "commit",
            "-m",
            f"chore(release): prepare {tag} for MaiBot compatibility",
        )
        command("git", "push", "--atomic", "origin", f"HEAD:{branch}", f"HEAD:{ref}")
    target = command("git", "rev-parse", "HEAD")
    if remote(branch) != target or remote(ref) != target or latest(PLUGIN) != proposal["previous"]:
        raise ValueError("发布前分支、标签或上一版本已变化")
    subprocess.run(
        [
            "gh",
            "release",
            "create",
            tag,
            "--repo",
            PLUGIN,
            "--latest",
            "--verify-tag",
            "--title",
            f"麦麦绘图 {tag}",
            "--notes-file",
            "-",
        ],
        input=body,
        encoding="utf-8",
        check=True,
    )


def main() -> None:
    parser = ArgumentParser()
    parser.add_argument("operation", choices=["plan", "prepare", "publish"])
    operation = parser.parse_args().operation
    if operation == "plan":
        check()
        proposal = event_plan(os.environ["GITHUB_EVENT_NAME"])
        outputs = {
            "run": bool(proposal),
            "candidate": bool(proposal) and not proposal.get("verify_only", False),
            "proposal": proposal,
            "hosts": proposal.get("hosts", {}),
            "sdks": proposal.get("sdks", []),
        }
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
            for key, value in outputs.items():
                print(f"{key}={json.dumps(value, separators=(',', ':'))}", file=stream)
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as stream:
            if proposal.get("verify_only"):
                print(f"验证当前提交 v{proposal['version']}，不更新版本或发布。", file=stream)
            elif proposal:
                print(
                    f"候选 v{proposal['version']}，最高支持 MaiBot {proposal['host_max']}、SDK {proposal['sdk_max']}。",
                    file=stream,
                )
            else:
                print("MaiBot 和插件 SDK 的正式版本均在当前兼容范围内。", file=stream)
    else:
        proposal = json.loads(os.environ["COMPATIBILITY_PROPOSAL"])
        if operation == "prepare":
            prepare(proposal)
        else:
            publish(proposal)


if __name__ == "__main__":
    main()
