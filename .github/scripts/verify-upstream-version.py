#!/usr/bin/env python3
"""校验并自动归一化 Jinmantiantang 扩展的构建版本与上游版本关系。

版本规则
--------
1. 扩展库版本（extensionLib）：
   上游已移除模块 build.gradle.kts 中的 `libVersion`，改由 `gradle/build-logic`
   内的 `Constant.kt`（`EXTENSION_LIB_VERSION`）统一定义。本脚本按以下顺序解析：
     a) `<ref>:gradle/build-logic/.../Constant.kt` 中的 `EXTENSION_LIB_VERSION`
     b) `git grep <ref> -- gradle/build-logic` 中的 `EXTENSION_LIB_VERSION`
     c) 回退读取模块 `build.gradle.kts` 中的 `libVersion`（兼容旧版上游）
   若工作区模块仍显式声明了 `libVersion` 且与上游不一致，直接报错拦截。

2. 模块版本号自动归一化（上游升版本无需人工改）：
   源码分支（personal）不长期保留 `versionCode` 差异，避免与上游同步 rebase 冲突。
   构建前（`module` 模式）会综合上游版本、本地业务补丁与线上已发布版本计算目标号：

       base_offset   = 1 if has_local_patch else 0
       base_code     = upstream_code + base_offset
       published_mod = published_effective_code - digits(lib) * 1000  (仅 1..999 有效)
       publish_code  = max(committed, base_code, (published_mod + 1) if published_mod else 0)

       versionName           = "<libVersion>.<publish_code>"
       effective versionCode = digits(libVersion) * 1000 + publish_code

   若计算结果与工作区 `build.gradle.kts` 不一致，仅在 CI 工作区原地重写 `versionCode`
   （保留缩进与换行符，不提交回源码分支）。构建前索引不可用时按告警降级，不阻断构建。

3. 产物校验与发布门禁（`artifact` 模式）：
   构建后校验产物 `keiyoushi-source-info.json` 与预期版本完全一致，并严格读取线上
   索引（优先本地 `--index-file` 绕开 CDN 缓存，失败则 fail-closed 拒绝发布）做版本
   回退保护；实际是否发布由发布阶段的内容判据（`check-content-changed.py`）与版本
   策略共同决定，内容未变时跳过发布、不消耗版本号。

用法
----
    # 构建前：解析上游版本、按需归一化工作区 versionCode，并输出预期产物版本
    python3 .github/scripts/verify-upstream-version.py module \
        --ref origin/main \
        --index-file /tmp/index.min.json

    # 构建后：校验产物版本，并给出发布策略
    python3 .github/scripts/verify-upstream-version.py artifact \
        --artifact artifacts \
        --expected-version-code 106067 \
        --expected-version-name 1.6.67 \
        --expected-lib-version 1.6 \
        --index-file /tmp/index.min.json

    # 仅用于一次性版本回退：允许产物 versionCode 小于线上值
    python3 .github/scripts/verify-upstream-version.py artifact ... --allow-version-reset
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path


def _configure_stdout() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")


_configure_stdout()

DEFAULT_MODULE_REL = "src/zh/jinmantiantang/build.gradle.kts"
CONSTANT_KT_REL = (
    "gradle/build-logic/src/main/kotlin/io/github/keiyoushi/gradle/internal/Constant.kt"
)
BUILD_LOGIC_DIR = "gradle/build-logic"
PACKAGE_NAME = "eu.kanade.tachiyomi.extension.zh.jinmantiantang"
DEFAULT_INDEX_URL = (
    "https://raw.githubusercontent.com/"
    f"{os.environ.get('GITHUB_REPOSITORY', 'jldxnb/extensions-source')}"
    "/repo/index.min.json"
)

# 行首锚定并在解析前过滤注释行，避免把注释里的示例值当成真值。
VERSION_CODE_RE = re.compile(r"(?m)^\s*versionCode\s*=\s*(\d+)")
VERSION_CODE_REPLACE_RE = re.compile(r"(?m)^(\s*versionCode\s*=\s*)(\d+)")
LIB_VERSION_RE = re.compile(r'(?m)^\s*libVersion\s*=\s*"(\d+\.\d+)"')
EXTENSION_LIB_VERSION_RE = re.compile(
    r'(?m)^\s*(?:internal\s+)?const\s+val\s+EXTENSION_LIB_VERSION(?:\s*:\s*String)?\s*=\s*"(\d+\.\d+)"'
)

RETRIES = 3
RETRY_DELAY_SEC = 5


class IndexUnavailable(RuntimeError):
    """已发布索引不可用；发布前应按 fail-closed 处理。"""


def _normalize_repo_rel_path(path: str) -> str:
    normalized = path.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def _read_text_preserve_newlines(path: Path) -> str:
    try:
        with open(path, "r", encoding="utf-8", newline="") as file:
            return file.read()
    except OSError as error:
        raise RuntimeError(f"无法读取本地文件 {path}：{error}") from error


def resolve_git_sha(ref: str) -> str:
    """解析 Git ref 对应的完整提交 SHA。"""
    try:
        return subprocess.run(
            ["git", "rev-parse", "--verify", f"{ref}^{{commit}}"],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        ).stdout.strip()
    except subprocess.CalledProcessError as error:
        detail = error.stderr.strip() if error.stderr else "git rev-parse failed"
        raise RuntimeError(f"无法解析基线提交 {ref}：{detail}") from error


def read_git_file(ref: str, path: str) -> str:
    """读取指定 Git ref 下的文件内容。"""
    rel_path = _normalize_repo_rel_path(path)
    try:
        return subprocess.run(
            ["git", "show", f"{ref}:{rel_path}"],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        ).stdout
    except subprocess.CalledProcessError as error:
        detail = error.stderr.strip() if error.stderr else "git show failed"
        raise RuntimeError(f"无法读取 {ref}:{rel_path}：{detail}") from error


def try_read_local_file(path: Path) -> str | None:
    """读取工作区文件；不存在时返回 None。"""
    try:
        return _read_text_preserve_newlines(path)
    except RuntimeError:
        return None


def try_read_git_file(ref: str, path: str) -> str | None:
    """尝试读取指定 Git ref 下的文件内容；不存在时返回 None。"""
    rel_path = _normalize_repo_rel_path(path)
    result = subprocess.run(
        ["git", "show", f"{ref}:{rel_path}"],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if result.returncode != 0:
        return None
    return result.stdout


def git_grep_extension_lib(ref: str, search_dir: str = BUILD_LOGIC_DIR) -> str | None:
    """在指定 Git ref 的 build-logic 目录中搜索 EXTENSION_LIB_VERSION。"""
    result = subprocess.run(
        [
            "git",
            "grep",
            "-h",
            "-E",
            r'EXTENSION_LIB_VERSION\s*=\s*"[0-9]+\.[0-9]+"',
            ref,
            "--",
            search_dir,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if result.returncode != 0:
        return None
    return parse_extension_lib_from_constant(result.stdout)


def parse_extension_lib_from_constant(text: str) -> str | None:
    """从 build-logic 源码文本中解析 EXTENSION_LIB_VERSION。"""
    match = EXTENSION_LIB_VERSION_RE.search(text)
    return match.group(1) if match else None


def parse_module_lib_version(text: str) -> str | None:
    """从旧版模块 build.gradle.kts 文本中解析 libVersion。"""
    match = LIB_VERSION_RE.search(text)
    return match.group(1) if match else None


def parse_version_code(text: str, label: str = DEFAULT_MODULE_REL) -> int:
    """从模块 build.gradle.kts 文本中解析 versionCode。"""
    match = VERSION_CODE_RE.search(text)
    if match is None:
        raise RuntimeError(f"{label} 缺少 versionCode")
    return int(match.group(1))


def resolve_extension_lib_with_source(
    ref: str,
    module_file: str = DEFAULT_MODULE_REL,
) -> tuple[str, str]:
    """三级兜底解析扩展库版本，返回 (lib_version, source_description)。"""
    constant_text = try_read_git_file(ref, CONSTANT_KT_REL)
    if constant_text is not None:
        lib = parse_extension_lib_from_constant(constant_text)
        if lib is not None:
            return lib, f"{ref}:{CONSTANT_KT_REL}"

    grep_lib = git_grep_extension_lib(ref, BUILD_LOGIC_DIR)
    if grep_lib is not None:
        return grep_lib, f"git grep {ref}:{BUILD_LOGIC_DIR}"

    module_rel = _normalize_repo_rel_path(module_file)
    module_text = try_read_git_file(ref, module_rel)
    if module_text is not None:
        legacy_lib = parse_module_lib_version(module_text)
        if legacy_lib is not None:
            return legacy_lib, f"{ref}:{module_rel}"

    raise RuntimeError(
        f"无法从 {ref} 解析扩展库版本号（extensionLib）："
        f"已依次检查 {CONSTANT_KT_REL}、git grep {BUILD_LOGIC_DIR} 中的 EXTENSION_LIB_VERSION，"
        f"以及 {module_rel} 中的 libVersion，均未命中。"
        f"上游可能已重构 {BUILD_LOGIC_DIR}，请检查 {ref}:{BUILD_LOGIC_DIR} 下定义扩展库版本的常量位置，"
        "并更新 .github/scripts/verify-upstream-version.py。"
    )


def resolve_extension_lib(ref: str, module_file: str = DEFAULT_MODULE_REL) -> str:
    """三级兜底解析指定 ref 对应的扩展库版本（如 '1.6'）。"""
    lib, _ = resolve_extension_lib_with_source(ref, module_file)
    return lib


def strip_version_code_for_diff(text: str) -> str:
    """将文本中的第一处 versionCode 数值与换行符归一化，用于忽略版本号差异的比对。"""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    return VERSION_CODE_REPLACE_RE.sub(r"\g<1>__VERSION_CODE__", normalized, count=1)


def has_local_patch(
    ref: str,
    module_file: str = DEFAULT_MODULE_REL,
    upstream_text: str | None = None,
    local_text: str | None = None,
) -> bool:
    """判断工作区模块目录相对 ref 是否存在真实本地补丁（忽略 build.gradle.kts 的 versionCode 行差异）。"""
    module_rel = _normalize_repo_rel_path(module_file)
    module_dir = Path(module_rel).parent.as_posix()

    result = subprocess.run(
        ["git", "-c", "core.quotepath=false", "diff", "--name-only", ref, "--", module_dir],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if result.returncode != 0:
        detail = result.stderr.strip() if result.stderr else "git diff failed"
        raise RuntimeError(f"无法比较 {ref} 与工作区的 {module_dir}：{detail}")

    changed_files = [
        _normalize_repo_rel_path(line.strip())
        for line in result.stdout.splitlines()
        if line.strip()
    ]
    if not changed_files:
        return False

    for changed in changed_files:
        if changed != module_rel:
            return True
        up_text = upstream_text if upstream_text is not None else read_git_file(ref, module_rel)
        loc_text = (
            local_text
            if local_text is not None
            else _read_text_preserve_newlines(Path(module_file))
        )
        if strip_version_code_for_diff(up_text) != strip_version_code_for_diff(loc_text):
            return True

    return False


def lib_version_base(lib_version: str) -> int:
    """将扩展库版本（如 '1.6'）换算为 effective versionCode 基数（如 106000）。"""
    return int("".join(part.zfill(2) for part in lib_version.split("."))) * 1000


def effective_version_code(lib_version: str, module_version_code: int) -> int:
    return lib_version_base(lib_version) + module_version_code


def version_name(lib_version: str, module_version_code: int) -> str:
    return f"{lib_version}.{module_version_code}"


def extract_published_module_code(
    published_effective_code: int | None,
    lib_version: str,
) -> int | None:
    """从线上 effective versionCode 反推同 libVersion 下的模块 versionCode；跨 lib 或越界时返回 None。"""
    if published_effective_code is None:
        return None
    mod_code = published_effective_code - lib_version_base(lib_version)
    if 0 < mod_code < 1000:
        return mod_code
    return None


def compute_publish_code(
    upstream_code: int,
    committed_code: int,
    local_patch: bool,
    lib_version: str,
    published_effective_code: int | None = None,
) -> int:
    """计算单调不降的目标模块 versionCode，并校验其落在合法范围 1..999。"""
    base_offset = 1 if local_patch else 0
    base_code = upstream_code + base_offset
    published_mod = extract_published_module_code(published_effective_code, lib_version)
    published_floor = (published_mod + 1) if published_mod else 0
    publish_code = max(committed_code, base_code, published_floor)
    if not (0 < publish_code < 1000):
        raise RuntimeError(
            f"计算出的模块 versionCode 越界：{publish_code}（合法范围 1..999；"
            f"upstream={upstream_code}, committed={committed_code}, "
            f"local_patch={local_patch}, published_mod={published_mod}）"
        )
    return publish_code


def replace_version_code_in_text(
    text: str,
    new_code: int,
    label: str = DEFAULT_MODULE_REL,
) -> str:
    """原地替换文本中第一处 versionCode = <数字>，保留原有缩进与换行符。"""
    updated, count = VERSION_CODE_REPLACE_RE.subn(rf"\g<1>{new_code}", text, count=1)
    if count != 1:
        raise RuntimeError(f"{label} 找不到可替换的 versionCode")
    return updated


def rewrite_module_version_code(module_path: Path, new_code: int) -> None:
    """原地重写模块 build.gradle.kts 的 versionCode，严格保留原有换行符。"""
    original = _read_text_preserve_newlines(module_path)
    updated = replace_version_code_in_text(original, new_code, label=str(module_path))
    try:
        with open(module_path, "w", encoding="utf-8", newline="") as file:
            file.write(updated)
    except OSError as error:
        raise RuntimeError(f"无法写入 {module_path}：{error}") from error


def read_source_info(target: Path) -> dict:
    candidates = sorted(target.glob("**/keiyoushi-source-info.json")) if target.is_dir() else []
    if target.is_file():
        candidates = [target]
    if not candidates:
        raise RuntimeError(f"{target} 下找不到 keiyoushi-source-info.json")
    if len(candidates) > 1:
        names = ", ".join(str(path) for path in candidates)
        raise RuntimeError(f"找到多个 keiyoushi-source-info.json：{names}")
    return json.loads(candidates[0].read_text(encoding="utf-8-sig"))


def parse_published_version_code(
    data: dict,
    package_name: str = PACKAGE_NAME,
) -> int | None:
    """从已发布索引 JSON 对象中提取目标扩展的 effective versionCode。"""
    if not isinstance(data, dict):
        raise IndexUnavailable(f"索引顶层不是对象：{type(data).__name__}")
    extension_list = data.get("extensionList")
    if not isinstance(extension_list, dict):
        raise IndexUnavailable("索引缺少 extensionList 对象，无法判断线上版本")
    extensions = extension_list.get("extensions")
    if not isinstance(extensions, list):
        raise IndexUnavailable("索引缺少 extensionList.extensions 数组，无法判断线上版本")
    for extension in extensions:
        if not isinstance(extension, dict) or extension.get("packageName") != package_name:
            continue
        try:
            return int(extension["versionCode"])
        except (KeyError, TypeError, ValueError) as error:
            raise IndexUnavailable(f"索引中目标扩展的 versionCode 非法：{error}") from error
    return None


def fetch_published_version_code(index_url: str, index_file: str | None) -> int | None:
    if index_file:
        try:
            data = json.loads(Path(index_file).read_text(encoding="utf-8-sig"))
        except Exception as error:  # noqa: BLE001
            raise IndexUnavailable(f"本地索引文件读取失败（{index_file}）：{error}") from error
    else:
        last_error: Exception | None = None
        for attempt in range(1, RETRIES + 1):
            try:
                request = urllib.request.Request(
                    index_url,
                    headers={"User-Agent": "jldxnb-publish-ci", "Cache-Control": "no-cache"},
                )
                with urllib.request.urlopen(request, timeout=20) as response:
                    data = json.loads(response.read().decode("utf-8-sig"))
                break
            except urllib.error.HTTPError as error:
                if error.code == 404:
                    print(f"已发布索引不存在（HTTP 404）：{index_url} —— 视为首次发布")
                    return None
                last_error = error
            except Exception as error:  # noqa: BLE001
                last_error = error
            if attempt < RETRIES:
                print(
                    f"读取索引失败（第 {attempt}/{RETRIES} 次），{RETRY_DELAY_SEC}s 后重试：{last_error}"
                )
                time.sleep(RETRY_DELAY_SEC)
        else:
            raise IndexUnavailable(f"远程索引读取失败（{index_url}）：{last_error}")

    return parse_published_version_code(data)


def write_outputs(values: dict[str, object]) -> None:
    output = os.environ.get("GITHUB_OUTPUT")
    if not output:
        return
    with open(output, "a", encoding="utf-8") as file:
        for key, value in values.items():
            file.write(f"{key}={str(value).lower() if isinstance(value, bool) else value}\n")


def write_summary(lines: list[str]) -> None:
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary:
        return
    with open(summary, "a", encoding="utf-8") as file:
        file.write("\n".join(lines) + "\n")


def module_mode(args: argparse.Namespace) -> int:
    module_rel = _normalize_repo_rel_path(args.module_file)
    local_path = Path(args.module_file)

    upstream_sha = resolve_git_sha(args.ref)
    upstream_text = read_git_file(args.ref, module_rel)
    local_text = _read_text_preserve_newlines(local_path)

    upstream_lib, lib_source = resolve_extension_lib_with_source(args.ref, module_rel)
    # 提前发现本地 build-logic 与上游不一致（例如 personal 落后或本地改过 build-logic）：
    # 这类问题若拖到产物关卡才报，会浪费一次完整构建。
    local_constant_text = try_read_local_file(Path(CONSTANT_KT_REL))
    if local_constant_text is not None:
        local_constant_lib = parse_extension_lib_from_constant(local_constant_text)
        if local_constant_lib is not None and local_constant_lib != upstream_lib:
            print(
                "::error title=本地扩展库版本与上游不一致::"
                f"工作区 {CONSTANT_KT_REL} 的 EXTENSION_LIB_VERSION={local_constant_lib}，"
                f"但上游 {args.ref} 为 {upstream_lib}。请先把 personal rebase 到最新 main。"
            )
            return 1
    local_explicit_lib = parse_module_lib_version(local_text)
    if local_explicit_lib is not None and local_explicit_lib != upstream_lib:
        print(
            "::error title=libVersion 与上游不一致::"
            f"工作区 {local_path} 显式声明了 libVersion={local_explicit_lib}，"
            f"但上游 {args.ref} 为 {upstream_lib}（来源：{lib_source}）。"
            "扩展库版本必须跟随上游，请移除或同步模块中的 libVersion。"
        )
        return 1

    upstream_code = parse_version_code(upstream_text, f"{args.ref}:{module_rel}")
    committed_code = parse_version_code(local_text, str(local_path))
    local_patch = has_local_patch(
        args.ref,
        args.module_file,
        upstream_text=upstream_text,
        local_text=local_text,
    )
    base_offset = 1 if local_patch else 0

    published: int | None = None
    if args.skip_index:
        print("已按 --skip-index 跳过线上索引读取（版本下限只取上游与提交值）。")
    else:
        try:
            published = fetch_published_version_code(args.index_url, args.index_file)
        except IndexUnavailable as error:
            print(
                f"::warning title=无法读取已发布索引::{error}。"
                "构建前将忽略线上版本下限继续执行（发布阶段会进行 fail-closed 校验）。"
            )

    published_mod = extract_published_module_code(published, upstream_lib)
    if args.allow_version_reset:
        # 一次性版本回退：尊重人工写进源码的 versionCode，不做任何抬升。
        if not (0 < committed_code < 1000):
            print(
                "::error title=版本回退目标非法::"
                f"提交里的 versionCode={committed_code} 不在 1..999 范围内，无法按回退处理。"
            )
            return 1
        publish_code = committed_code
        print(
            "::warning title=已授权一次性版本回退::"
            f"直接采用提交里的 versionCode={committed_code}，不做归一化抬升；"
            "发布需同时勾选 force_publish（内容未变时不会自动发布）。"
        )
    else:
        publish_code = compute_publish_code(
            upstream_code=upstream_code,
            committed_code=committed_code,
            local_patch=local_patch,
            lib_version=upstream_lib,
            published_effective_code=published,
        )

    rewrote = publish_code != committed_code
    if rewrote:
        rewrite_module_version_code(local_path, publish_code)
        published_note = (
            f"，线上同 lib 模块号={published_mod}" if published_mod is not None else ""
        )
        print(
            "::warning title=版本号自动归一化::"
            f"已将工作区 {local_path} 的 versionCode 从 {committed_code} 自动调整为 {publish_code}"
            f"（上游={upstream_code}，本地补丁偏移=+{base_offset}{published_note}）。"
            "该改写仅作用于本次 CI 工作区，不回写源码分支。"
        )

    expected_code = effective_version_code(upstream_lib, publish_code)
    expected_name = version_name(upstream_lib, publish_code)

    print(f"上游基线        : {args.ref} ({upstream_sha[:12]})")
    print(f"扩展库版本      : {upstream_lib}（来源：{lib_source}）")
    print(f"上游模块版本    : versionCode={upstream_code}")
    print(
        f"工作区提交版本  : versionCode={committed_code}"
        f"（本地补丁：{'有' if local_patch else '无'}，基准偏移：+{base_offset}）"
    )
    print(
        f"线上已发布版本  : {published if published is not None else '(无/首次发布)'}"
        f"{f'（同 lib 模块号={published_mod}）' if published_mod is not None else ''}"
    )
    print(
        f"归一化目标产物  : versionName={expected_name}, versionCode={expected_code}"
        f"（工作区已改写：{'是' if rewrote else '否'}）"
    )

    write_outputs(
        {
            "expected_version_code": expected_code,
            "expected_version_name": expected_name,
            "expected_lib_version": upstream_lib,
            "upstream_sha": upstream_sha,
            "has_local_patch": local_patch,
            "rewrote_version_code": rewrote,
            "published_version_code": published if published is not None else "",
        }
    )
    rewrite_desc = f"是（`{committed_code}` → `{publish_code}`，仅工作区）" if rewrote else "否"
    write_summary(
        [
            "### 版本一致性（构建前归一化）",
            "",
            f"- 上游基线：`{args.ref}`（`{upstream_sha[:12]}`）",
            f"- 扩展库版本：`{upstream_lib}`（来源：`{lib_source}`）",
            f"- 上游版本：`{version_name(upstream_lib, upstream_code)}` / `{effective_version_code(upstream_lib, upstream_code)}`",
            f"- 源码提交模块号：`{committed_code}`",
            f"- 本地补丁：`{'有' if local_patch else '无'}`（基准偏移：`+{base_offset}`）",
            f"- 线上已发布版本：`{published if published is not None else '-'}`",
            f"- 工作区自动归一化：{rewrite_desc}",
            f"- 期望产物版本：`{expected_name}` / `{expected_code}`",
        ]
    )
    print(f"✅ 构建前版本校验与归一化完成：{expected_name}（{expected_code}）")
    return 0


def artifact_mode(args: argparse.Namespace) -> int:
    expected_code = int(args.expected_version_code)
    expected_name = args.expected_version_name
    expected_lib = args.expected_lib_version

    info = read_source_info(Path(args.artifact))
    try:
        built_code = int(info["versionCode"])
        built_name = str(info["versionName"])
        built_lib = str(info["extensionLib"])
    except (KeyError, TypeError, ValueError) as error:
        print(
            "::error title=构建产物元数据非法::"
            f"{args.artifact} 下的 keiyoushi-source-info.json 缺少或含非法字段（{error}）；"
            "可能是构建产物生成规则变化，请检查 build-logic 的 GenerateSourceInfoTask 输出。"
        )
        return 1

    index_source = f"本地文件（{args.index_file}）" if args.index_file else f"远程 URL（{args.index_url}）"
    print(f"期望产物    : versionName={expected_name}, versionCode={expected_code}, extensionLib={expected_lib}")
    print(f"实际产物    : versionName={built_name}, versionCode={built_code}, extensionLib={built_lib}")
    print(f"线上索引源  : {index_source}")

    if (built_code, built_name, built_lib) != (expected_code, expected_name, expected_lib):
        print(
            "::error title=构建产物版本与预期不符::"
            f"实际产物为 extensionLib={built_lib}, versionName={built_name}, versionCode={built_code}；"
            f"构建前预期为 extensionLib={expected_lib}, versionName={expected_name}, versionCode={expected_code}。"
            "请检查 Gradle 构建版本生成规则或工作区归一化是否生效。"
        )
        return 1

    try:
        published = fetch_published_version_code(args.index_url, args.index_file)
    except IndexUnavailable as error:
        print(
            f"::error title=无法读取已发布索引，拒绝发布::索引源 {index_source} 不可用（{error}）。"
            "发布前必须确认版本回退策略（fail-closed），因此本次拒绝发布。"
        )
        return 1

    reset_required = published is not None and built_code < published
    if reset_required and not args.allow_version_reset:
        print(
            "::error title=版本回退未获授权::"
            f"构建产物 versionCode={built_code} 低于线上已发布 versionCode={published}。"
            "为避免破坏客户端升级链路，一次性回退必须显式传入 --allow-version-reset。"
        )
        return 1

    version_changed = published is None or built_code != published
    print(f"线上版本    : {published if published is not None else '(首次发布)'}")
    print(f"版本变化    : {version_changed}")
    print(f"需要版本重置: {reset_required}")

    write_outputs(
        {
            "built_version_code": built_code,
            "built_version_name": built_name,
            "published_version_code": published if published is not None else "",
            "version_changed": version_changed,
            "version_reset": reset_required,
        }
    )
    write_summary(
        [
            "### 版本一致性（产物校验）",
            "",
            f"- 索引来源：{index_source}",
            f"- 构建版本：`{built_name}` / `{built_code}`（extensionLib `{built_lib}`）",
            f"- 线上版本：`{published if published is not None else '-'}`",
            f"- 版本变化：`{version_changed}`",
            f"- 一次性版本重置：`{reset_required}`",
        ]
    )
    print("✅ 构建产物版本校验通过，发布策略满足要求")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="mode", required=True)

    module_parser = subparsers.add_parser("module", help="校验并按需归一化工作区模块版本")
    module_parser.add_argument("--ref", default="origin/main", help="上游基线 ref")
    module_parser.add_argument("--module-file", default=DEFAULT_MODULE_REL)
    module_parser.add_argument("--index-url", default=DEFAULT_INDEX_URL)
    module_parser.add_argument("--index-file", default=None, help="优先读取本地已发布索引文件")
    module_parser.add_argument(
        "--skip-index",
        action="store_true",
        help="跳过线上索引读取（CI 取不到 repo 分支时使用，避免回退到 CDN）",
    )
    module_parser.add_argument(
        "--allow-version-reset",
        action="store_true",
        help="一次性版本回退：直接采用提交里的 versionCode，不做归一化抬升",
    )
    module_parser.set_defaults(func=module_mode)

    artifact_parser = subparsers.add_parser("artifact", help="校验构建产物版本并判定发布策略")
    artifact_parser.add_argument("--artifact", default="artifacts")
    artifact_parser.add_argument("--expected-version-code", required=True)
    artifact_parser.add_argument("--expected-version-name", required=True)
    artifact_parser.add_argument("--expected-lib-version", required=True)
    artifact_parser.add_argument("--index-url", default=DEFAULT_INDEX_URL)
    artifact_parser.add_argument("--index-file", default=None, help="优先读取本地已发布索引文件")
    artifact_parser.add_argument("--allow-version-reset", action="store_true")
    artifact_parser.set_defaults(func=artifact_mode)

    args = parser.parse_args()
    try:
        return args.func(args)
    except (RuntimeError, ValueError, KeyError) as error:
        print(f"::error title=版本校验失败::{error}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
