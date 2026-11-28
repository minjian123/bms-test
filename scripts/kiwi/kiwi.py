#!/usr/bin/env python3
"""Kiwi 用例登记 CLI（单测试文件一条用例口径）。

为什么有它：B2 每批的第一个动作都是「登记 → 回读实际编号 → 写进 pytestmark」。
手写 Django ORM 片段、拼 ssh、再从输出里抠编号，重复且易错（历史上已三次因「先写号后登记」
撞号）。本脚本把这条链固定成一条命令，并在登记后**自动回读**编号与字段、**自动核对**测试文件里
已有的 ``kiwi_id`` 标记。

**查重是硬前置**：同名（summary 完全相同）用例在平台上只允许一条。登记前先查，出现下列任一情况
立即报错并拒绝写入，必须先清理再继续：

- 同名多条（历史重复登记）；
- 同一测试文件已用**另一个标题**登记过（等价于重复登记，会让一个文件跑两遍）；
- 同名一条（正常幂等场景，按「跳过」处理并回读既有编号，不算重复）。

用法::

    # 0) 看平台当前最大编号
    python scripts/kiwi/kiwi.py max

    # 1) 登记一条：summary = 「文件相对路径：模块说明」，路径基准是 bms/backend
    python scripts/kiwi/kiwi.py register \\
        --path libs/bms_core/tests/services/test_service_registry.py \\
        --title "服务注册表与模块清单" \\
        --text-file ../../tmp/b2_38_registry.txt

    # 2) 只看将要做什么，不落平台
    python scripts/kiwi/kiwi.py register --path ... --title ... --text "..." --dry-run

    # 3) 全平台查重（同名多条 / 单文件多条）；有重复时退出码 1
    python scripts/kiwi/kiwi.py duplicates
    python scripts/kiwi/kiwi.py duplicates --path libs/bms_core/tests/services/test_x.py

    # 4) 清理重复（先看清 id 与代码引用，再删）
    python scripts/kiwi/kiwi.py remove --id 2701 --yes

    # 5) 事后回读
    python scripts/kiwi/kiwi.py show --id 2648

口径（《测试规范》§5 + B2 批次约定）：

- 分类「平台骨架」/ 优先级 P2 / 状态 CONFIRMED / 标签「自动化」；
- **编号以平台回读为准**，脚本不做「上一号 +1」推算；
- 测试文件里若已有 ``pytest.mark.kiwi_id(N)`` 且与回读编号不一致，脚本**以非零码退出**。

连接信息：依次取命令行参数 → 环境变量 ``MJBK_IP`` / ``MJBK_SSH_USER`` → 本机
``<工作区>/bms/deploy/.env``（不入库）。容器默认 ``bms-kiwi``。
中文一律按 UTF-8 字节直传 ssh，避免 Windows 控制台代码页破坏脚本。

退出码：0 成功；1 登记失败 / 标记不一致 / 发现重复；2 参数 / 环境错误。
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
from pathlib import Path

DEFAULT_CATEGORY = "平台骨架"
DEFAULT_PRIORITY = "P2"
DEFAULT_STATUS = "CONFIRMED"
DEFAULT_TAGS = ("自动化",)
DEFAULT_CONTAINER = "bms-kiwi"
SUMMARY_LIMIT = 255
RESULT_PREFIX = "RESULT_JSON"
SUMMARY_SEPARATOR = "："

SCRIPT_PATH = Path(__file__).resolve()
WORKSPACE_ROOT = SCRIPT_PATH.parents[3]
DEFAULT_BMS_ROOT = WORKSPACE_ROOT / "bms"

_KIWI_MARKER = re.compile(r"kiwi_id\(\s*(\d+)\s*\)")


# --------------------------------------------------------------------------- #
# 环境
# --------------------------------------------------------------------------- #
def load_env_file(path: Path) -> dict[str, str]:
    """读 KEY=VALUE 形式的环境文件（跳过注释与空行，去掉成对引号）。"""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def resolve_connection(args: argparse.Namespace) -> tuple[str, str, str]:
    """返回 (host, user, container)；缺项时报参数错误。"""
    env = load_env_file(Path(args.bms_root) / "deploy" / ".env")
    host = args.host or os.environ.get("MJBK_IP") or env.get("MJBK_IP", "")
    user = args.user or os.environ.get("MJBK_SSH_USER") or env.get("MJBK_SSH_USER", "")
    if not host or not user:
        raise SystemExit(
            "缺少 mjbk 主机或 SSH 用户：用 --host/--user 指定，或设置 MJBK_IP / MJBK_SSH_USER，"
            f"或在 {Path(args.bms_root) / 'deploy' / '.env'} 中给出"
        )
    return host, user, args.container


# --------------------------------------------------------------------------- #
# 远端执行
# --------------------------------------------------------------------------- #
def run_shell_code(code: str, host: str, user: str, container: str) -> dict:
    """把代码经 stdin（UTF-8 字节）灌进容器 Django shell，解析 RESULT_JSON 行。"""
    remote = f"docker exec -i {container} python /Kiwi/manage.py shell"
    cmd = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=15",
        f"{user}@{host}",
        remote,
    ]
    proc = subprocess.run(
        cmd, input=code.encode("utf-8"), capture_output=True, check=False
    )
    stdout = proc.stdout.decode("utf-8", errors="replace")
    stderr = proc.stderr.decode("utf-8", errors="replace")
    marker = [line for line in stdout.splitlines() if line.startswith(RESULT_PREFIX)]
    if proc.returncode != 0 or not marker:
        snippet = (stdout + stderr).strip()
        raise SystemExit(
            f"远端执行失败（退出码 {proc.returncode}）：\n{snippet[-3000:]}"
        )
    return json.loads(marker[-1][len(RESULT_PREFIX) :])


def _wrap(body: str, payload: dict) -> str:
    """把 payload 以 base64 嵌入，避免引号 / 换行 / 中文在传输中被改写。"""
    blob = base64.b64encode(
        json.dumps(payload, ensure_ascii=False).encode("utf-8")
    ).decode("ascii")
    return (
        "import base64, json\n"
        f'payload = json.loads(base64.b64decode("{blob}").decode("utf-8"))\n'
        f"{body}\n"
        f'print("{RESULT_PREFIX}" + json.dumps(result, ensure_ascii=False))\n'
    )


REGISTER_BODY = """
from django.contrib.auth import get_user_model
from tcms.management.models import Priority, Tag
from tcms.testcases.models import Category, TestCase, TestCaseStatus

item = payload["cases"][0]
summary = item["summary"]
prefix = item["path_prefix"]

exact_ids = list(
    TestCase.objects.filter(summary=summary).values_list("pk", flat=True).order_by("pk")
)
same_file = [
    {"case_id": pk, "summary": text}
    for pk, text in TestCase.objects.filter(summary__startswith=prefix)
    .values_list("pk", "summary")
    .order_by("pk")
]
result = {
    "state": None,
    "case_id": None,
    "exact_ids": exact_ids,
    "same_file": same_file,
    "platform_max": TestCase.objects.order_by("-pk").values_list("pk", flat=True).first(),
}

if len(exact_ids) > 1:
    result["state"] = "duplicate_exact"
elif exact_ids and len(same_file) > 1:
    result["state"] = "duplicate_file"
elif not exact_ids and same_file:
    result["state"] = "conflict_title"
else:
    if exact_ids:
        state = "skipped"
        case_id = exact_ids[0]
    else:
        category = Category.objects.filter(name=item["category"]).first()
        if category is None:
            raise SystemExit("分类不存在：" + item["category"])
        priority = Priority.objects.filter(value=item["priority"]).first()
        if priority is None:
            raise SystemExit("优先级不存在：" + item["priority"])
        status = TestCaseStatus.objects.filter(name=item["status"]).first()
        if status is None:
            raise SystemExit("状态不存在：" + item["status"])
        author = get_user_model().objects.filter(username=item["author"]).first()
        if author is None:
            raise SystemExit("作者不存在：" + item["author"])
        case = TestCase.objects.create(
            summary=summary,
            text=item["text"],
            category=category,
            priority=priority,
            case_status=status,
            author=author,
            is_automated=bool(item["is_automated"]),
        )
        for name in item["tags"]:
            tag, _ = Tag.objects.get_or_create(name=name)
            case.add_tag(tag)
        state = "created"
        case_id = case.pk

    readback = TestCase.objects.get(pk=case_id)
    result.update(
        {
            "state": state,
            "case_id": case_id,
            "summary": readback.summary,
            "category": readback.category.name if readback.category_id else None,
            "priority": readback.priority.value if readback.priority_id else None,
            "status": readback.case_status.name if readback.case_status_id else None,
            "tags": sorted(tag.name for tag in readback.tag.all()),
            "text_len": len(readback.text or ""),
        }
    )
"""

DUPLICATES_BODY = """
from collections import Counter

from tcms.testcases.models import TestCase

counter = Counter(TestCase.objects.values_list("summary", flat=True))
groups = []
for summary, count in sorted(counter.items()):
    if count <= 1:
        continue
    ids = list(
        TestCase.objects.filter(summary=summary).values_list("pk", flat=True).order_by("pk")
    )
    groups.append({"summary": summary, "ids": ids})

file_rows = []
prefix = payload.get("path_prefix")
if prefix:
    file_rows = [
        {"case_id": pk, "summary": text}
        for pk, text in TestCase.objects.filter(summary__startswith=prefix)
        .values_list("pk", "summary")
        .order_by("pk")
    ]

result = {
    "groups": groups,
    "file_rows": file_rows,
    "total_cases": TestCase.objects.count(),
    "platform_max": TestCase.objects.order_by("-pk").values_list("pk", flat=True).first(),
}
"""

SHOW_BODY = """
from tcms.testcases.models import TestCase

case = TestCase.objects.filter(pk=payload["case_id"]).first()
if case is None:
    result = {"found": False, "case_id": payload["case_id"]}
else:
    result = {
        "found": True,
        "case_id": case.pk,
        "summary": case.summary,
        "category": case.category.name if case.category_id else None,
        "priority": case.priority.value if case.priority_id else None,
        "status": case.case_status.name if case.case_status_id else None,
        "tags": sorted(tag.name for tag in case.tag.all()),
        "text_len": len(case.text or ""),
        "platform_max": TestCase.objects.order_by("-pk").values_list("pk", flat=True).first(),
    }
"""

REMOVE_BODY = """
from tcms.testcases.models import TestCase

case = TestCase.objects.filter(pk=payload["case_id"]).first()
if case is None:
    result = {"found": False, "case_id": payload["case_id"]}
else:
    info = {"found": True, "case_id": case.pk, "summary": case.summary, "deleted": False}
    if payload["confirm"]:
        case.delete()
        info["deleted"] = True
    info["platform_max"] = (
        TestCase.objects.order_by("-pk").values_list("pk", flat=True).first()
    )
    result = info
"""


# --------------------------------------------------------------------------- #
# 本地辅助
# --------------------------------------------------------------------------- #
def _normalize_path(raw: str) -> str:
    """统一成正斜杠相对路径（去掉开头的 ./ 与 /）。"""
    rel_path = raw.replace("\\", "/").strip()
    while rel_path.startswith(("./", "/")):
        rel_path = rel_path[2:] if rel_path.startswith("./") else rel_path[1:]
    return rel_path


def _markers(test_file: Path) -> list[int]:
    """测试文件里出现的全部 kiwi_id 编号（无文件 / 无标记返回空）。"""
    if not test_file.is_file():
        return []
    return [int(m) for m in _KIWI_MARKER.findall(test_file.read_text(encoding="utf-8"))]


def _check_marker(test_file: Path, case_id: int) -> tuple[int, list[int]]:
    """返回 (与平台一致的标记数, 不一致的标记列表)。"""
    found = _markers(test_file)
    matched = sum(1 for n in found if n == case_id)
    mismatched = [n for n in found if n != case_id]
    return matched, mismatched


def _path_of_summary(summary: str) -> str:
    """从 summary 取测试文件相对路径（没有「路径：说明」形态时返回空串）。"""
    head, separator, _ = summary.partition(SUMMARY_SEPARATOR)
    return head if separator and head.endswith(".py") else ""


def _referenced_ids(code_root: Path, summary: str) -> list[int]:
    """该 summary 对应测试文件里出现过的 kiwi_id 标记。"""
    rel_path = _path_of_summary(summary)
    return _markers(code_root / rel_path) if rel_path else []


def _print_duplicate_groups(groups: list[dict], code_root: Path) -> None:
    """打印同名多条的组，并标注哪些编号被代码引用。"""
    for group in groups:
        referenced = set(_referenced_ids(code_root, group["summary"]))
        print(f"  同名 {len(group['ids'])} 条  {group['summary']}")
        for case_id in group["ids"]:
            flag = "代码已引用" if case_id in referenced else "未被代码引用"
            print(f"      {case_id:>6}  {flag}")


# --------------------------------------------------------------------------- #
# 子命令
# --------------------------------------------------------------------------- #
def cmd_register(args: argparse.Namespace) -> int:
    code_root = Path(args.code_root).resolve()
    rel_path = _normalize_path(args.path)
    test_file = code_root / rel_path

    text = args.text or ""
    if args.text_file:
        text = Path(args.text_file).read_text(encoding="utf-8")
    if not text.strip():
        print(
            "缺少用例正文：给 --text 或 --text-file（平台 text 字段）", file=sys.stderr
        )
        return 2

    title = args.title.strip()
    summary = f"{rel_path}{SUMMARY_SEPARATOR}{title}"
    if len(summary) > SUMMARY_LIMIT:
        print(
            f"summary 超长（{len(summary)} > {SUMMARY_LIMIT}）：{summary}",
            file=sys.stderr,
        )
        return 2
    if not test_file.is_file():
        print(f"测试文件不存在（路径按代码根算）：{test_file}", file=sys.stderr)
        return 2

    payload = {
        "cases": [
            {
                "summary": summary,
                "path_prefix": f"{rel_path}{SUMMARY_SEPARATOR}",
                "text": text,
                "category": args.category,
                "priority": args.priority,
                "status": args.status,
                "author": args.author,
                "tags": list(args.tag),
                "is_automated": True,
            }
        ]
    }
    code = _wrap(REGISTER_BODY, payload)

    print(f"summary：{summary}")
    print(
        f"正文：{len(text)} 字符；分类 {args.category} / {args.priority} / {args.status} / 标签 {'、'.join(args.tag)}"
    )
    if args.dry_run:
        print("\n--- 容器内代码（--dry-run，未执行）---")
        print(code)
        return 0

    host, user, container = resolve_connection(args)
    result = run_shell_code(code, host, user, container)
    state = result["state"]

    if state == "duplicate_exact":
        print(
            f"\n同名用例已登记 {len(result['exact_ids'])} 条（平台不允许重复登记）："
            f"{result['exact_ids']}",
            file=sys.stderr,
        )
        _print_duplicate_groups(
            [{"summary": summary, "ids": result["exact_ids"]}], code_root
        )
        print(
            "\n先清理重复再继续：python scripts/kiwi/kiwi.py remove --id <要删的编号> --yes",
            file=sys.stderr,
        )
        return 1

    if state in ("duplicate_file", "conflict_title"):
        reason = (
            "同一测试文件已登记多条（同名之外的重复）"
            if state == "duplicate_file"
            else "该测试文件已用另一个标题登记过"
        )
        print(f"\n{reason}，拒绝新增：", file=sys.stderr)
        for row in result["same_file"]:
            print(f"  {row['case_id']:>6}  {row['summary']}", file=sys.stderr)
        print(
            "\n要么沿用既有条目，要么先清理：python scripts/kiwi/kiwi.py remove --id <编号> --yes",
            file=sys.stderr,
        )
        return 1

    verb = "新建" if state == "created" else "已存在（跳过，回读既有编号）"
    print(f"\n{verb}  {result['case_id']}")
    print(f"  平台回读 summary：{result['summary']}")
    print(
        f"  平台回读字段：{result['category']} / {result['priority']} / {result['status']} / 标签 {'、'.join(result['tags'])}"
    )
    print(f"  正文长度：{result['text_len']} 字符")
    print(f"  平台当前最大编号：{result['platform_max']}")

    problems: list[str] = []
    if result["summary"] != summary:
        problems.append(f"回读 summary 与提交不一致：{result['summary']}")
    if result["category"] != args.category:
        problems.append(f"分类不一致：回读 {result['category']}，期望 {args.category}")
    if result["priority"] != args.priority:
        problems.append(
            f"优先级不一致：回读 {result['priority']}，期望 {args.priority}"
        )
    if result["status"] != args.status:
        problems.append(f"状态不一致：回读 {result['status']}，期望 {args.status}")
    if sorted(result["tags"]) != sorted(args.tag):
        problems.append(f"标签不一致：回读 {result['tags']}，期望 {list(args.tag)}")

    matched, mismatched = _check_marker(test_file, result["case_id"])
    print("\n代码标记核对：")
    if mismatched:
        problems.append(
            f"测试文件里已有 kiwi_id({', '.join(str(n) for n in mismatched)})，与平台编号 {result['case_id']} 不一致"
        )
        print(
            f"  ✗ 文件内标记 {mismatched} ≠ 平台编号 {result['case_id']}，必须改成平台编号"
        )
    elif matched:
        print(f"  ✔ 文件内 {matched} 处标记与平台编号一致")
    else:
        print("  - 文件内暂无标记，写入下面这行：")

    print("\n文件级标记（放在 import 之后、用例之前）：")
    print(f"pytestmark = pytest.mark.kiwi_id({result['case_id']})")

    if problems:
        print("\n核对未通过：", file=sys.stderr)
        for item in problems:
            print(f"  - {item}", file=sys.stderr)
        return 1
    return 0


def cmd_max(args: argparse.Namespace) -> int:
    host, user, container = resolve_connection(args)
    code = _wrap(
        "from tcms.testcases.models import TestCase\n\n"
        'limit = payload["limit"]\n'
        'rows = list(TestCase.objects.order_by("-pk").values_list("pk", "summary")[:limit])\n'
        "result = {\n"
        '    "platform_max": TestCase.objects.order_by("-pk").values_list("pk", flat=True).first(),\n'
        '    "rows": [{"case_id": pk, "summary": summary} for pk, summary in rows],\n'
        "}\n",
        {"limit": args.limit},
    )
    data = run_shell_code(code, host, user, container)
    print(f"平台当前最大编号：{data['platform_max']}")
    print(f"最近 {len(data['rows'])} 条：")
    for row in data["rows"]:
        print(f"  {row['case_id']:>6}  {row['summary']}")
    return 0


def cmd_duplicates(args: argparse.Namespace) -> int:
    code_root = Path(args.code_root).resolve()
    payload: dict[str, str] = {}
    if args.path:
        payload["path_prefix"] = f"{_normalize_path(args.path)}{SUMMARY_SEPARATOR}"
    host, user, container = resolve_connection(args)
    data = run_shell_code(_wrap(DUPLICATES_BODY, payload), host, user, container)

    groups: list[dict] = data["groups"]
    print(f"平台用例总数：{data['total_cases']}（最大编号 {data['platform_max']}）")

    failed = False
    if groups:
        failed = True
        print(f"同名重复登记：{len(groups)} 组，必须先清理")
        _print_duplicate_groups(groups, code_root)
        print("清理：python scripts/kiwi/kiwi.py remove --id <要删的编号> --yes")
    else:
        print("同名查重：无重复（每个 summary 仅一条）")

    if args.path:
        rows: list[dict] = data["file_rows"]
        print(f"\n本文件登记条目：{len(rows)} 条（{payload['path_prefix']}）")
        for row in rows:
            print(f"  {row['case_id']:>6}  {row['summary']}")
        if len(rows) > 1:
            failed = True
            print("同一测试文件登记多条，属于重复登记，必须先清理")

    return 1 if failed else 0


def cmd_remove(args: argparse.Namespace) -> int:
    code_root = Path(args.code_root).resolve()
    host, user, container = resolve_connection(args)
    if not args.yes:
        data = run_shell_code(
            _wrap(REMOVE_BODY, {"case_id": args.id, "confirm": False}),
            host,
            user,
            container,
        )
        if not data["found"]:
            print(f"编号 {args.id} 不存在", file=sys.stderr)
            return 2
        print(f"将删除：{data['case_id']}  {data['summary']}")
        print("未实际删除（加 --yes 生效）")
        return 0

    preview = run_shell_code(
        _wrap(REMOVE_BODY, {"case_id": args.id, "confirm": False}),
        host,
        user,
        container,
    )
    if not preview["found"]:
        print(f"编号 {args.id} 不存在", file=sys.stderr)
        return 2
    rel_path = _path_of_summary(preview["summary"])
    if rel_path:
        matched, mismatched = _check_marker(code_root / rel_path, args.id)
        if (matched or args.id in mismatched) and not args.force:
            print(
                f"编号 {args.id} 仍被代码引用（{rel_path} 的 pytestmark），拒绝删除；"
                "先改代码指向保留条目，确需强删加 --force",
                file=sys.stderr,
            )
            return 1

    data = run_shell_code(
        _wrap(REMOVE_BODY, {"case_id": args.id, "confirm": True}), host, user, container
    )
    print(
        f"已删除：{data['case_id']}  {data['summary']}" if data["deleted"] else "未删除"
    )
    print(f"平台当前最大编号：{data['platform_max']}")
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    host, user, container = resolve_connection(args)
    data = run_shell_code(_wrap(SHOW_BODY, {"case_id": args.id}), host, user, container)
    if not data["found"]:
        print(f"编号 {args.id} 不存在", file=sys.stderr)
        return 1
    print(f"编号 {data['case_id']}（平台当前最大 {data['platform_max']}）")
    print(f"  summary：{data['summary']}")
    print(
        f"  字段：{data['category']} / {data['priority']} / {data['status']} / 标签 {'、'.join(data['tags'])}"
    )
    print(f"  正文长度：{data['text_len']} 字符")
    return 0


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--host", help="mjbk 主机（默认取 MJBK_IP 或 bms/deploy/.env）")
    common.add_argument(
        "--user", help="SSH 用户（默认取 MJBK_SSH_USER 或 bms/deploy/.env）"
    )
    common.add_argument(
        "--container",
        default=DEFAULT_CONTAINER,
        help=f"Kiwi 容器名（默认 {DEFAULT_CONTAINER}）",
    )
    common.add_argument(
        "--bms-root",
        default=str(DEFAULT_BMS_ROOT),
        help="bms 仓根（用于读 deploy/.env）",
    )
    common.add_argument(
        "--code-root",
        default=None,
        help="测试文件路径基准目录（默认 <bms 仓根>/backend，与历史 summary 口径一致）",
    )

    parser = argparse.ArgumentParser(description="Kiwi 用例登记 CLI（单文件一条用例）")
    sub = parser.add_subparsers(dest="command", required=True)

    reg = sub.add_parser(
        "register", parents=[common], help="登记一条用例并回读编号（查重失败即拒）"
    )
    reg.add_argument(
        "--path", required=True, help="测试文件相对路径（按 --code-root，正斜杠）"
    )
    reg.add_argument("--title", required=True, help="模块说明（summary 冒号后的部分）")
    reg.add_argument("--text", help="用例正文")
    reg.add_argument("--text-file", help="用例正文文件（UTF-8），与 --text 二选一")
    reg.add_argument("--category", default=DEFAULT_CATEGORY)
    reg.add_argument("--priority", default=DEFAULT_PRIORITY)
    reg.add_argument("--status", default=DEFAULT_STATUS)
    reg.add_argument("--author", default="admin")
    reg.add_argument(
        "--tag", action="append", default=None, help="标签，可重复（默认「自动化」）"
    )
    reg.add_argument(
        "--dry-run", action="store_true", help="只打印摘要与容器内代码，不执行"
    )
    reg.set_defaults(func=cmd_register)

    mx = sub.add_parser("max", parents=[common], help="回读平台最大编号与最近若干条")
    mx.add_argument("--limit", type=int, default=5, help="列出最近 N 条（默认 5）")
    mx.set_defaults(func=cmd_max)

    dup = sub.add_parser(
        "duplicates", parents=[common], help="查同名重复登记与单文件多条"
    )
    dup.add_argument("--path", help="只看某个测试文件（相对路径）")
    dup.set_defaults(func=cmd_duplicates)

    rm = sub.add_parser("remove", parents=[common], help="删除一条用例（清理重复用）")
    rm.add_argument("--id", type=int, required=True)
    rm.add_argument("--yes", action="store_true", help="确认删除（不加只预览）")
    rm.add_argument(
        "--force", action="store_true", help="编号仍被代码引用时也删（慎用）"
    )
    rm.set_defaults(func=cmd_remove)

    sh = sub.add_parser("show", parents=[common], help="按编号回读一条")
    sh.add_argument("--id", type=int, required=True)
    sh.set_defaults(func=cmd_show)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "tag", None) is None:
        args.tag = list(DEFAULT_TAGS)
    if getattr(args, "code_root", None) is None:
        args.code_root = str(Path(args.bms_root) / "backend")
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
