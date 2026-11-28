# Kiwi 用例工具

> Kiwi 用例的登记 / 批量维护 / 导出核对

## 1. 背景与口径

用例本体在 **Kiwi TCMS 平台**（不在 git），平台约定见《[测试规范](../../bms文档/规范/测试规范.md)》§5：
分类「平台骨架」、优先级 P2、状态 CONFIRMED、自动化用例加标签「自动化」、**一任务一条用例**。

**编号是平台全局自增且跨产品共享**：自动用例产品（CI 导入）会占用大量编号，
策展用例的新编号因此会跳号（实证：策展第 70 条为 **528**）——登记后务必回读实际编号，不要假设连续。

## 2. 脚本与用法

### 2.0 单文件一条用例：`kiwi.py`（B2 起的标准入口） <a id="one-file"></a>

测试体系重建（B2）按「一个测试文件一条用例」登记，用这个专用 CLI——它把「拼 ssh → 灌 Django
shell → 回读实际编号 → 核对测试文件里的 `pytestmark`」固化成一条命令：

```bash
cd test

# 登记前先瞄一眼平台最大编号（判断是否有人在并发登记）
python scripts/kiwi/kiwi.py max

# 登记一条：summary 自动拼成「文件相对路径：模块说明」，路径基准是 bms/backend
python scripts/kiwi/kiwi.py register \
    --path libs/bms_core/tests/services/test_service_registry.py \
    --title "服务注册表与模块清单" \
    --text-file ../tmp/b2_38_registry.txt

# 不落平台，只看摘要与将执行的容器内代码
python scripts/kiwi/kiwi.py register --path ... --title ... --text "..." --dry-run

# 全平台查重（同名多条 / 单文件多条），有重复时退出码 1
python scripts/kiwi/kiwi.py duplicates
python scripts/kiwi/kiwi.py duplicates --path libs/bms_core/tests/services/test_x.py

# 清理重复：先预览（不加 --yes），确认后再删；编号仍被代码引用会被拒绝
python scripts/kiwi/kiwi.py remove --id 2701
python scripts/kiwi/kiwi.py remove --id 2701 --yes

# 事后回读
python scripts/kiwi/kiwi.py show --id 2648
```

行为要点：

- **查重是硬前置（2026-11-28 加严）**：同名（summary 完全相同）只允许一条。登记前先查，出现下列任一情况
  **立即拒绝写入并以退出码 1 报错**，必须先清理再继续：
  - 同名多条（历史重复登记）→ `duplicate_exact`；
  - 同一测试文件已登记多条 → `duplicate_file`；
  - 同一测试文件已用**另一个标题**登记过 → `conflict_title`（等价于重复登记，会让一个文件跑两遍）。

  同名一条属正常幂等场景，按「跳过」处理并回读既有编号。
- **编号只认回读**：登记后脚本直接输出 `pytestmark = pytest.mark.kiwi_id(N)`，不做「上一号 +1」推算；
- **代码标记核对**：测试文件里已有 `kiwi_id` 且与回读编号不一致时，脚本以退出码 1 报错（防撞号）；
- **删除保护**：`remove` 不加 `--yes` 只预览；编号仍出现在对应测试文件的 `pytestmark` 时拒绝删除
  （确需强删加 `--force`），避免删掉代码正在引用的条目；
- **路径基准统一为 `bms/backend`**，与 2562~2653 的历史 summary 口径一致；
- 连接信息取 `--host/--user` → 环境变量 `MJBK_IP` / `MJBK_SSH_USER` → `bms/deploy/.env`（不入库）。

### 2.1 批量脚本

三个脚本都经 SSH 走容器 Django shell（代码 stdin 传入，不落盘进容器），
主机与用户默认读环境变量 `MJBK_IP` / `MJBK_SSH_USER`，也可用 `--host` / `--user` 覆盖：

```bash
cd bms && set -a && . ./deploy/.env && set +a    # 取 MJBK_IP / MJBK_SSH_USER

# 1) 批量登记（按 summary 去重，幂等），回读平台实际编号
python3 scripts/kiwi/register_cases.py --file cases.json --out result.json
python3 scripts/kiwi/register_cases.py --file cases.json --dry-run     # 只看将执行的代码

# 2) 批量维护状态 / 优先级 / 标签（必须给 --ids 或 --product，避免全表误改）
python3 scripts/kiwi/update_status.py --ids 66,67 --status CONFIRMED
python3 scripts/kiwi/update_status.py --product "BMS 基础管理系统" --tag 自动化

# 3) 导出清单，并与代码里的 @pytest.mark.kiwi_id 对账
python3 scripts/kiwi/export_cases.py --out cases.json
python3 scripts/kiwi/export_cases.py --reconcile --code-root ../bms/backend
```

| 脚本 | 说明 | 幂等性 |
| --- | --- | --- |
| `kiwi.py` | 单文件一条用例：登记 + 回读编号 + 核对文件内 `pytestmark`；查重（同名 / 同文件多条即拒）与重复清理 | ✅ 按 `summary` 去重，重复即报错 |
| `register_cases.py` | 按 JSON 批量登记，同名用例跳过并回读编号 | ✅ 按 `summary` 去重 |
| `update_status.py` | 状态 / 优先级 / 标签批量维护；不给修改项则只查询 | ✅ 重复执行结果一致 |
| `export_cases.py` | 导出 JSON / CSV，并输出「平台 vs 代码 kiwi_id」三类差异 | ✅ 只读 |

输入模板见 `examples/cases.example.json`。

### 2.2 目录约定 <a id="layout"></a>

| 目录 | 内容 | 说明 |
| --- | --- | --- |
| `cases/` | 每批登记的**输入文件**（`<日期>_<任务>_<名称>.json`） | 幂等重跑与复核用（平台按 `summary` 去重，重跑只会跳过）；文件内附平台回读的 `case_id` |
| `exports/` | 平台快照（`<日期>_策展用例快照.json`） | 对账取证，口径见 [exports/README.md](exports/README.md) |
| `examples/` | 输入模板 | 不含真实数据 |

临时转储写 `test/temp/`（已 gitignore）；入库的只有 `cases/` 与 `exports/`。批次与对账结论以平台为准（用例编号只存平台，本仓不再维护台账），此处不复述。

### 2.3 已知口径缺口（待排期） <a id="gaps"></a>

| # | 缺口 | 现象 |
| --- | --- | --- |
| 1 | 对账只认 Python 标记 | `--reconcile` 扫 `**/*.py` 的 `kiwi_id(...)`；前端 Vitest 的 `describe('…（Kiwi N）')` 不在扫描范围，前端引用只能手工核对（实证：19 ~ 26、698 / 699） |
| 2 | `only_code` 会误报 | 只查策展产品，`BMS 自动化用例（CI）` 中的编号会显示为「平台缺」（实证 533 / 534）；建议加 `--include-ci` 或按产品分别比较 |

## 3. 字段与编号口径

- 字段可反查：`TestCase._meta.get_field("<f>").related_model`（category / priority / case_status / author / tag）。
- **编号跳号是平台机制**：用例编号全局自增、跨产品共享，策展新用例的实际编号请以 `register_cases.py` 回读为准。

> 依《文档生成规范》编写 · 测试资产仓库
