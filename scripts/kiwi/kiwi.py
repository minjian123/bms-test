#!/usr/bin/env python3
"""Kiwi 用例登记 CLI（单测试文件一条用例口径）。

为什么有它：B2 每批的第一个动作都是「登记 → 回读实际编号 → 写进 pytestmark」。
手写 Django ORM 片段、拼 ssh、再从输出里抠编号，重复且易错（历史上已三次因「先写号后登记」
撞号）。本脚本把这条链固定成一条命令，并在登记后**自动回读**编号与字段、**自动核对**测试文件里
已有的 ``kiwi_id`` 标记。

用法::

    # 0) 看平台当前最大编号（登记前先瞄一眼，判断是否有人在并发登记）
    python scripts/kiwi/kiwi.py max

    # 1) 登记一条：summary = 「文件相对路径：模块说明」，路径基准是 bms/backend（与历史台账一致）
    python scripts/kiwi/kiwi.py register \\
        --path libs/bms_core/tests/services/test_service_registry.py \\
        --title "服务注册表与模块清单" \\
        --text-file ../../tmp/b2_38_registry.txt

    # 2) 只看将要做什么，不落平台
    python scripts/kiwi/kiwi.py register --path ... --title ... --text "..." --dry-run

    # 3) 事后回读某编号
    python scripts/kiwi/kiwi.py show --id 2648

口径（《测试规范》§5 + B2 批次约定）：

- 分类「平台骨架」/ 优先级 P2 / 状态 CONFIRMED / 标签「自动化」；
- **编号以平台回读为准**，脚本不做「上一号 +1」推算；
- 同一 ``summary`` 重复登记按「跳过」处理并回读既有编号（幂等，可安全重跑）；
- 测试文件里若已有 ``pytest.mark.kiwi_id(N)`` 且与回读编号不一致，脚本**以非零码退出**。

连接信息：依次取命令行参数 → 环境变量 ``MJBK_IP`` / ``MJBK_SSH_USER`` → 本机
``<工作区>/bms/deploy/.env``（不入库）。容器默认 ``bms-kiwi``。
中文一律按 UTF-8 字节直传 ssh，避免 Windows 控制台代码页破坏脚本。

退出码：0 成功；1 登记失败或标记核对不一致；2 参数 / 环境错误。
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
existing = TestCase.objects.filter(summary=summary).first()
if existing is not None:
    state = "skipped"
    case_id = existing.pk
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
result = {
    "state": state,
    "case_id": case_id,
    "summary": readback.summary,
    "category": readback.category.name if readback.category_id else None,
    "priority": readback.priority.value if readback.priority_id else None,
    "status": readback.case_status.name if readback.case_status_id else None,
    "tags": sorted(tag.name for tag in readback.tag.all()),
    "text_len": len(readback.text or ""),
    "platform_max": TestCase.objects.order_by("-pk").values_list("pk", flat=True).first(),
}
"""

LIST_BODY = """
from tcms.testcases.models import TestCase

limit = payload["limit"]
rows = list(
    TestCase.objects.order_by("-pk").values_list("pk", "summary")[:limit]
)
result = {
    "platform_max": TestCase.objects.order_by("-pk").values_list("pk", flat=True).first(),
    "rows": [{"case_id": pk, "summary": summary} for pk, summary in rows],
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


# --------------------------------------------------------------------------- #
# 子命令
# --------------------------------------------------------------------------- #
def _check_marker(test_file: Path, case_id: int) -> tuple[int, list[int]]:
    """返回 (与平台一致的标记数, 不一致的标记列表)。"""
    if not test_file.is_file():
        return 0, []
    found = [
        int(m) for m in _KIWI_MARKER.findall(test_file.read_text(encoding="utf-8"))
    ]
    matched = sum(1 for n in found if n == case_id)
    mismatched = [n for n in found if n != case_id]
    return matched, mismatched


def cmd_register(args: argparse.Namespace) -> int:
    code_root = Path(args.code_root).resolve()
    rel_path = args.path.replace("\\", "/")
    while rel_path.startswith(("./", "/")):
        rel_path = rel_path[2:] if rel_path.startswith("./") else rel_path[1:]
    test_file = code_root / rel_path

    text = args.text or ""
    if args.text_file:
        text = Path(args.text_file).read_text(encoding="utf-8")
    if not text.strip():
        print(
            "缺少用例正文：给 --text 或 --text-file（平台 text 字段）", file=sys.stderr
        )
        return 2

    summary = f"{rel_path}：{args.title.strip()}"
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
    data = run_shell_code(code, host, user, container)
    result = data

    verb = "新建" if result["state"] == "created" else "已存在（跳过，回读既有编号）"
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
    data = run_shell_code(
        _wrap(LIST_BODY, {"limit": args.limit}), host, user, container
    )
    print(f"平台当前最大编号：{data['platform_max']}")
    print(f"最近 {len(data['rows'])} 条：")
    for row in data["rows"]:
        print(f"  {row['case_id']:>6}  {row['summary']}")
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

    reg = sub.add_parser("register", parents=[common], help="登记一条用例并回读编号")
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
