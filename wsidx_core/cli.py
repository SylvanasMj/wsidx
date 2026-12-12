"""CLI parser, dispatch, and self-description schema."""

import argparse
import math
import os
import sys
from functools import partial
from importlib import import_module

from wsidx_core.check_arguments import add_case_options, case_error

from wsidx_core.contracts import (
    CANDIDATES_FILE,
    CURRENT_GENERATION_FILE,
    EDGE_TYPES,
    EVIDENCE_CLASSES,
    GENERATION_DIRNAME,
    INDEX_DIRNAME,
    NODE_TYPE_DOMAIN,
    NODE_TYPES,
    NODE_TYPES_NEEDS_SEMANTICS,
    SCHEMA,
)
from wsidx_core.content_readers import MODULES
from wsidx_core.execution import add_execution_options
from wsidx_core.file_fingerprint import DEFAULT_CONTENT_CAP_MB


_COMMAND_MODULES = {
    "build": "build_pipeline",
    **dict.fromkeys(("find", "search", "show", "why", "stats", "stale"), "commands.query"),
    **dict.fromkeys(("refs", "chain", "impact"), "commands.graph"),
    **dict.fromkeys(("focus", "ensure"), "commands.task"),
    **dict.fromkeys(("context", "check"), "commands.assist"),
    "node": "commands.node",
    "line": "commands.source",
    **dict.fromkeys(("index", "cochange"), "commands.control"),
}


def __getattr__(name):
    # Keep existing cmd_* imports and overrides available without eagerly loading handlers.
    module = _COMMAND_MODULES.get(name[4:]) if name.startswith("cmd_") else None
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(import_module(f"wsidx_core.{module}"), name)


def _run_command(command, args):
    handler = getattr(sys.modules[__name__], f"cmd_{command}")
    return handler(args)


def _optional_commands(name):
    module = f"wsidx_core.commands.{name}"
    try:
        return import_module(module)
    except ModuleNotFoundError as exc:
        if exc.name != module:
            raise
        return None


def cmd_schema(args):
    """★ 自描述（学 okf 的 agentic-first）：一次调用即知全貌，不用读文档 ✓"""
    from wsidx_core.content_readers import AnalysisModules
    from wsidx_core.report import emit

    panel_commands = _optional_commands("panel")
    tune_commands = _optional_commands("tune")
    project_commands = _optional_commands("project")
    emit({"rec": "schema", "schema": SCHEMA, "entry": "python wsidx.py <cmd>",
          "cli_contract": cli_contract(),
          "analysis_modules": AnalysisModules(args.disable_module).states,
          "workflow": {
              "workspace_overview": ["context"],
              "task_files": ["focus", "<task keywords>"],
              "before_edit": ["check", "<workspace-relative path>"],
              "after_edit": ["check", "<workspace-relative path>", "--run", "<test executable>", "<args>"],
              "index": "先用 build 建立基线。check 使用该代关系和当前文件，修改后可增量更新基线。",
          },
          **({"panel_workflow": panel_commands.WORKFLOW} if panel_commands else {}),
          **({"tuning_workflow": tune_commands.WORKFLOW} if tune_commands else {}),
          **({"project_workflow": project_commands.WORKFLOW} if project_commands else {}),
          "cli_contract_note": "commands[].args 是便于阅读的摘要；自动调用必须以 cli_contract 为准。"
                              "cli_contract 由实际 argparse parser 生成，包含参数类型、默认值、choices、"
                              "必填性和参数顺序。",
          "output_convention": {
              "stdout": "正常命令结果为 JSONL，每行一个对象，rec 字段区分类型；见 preflight_errors 的例外",
              "rec_values": {"meta": "查询结果的口径声明（成功查询会发；具体命令的预检失败可能不发）",
                              "row": "结果行", "row2": "impact 的逐条结果", "schema": "schema 命令的本对象",
                             "error": "未预期内部错误"},
              "stderr": "给人/给 agent 的诊断，不参与 JSONL 解析",
              "preflight_errors": {
                  "no_command": {"stdout": "argparse 帮助文本", "stderr": "empty", "exit_code": 0},
                  "argparse": {"stdout": "empty", "stderr": "usage/error 文本", "exit_code": 2},
                  "missing_index": {"stdout": "empty", "stderr": "提示先 build", "exit_code": 2},
                  "internal": {"stdout": "一行 rec:error JSONL", "stderr": "可能含诊断", "exit_code": 4},
                   "cochange_unavailable": {"stdout": "一行 rec:meta JSONL", "stderr": "可能含诊断", "exit_code": 3}},
               "check_issues": {"stdout": "meta 和带状态的结果行", "exit_code": 5}},
          "artifact_publication": {
              "active_pointer": INDEX_DIRNAME + "/" + CURRENT_GENERATION_FILE,
              "generation_directory": INDEX_DIRNAME + "/" + GENERATION_DIRNAME + "/<generation_id>/",
              "flat_paths": "为旧消费者保留的尽力兼容副本，失败时可能落后；只有使用 CURRENT.json 的读者享有整代一致性",
              "atomicity": "整代写完并同步后，通过同目录 os.replace 原子切换 CURRENT.json；中断时旧代仍有效",
              "recovery": "指针损坏或目标代际不完整时查询失败关闭；执行 `wsidx build --force` 会从工作区扫描并发布新代际，不依赖损坏指针",
              "sqlite": {"enable": ["project", "enable", "--storage", "sqlite"],
                         "switch_to_jsonl": ["project", "enable", "--storage", "jsonl"],
                         "scope": "按项目或子面板选择。索引、引用和维护记录在同一事务提交。",
                         "read_revision": "提交编号用于校验查询。单库旧编号需要重新查询，已有 JSONL 存档可显式展开。"}},
          # ★★ Lattice 第三期 · 优先级 6（判据 §6）：**候选边通道的写入契约**
          #   ★ 目的：让**任何 agent（不只 DSH）**照这份自描述就能把候选写对 ——
          #     不必读 README、也不必猜字段 ✗
          #   ★★ 边界声明（判据 ⑥-3，必须随自描述一起给出）：
          #     工具**不生成**候选；它只保证「**候选不冒充证据**」，
          #     ★ **不保证候选是对的**（质量完全取决于写入方）✗✓
          "candidate_channel": {
              "path": INDEX_DIRNAME + "/" + CANDIDATES_FILE,
              "written_by": "★ **外部 agent 或人** —— 工具**自己从不创建/写入**这个文件",
              "isolation": "★ 与 edges.jsonl **物理隔离**：候选**永不**进主图；"
                           "默认查询**不读**它；只有显式 `refs <路径> --with-candidates` 才读",
              "format": "JSONL，**一行一条完整对象**（★ 不要把一条记录写成多行）",
              "required": ["from", "to"],
              "recommended": ["confidence", "producer", "note"],
              "optional": ["line", "snippet", "form"],
              "ignored": ["edge_type", "status", "verification_state"],
              "ignored_note": "★ 这三个字段**你写什么都会被覆盖**："
                              "`edge_type` 恒为 `candidate`、`status` 恒为 `unverified`、"
                              "`verification_state` 恒为 `candidate` —— "
                              "**即便你写 verified 也会被强制降级**（判据 ②-c）✗✓",
              "example_line": "{\"from\":\"某文件.md\",\"to\":\"目标文件.md\","
                              "\"confidence\":0.62,\"producer\":\"gpt-5\","
                              "\"note\":\"我猜它们相关，但这是猜测不是证据\"}",
              "read_back_shape": {"source": CANDIDATES_FILE, "status": "unverified",
                                  "verification_state": "candidate", "edge_type": "candidate"},
              "boundary": "★★ 工具只保证「**候选不冒充证据**」；"
                          "**不保证候选是对的** —— 候选质量完全取决于写入方 ✗✓",
          },
          # ★★ 第四期 P4（判据 `验收判据_第四期_目标22.md`）：**节点语义通道的写入契约**
          #   ★ 目的同边通道：让任何 agent（不只 DSH）照这份自描述就能把主张写对，
          #     不必读 README、也不必猜字段 / 文件放哪 ✗
          #   ★★ 边界声明（必须随自描述给出）：
          #     工具**不产生**语义节点，也**不验证**任何一条语义主张 ——
          #     它只保证「**主张不冒充事实**」，**不保证主张是对的** ✗✓
          #   ★ 为什么这条通道**必须存在**（第 32 轮 recon 实测）：
          #     `concept`/`decision`/`constraint` 在 `NODE_TYPE_RULES` 里**一条规则都没有**
          #     ⇒ 工具**永不推导**它们 ⇒ 若不给出这条通道，协议 P4 的
          #       「必须人工确认或走 candidate 层」在机制上就是**空的** ✗✓
          "node_semantic_channels": {
              "why": "concept/decision/constraint 需要读懂句子 ⇒ 工具**永不推导**它们"
                     "（判据 ③-4）；它们**只能**来自外部主张，所以必须有一条**被隔离的**通道",
              "channels": [
                  {"mode": "candidate", "path": INDEX_DIRNAME + "/node_candidates.jsonl",
                   "written_by": "★ **外部 agent 或人** —— 工具**自己从不创建/写入**这个文件",
                   "read_by": "`node ... --with-candidates`（**默认不读**）",
                   "required": ["path", "proposed_type"],
                   "recommended": ["producer", "confidence", "note"],
                   "optional": ["line"],
                   "ignored": ["type", "status", "verification_state", "tool_verified"],
                   "read_back_shape": {"type": None, "proposed_type": "<文件里写的>",
                                       "status": "unverified", "verification_state": "candidate",
                                       "tool_verified": False,
                                       "source": "node_candidates.jsonl"},
                   "example_line": "{\"path\":\"某文档.md\",\"proposed_type\":\"concept\","
                                   "\"producer\":\"gpt-5\",\"note\":\"我猜这是一条概念节点，"
                                   "但这是猜测不是证据\"}"},
                  {"mode": "confirmed", "path": INDEX_DIRNAME + "/node_confirmed.jsonl",
                   "written_by": "★★ **只有人**该写这个文件",
                   "read_by": "`node ... --with-confirmed`（**默认不读**）",
                   "required": ["path", "type"],
                   "recommended": ["confirmed_by", "confirmed_at", "note"],
                   "optional": ["line"],
                   "ignored": ["status", "verification_state", "tool_verified"],
                   "read_back_shape": {"type": "<文件里写的>", "status": "confirmed",
                                       "verification_state": "human-claim",
                                       "tool_verified": False,
                                       "source": "node_confirmed.jsonl"},
                   "example_line": "{\"path\":\"某文档.md\",\"type\":\"concept\","
                                   "\"confirmed_by\":\"用户\",\"confirmed_at\":\"2026-09-27\"}"}],
              "type_domain": list(NODE_TYPE_DOMAIN),
              "ignored_note": "★★ 这些字段**你写什么都会被覆盖**：候选层的 `type` **恒为 None**、"
                              "`status` 恒 `unverified`；两层 `tool_verified` **恒 false** —— "
                              "**即便你写 verified/confirmed 也会被强制降级**（判据 N-3）✗✓ "
                              "★ 被覆盖掉的原值**不丢**：落在 `ignored_claims` 里可核对",
              "malformed_reporting": "乱行**不会被静默丢弃**：非法 JSON / 缺 `path` / 类型越域，"
                                     "分别记行号到 `malformed` / `missing_path` / `bad_type`，"
                                     "随 meta 报出并写 stderr（判据 N-6）",
              "boundary": "★★ 工具只保证「**主张不冒充事实**」，"
                          "**不保证主张是对的** —— 主张质量完全取决于写入方；"
                          "★ 连**确认层**也不背书：`tool_verified` 恒 false，"
                          "工具只是把 `confirmed_by` **原样回显**（判据 N-9）✗✓",
          },
          "commands": [
              {"name": "build", "args": ["--force", "--content-cap-mb N"],
               "does": "遍历工作区，产出 manifest.jsonl(L0清单) + edges.jsonl(L2引用图) + meta.json(口径)"},
              {"name": "line", "args": ["<相对路径或 panel:path>", "<行号>", "--end-line N", "--brief"],
               "does": "读取当前 Python 文件的指定行、所属定义和静态线索。不导入代码，也不运行测试。"},
              {"name": "find", "args": ["<词>", "--limit N", "--kind doc|code|binary|other", "--content", "--brief"],
               "does": "默认查文件路径与摘要。--content 扩展至正文，--kind 可限定文件类别。"},
              {"name": "context", "args": ["--limit N"], "does": "列出项目的入口、配置与测试线索。"},
              {"name": "check", "args": ["<路径>", "--brief", "--limit N", "--task WORDS [--cases] [--case-value VALUE] | --graph-only", "--run PROGRAM ..."],
               "does": "检查目标文件与关联测试，可执行指定的验证命令。"},
              {"name": "search", "args": ["<query>", "--all-terms", "--scope PATH", "--field F", "--content", "--literal", "--no-fuzzy", "--exact", "--brief"],
               "does": "★ 只读 manifest 的 path/basename/head（正文需显式开启），返回 lexical candidate。"
                       "支持 exact → normalized → substring → fuzzy 分级，以及 ANY/ALL 联合搜索。"
                       "--exact 按完整文件名或相对路径精确匹配，保留同名候选。"
                       "★ 每行恒 match_state=candidate；score 只用于排序，**不是 confidence、verification 或事实可信度**。"
                       "★ search 永不写 edges.jsonl，也不会因为相似度生成任何关系。"},
              {"name": "show", "args": ["<路径>..."], "does": "清单条目 + 入边/出边计数"},
              {"name": "refs", "args": ["<路径>... | -", "--max-ambig N", "--nearest", "--state S", "--limit N",
                                         "--occurrences"],
               "does": "入边：谁引用了它。支持从 stdin 读 path ⇒ 可管道串联；--max-ambig 1 / --nearest / "
                       "--state verified 都是可信度过滤；★ 默认只显示 50 条，超限会在 meta 里显式报 truncated:true。"
                       "--occurrences 展开同一关系的全部已存原文，并标记是否齐全。"},
              {"name": "chain", "args": ["<路径>... | -", "-d N", "--out", "--max-ambig N",
                                         "--nearest", "--state S", "--limit N"],
               "does": "多跳：默认向上追引用者（改这个会影响谁）；--out 向下展开（它依赖谁）；"
                       "★ 每次都会报 ambiguous_hops 与 total_before_limit。"
                       # ★★ 2026-09-27 补（判据 ④-6 要求）：**必须写明这是小样本** ✗✓
                       "★★ **这是「小样本」，不是「全部影响」** —— 实测默认剪枝**漏失 "
                       "84.8%（受控 DAG）/ 94.0%（真实工作区）**；`--exhaustive` 在真实工作区"
                       "**深度 3 就撞 20 万上限** ✗✓。"
                       "⇒ 要「当前任务下的可信影响面」请用 **`impact`**（分层 + 每层报完整性）；"
                       "`chain` 只适合**小范围精确多跳**（例如确认一条具体链路）"},
              {"name": "impact", "args": ["<路径|任务词>", "--limit N", "--top N",
                                           "--with-candidates", "--seed-limit N", "--brief"],
                "does": "★★ **影响分析**：返回「当前任务下**可信影响面**」，按关系类型**分层**。"
                        "★ 四层 = Direct(reference/dependency) · Risk(constraint/validation) · "
                        "Historical(co-change) · Candidate(semantic)。"
                        "★★ **每层自带完整性声明**（total_known/returned/truncated/"
                        "not_included_reason/completeness）；"
                        "★★ 顶层明说「**这不是完整影响面**」—— 完整性是逐层的，"
                        "不存在全局的「全部影响」✗✓。"
                        "★ 空层**必须说清为什么空**（Risk 恒空=需要语义；Candidate 恒空=默认不读；"
                        "Historical 空=非 git 仓库）——不许静默省略。"
                        "★ `chain` 的实测漏失 84.8%~94.0%，所以本命令**不追求返回所有路径**"},
               {"name": "why", "args": ["<路径>..."], "does": "口径解释：它为什么在索引里 / 本索引不覆盖什么"},
               # ★★ Lattice 第三期 ③（判据 §3）
               {"name": "node", "args": ["<路径>... | -", "--type T", "--limit N",
                                          "--with-candidates", "--with-confirmed"],
                "does": "★★ **节点视图**：`{id, type, source, evidence, lifecycle, "
                        "derived_from, derive_rule}`。"
                        "★ `type` ∈ file/doc/script/test/schema/config/fixture/artifact —— "
                        "**只由路径 + 扩展名判定**（规则写死在 `NODE_TYPE_RULES`，"
                        "顺序即优先级，可复算）。"
                        "★★ **`file` 是唯一有一手证据的节点类型**；其余都是"
                        "**对文件的视图**，必带 `derived_from` + `derive_rule` ⇒ "
                        "**绝不凭空造节点**（判据 ③-2）✗✓。"
                        "★★ `concept`/`decision`/`constraint` **本工具不推导**"
                        "（需要读懂句子 ⇒ 确定性做不到，判据 ③-4）✗ —— 它们**只能**作为"
                        "**外部主张**从两条**默认不读**的通道**回显**："
                        "`node_candidates.jsonl`（`--with-candidates`，`type` 恒 null、"
                        "主张只在 `proposed_type`）与 `node_confirmed.jsonl`"
                        "（`--with-confirmed`，`status:confirmed` 但 `tool_verified` 恒 false）。"
                        "★ 不传开关时本命令输出**逐字节不变**；工具**从不写入**这两个文件 ✗✓。"
                        "★ `lifecycle` 只用确定性信号（manifest 成员性 + 是否在盘上）⇒ "
                        "**没有**「过时/废弃」这类语义值 ✗。"
                        "★ 证据要么是一手证据（文件 sha1），要么**显式**标 "
                        "`evidence_status:none` + 原因 —— **不许空着但照样存在** ✗✓"},
              {"name": "stats", "args": [], "does": "规模 + 被引用最多的文件 top + 同名污染统计"},
              {"name": "cochange", "args": ["<路径>...", "--top N", "--commits N",
                                            "--min-support S", "--min-lift L"],
               "does": "★ 从 git 历史挖共变：「改了 A 通常还要一起改什么」。"
                       "用 support/confidence/lift（Zimmermann ROSE, IEEE TSE 2005），"
                       "★ 不是数原始共现次数；★ 会自报 reliable —— 有效提交 <100 时明说不可靠"},
              # ★ 2026-09-27 补：schema 原先**没把「自己」列进来**（自描述漏了自己）✗✓
              #   由 `_自检.py` 的 [4] 项抓到（能派发但未声明）✓
              {"name": "schema", "args": [],
               "does": "本对象：输出全部命令、参数、输出约定、硬规矩、退出码 —— "
                       "agent 一次调用即知全貌，不用读文档"},
              {"name": "stale", "args": [],
               "does": "★ 确定性陈旧判定：全量重扫并与索引逐条对拍，报 changed/missing/new。"
                       "★ 比查询里的有界探针强（探针只能说「未检出变化」）；代价是慢（全盘 walk）"},
              {"name": "focus", "args": ["<任务描述>", "--hops N", "--limit N",
                                         "--max-degree N", "--expand-class AB"],
               "does": "★ 任务下钻：不追求全链路遍历，而是产出「核心 / 必须检查 / 可能影响 / 未加载」"
                       "的最小可信子图。★ 扩跳只走可信边（A-*/B-* 且 verified）；"
                       "★ 枢纽（度数 > 本工作区 P99）纳入结果但**不当跳板**"},
              {"name": "ensure", "args": ["--rebuild"],
               "does": "★ 会话入口：检查 generation → 有界探针判陈旧 → 需要则走增量重建并报告做了什么。"
                       "★ **不常驻**（无守护/无监听）—— agent 每开新会话调一次即可"},
              {"name": "index", "args": ["build | list | refs", "[<空间限定路径>]", "--deep"],
               "does": "★ **控制面（Control Plane）**：build = 发现子空间 + 跨空间解析外部锚点 + 写 registry.json；"
                       "list = 列注册表 **+ 每个子空间的多维健康状态**；refs = 合并查询「本地边 + 跨空间边」。"
                       "★ 空间 = 「自己带 .wsidx 索引的目录」（**不猜边界**，边界由人决定）；"
                       "★ 跨空间边一律标 candidate（只做了「名字对上了」，没做作用域判断）。"
                       "★★ `list` 每行给出 `health_flags`，重点两条："
                       "`STALE_REGISTRY`（注册表快照落后于子索引 ⇒ 行里的 files/edges **是旧的**）· "
                       "`ARTIFACT_SCHEMA_STALE`（产物由旧版工具所建 ⇒ 新字段可能整片缺失）。"
                       "★ `--deep` 才**逐条边**确认字段（默认只用 meta 判，便宜）——"
                       "**只有它能抓到「edges.jsonl 被手工改过」**。"
                       "★★ 领域标签（Data/Evaluation/Research/Execution 之类）**由人手写** "
                       "`<root>/.wsidx.control.json` 提供，工具**只透传、绝不自己编**："
                       "没人写就报 `declared:false` + 全 null，**不是**「没有这些东西」",
               "control_config": "<root>/.wsidx.control.json（可选，纯 JSON）"
                                 "{\"spaces\":{\"<空间标签>\":{\"role\":\"…\","
                                 "\"maintenance\":{…},\"exposes\":[…],\"depends_on\":[…]}}}"},
              *([panel_commands.COMMAND_SCHEMA] if panel_commands else []),
              *([tune_commands.COMMAND_SCHEMA] if tune_commands else []),
              *([project_commands.COMMAND_SCHEMA] if project_commands else []),
          ],
          "hard_rules": [
              "★ 0 命中 ≠ 不存在：必须在 meta.notice 的口径内理解（错题库 12-工具.md:2427）",
               "★ coverage.scan_complete=false 或 coverage_ratio_state=unknown 时，索引是不完整视图；"
               "排除项是主动策略，enumeration_errors/file_stat_errors 是扫描失败，两者不得混为一类",
               "★ 目录 symlink / Windows junction 不跟随遍历；记录在 coverage.directory_links_not_followed，"
               "并把 scan_complete 置 false、coverage_ratio_state 置 unknown",
              "★ 截断 ≠ 完整：meta.truncated=true 时必须看 total_before_limit，"
              "禁止把 --limit 截断后的结果当完整答案上报"
              "（证据：DeusData/codebase-memory-mcp #1382 实测，静默截断使召回 0.723 → 0.525）",
              "★ 退化 ≠ 有效：出现 warning:degenerate_signal 时，该榜的【次序】没有意义，"
              "只能当「有没有关系」的集合用 ✗✓",
              "★ 索引目录 .wsidx/ 自身被排除，避免「自证」把零引用伪造成有引用",
              "★ 不含任何项目专属路径；项目规则写在 <root>/.wsidxignore",
              "★ 依赖仅 Python 3 标准库；产物仅 JSONL/JSON —— 任何 agent 都能用",
              # ★★ Lattice 第三期 · 优先级 1（判据 §1）
              "★ `edge_type` 是 `evidence_class` 的**纯函数**（reference / dependency），"
              "**不是**语义判断 ⇒ ★ 实测本工作区 `dependency` = **0 条（0.000%）**、"
              "`reference` = 100% —— 「**枚举保留、内容为空**」是一个**结论**，不是缺陷 ✗✓。"
              "★ `constraint`/`validation` 需要语义 ⇒ 工具**永不产出**；"
              "`history` 来自 git cochange、`candidate` 来自 candidates.jsonl，**都不进 edges.jsonl**",
              # ★★ Lattice 第三期 · 优先级 2（判据 §2）
              "★ **摘要 ≠ 现状**：`registry.json` 里的 files/edges/coverage 是 `index build` **那一刻**的快照；"
              "子索引后来重建了它**不会自动更新** ⇒ 看到 `STALE_REGISTRY` 就说明**行里的数字是旧的**。"
              "★ 这不是「索引坏了」，是「**摘要没跟上**」✗✓",
              "★ **能跑 ≠ 形状对**：产物由**旧版工具**建的索引**不会自动补新字段** ——"
              "实测某旧索引 generation=3，**68771 条边 100% 缺 `evidence_class`/`edge_type`** ✗✓"
              "⇒ `artifact_schema_ok=false` / `ARTIFACT_SCHEMA_STALE` 时，"
              "**不要**把基于新字段的结论当真；先 `build --force`",
              "★ **领域知识只能由人写**：工具**不硬编码**任何 Domain 名，也**不替人编** role ——"
              "没人写 `.wsidx.control.json` 就报 `declared:false`，禁止把 null 读成「该空间没有对外接口」✗✓",
              # ★★ Lattice 第二期补的三条（对应 focus / 候选通道 / ensure 三个新命令，
              #    判据 §1 / §2 / §3）。★ 三条都是「**别把有限的东西当成完整的**」同族 ✓
              "★ 未纳入 ≠ 无关：`focus` 的 `not_loaded` 只表示「**没有纳入本次子图**」"
              "（任务词没命中 + 不在 core 的 N 跳内）—— **不是**「与任务无关」✗✓ "
              "⇒ 禁止把它当「已确认无关」使用",
              "★ 候选 ≠ 证据：`candidates.jsonl` 里的行**永远**是 `unverified`，"
              "即便文件里自己写了 verified 也会被强制降级。"
              "⇒ 工具只保证「**候选不冒充证据**」，**不保证候选是对的** ✗✓",
              "★ 未检出变化 ≠ 最新：`ensure` 报 `fresh` 只是「**有界探针未检出变化**」"
              "（默认抽样 50 个文件）—— **不等于**索引是最新的。"
              "要确定性结论请跑 `stale`（全量对拍）✗✓"],
           "exit_codes": {"0": "成功（含 0 命中）",
                          "2": "索引/注册表不存在，或 argparse 参数错误（后者只输出 stderr usage）",
                         "3": "cochange 无法执行（不是 git 仓库 / 无 git / 无历史）",
                         "4": "★ 未预期的内部错误（结构化错误信封 rec:\"error\"）。"
                              "★ 这【不是】「没有数据」，禁止当「不存在」用"}})
    return 0


# ══════════════════════════════════════════════════════════════════════
def build_parser(*, include_panel=True, include_tune=True, include_project=True):
    ap = argparse.ArgumentParser(prog="wsidx", description="通用工作区索引 / 链式引用追踪")
    ap.add_argument("--root", default=os.getcwd(), help="工作区根（默认当前目录）")
    ap.add_argument("--disable-module", action="append", choices=tuple(MODULES), default=[],
                    help="本次停用可选分析模块。可重复指定，变更后可重建索引")
    sub = ap.add_subparsers(dest="cmd")

    b = sub.add_parser("build", help="建索引")
    b.add_argument("--force", action="store_true")
    b.add_argument("--content-cap-mb", type=float, default=DEFAULT_CONTENT_CAP_MB)
    add_execution_options(b)
    # ★ 遗留②：增量。只重扫「变了的文件」；名字表一变即自动退回全量（可证明正确）✓
    b.add_argument("--incremental", action="store_true",
                   help="增量重建：复用 mtime+size 未变文件的清单与边；"
                        "★ 若名字表（含同名候选名单）有任何变化 ⇒ 自动退回全量")

    line = sub.add_parser("line", help="从 Python 行号找所属类、函数和导入线索，读取当前文件")
    line.add_argument("path", help="工作区相对路径或 panel:path")
    line.add_argument("line", type=int, help="行号，从 1 开始")
    line.add_argument("--end-line", type=int, help="同时展开到指定行（含），长段按页返回")
    line.add_argument("--brief", action="store_true", help="保留定义行与绑定证据，省略定义跨度")

    f = sub.add_parser("find", help="在当前面板查路径和摘要。跨面板正文用 panel ask search 关键词 --content --all --brief")
    f.add_argument("word")
    # ★ 默认 50：原先 40 是**无依据**的，且与 `refs` 的默认 50 不一致 ✗✓
    #   统一为 50 的依据：与 refs 对齐，避免"同一类限流参数两个值"造成的困惑；
    #   50 这个值本身的依据见 refs 处（实测枢纽文件 160 个引用者 ≈ 14.4k token 会撑上下文）
    f.add_argument("--limit", type=int, default=50)
    f.add_argument("--kind", default=None, choices=["doc", "code", "binary", "other"])
    f.add_argument("--content", action="store_true", help="额外读取当前面板的正文")
    f.add_argument("--brief", action="store_true", help="简报列出命中路径与匹配来源，查正文仍需 --content")

    se = sub.add_parser("search", help="模糊/联合候选搜索（只读 manifest，不产生边）")
    se.add_argument("query", help="一个或多个空格/逗号分隔的词")
    mode = se.add_mutually_exclusive_group()
    mode.add_argument("--all", "--all-terms", dest="all_terms", action="store_true",
                      help="要求同时命中全部词。跨面板搜索请用 panel ask search 关键词 --content --all --brief")
    mode.add_argument("--literal", action="store_true", help="只查正文中连续的原文，区分大小写，不分词")
    se.add_argument("--scope", default=None, help="路径前缀范围，如 forge_weight_module")
    se.add_argument("--field", choices=["path", "basename", "head", "content"],
                    default=None, help="只查指定字段；content 会读正文")
    se.add_argument("--content", action="store_true", help="额外读取当前面板的正文")
    se.add_argument("--brief", action="store_true", help="正文搜索只显示范围和命中位置")
    se.add_argument("--kind", default=None, choices=["doc", "code", "binary", "other"], help="文件类别过滤")
    se.add_argument("--limit", type=int, help="最多显示几条（默认 50，简报 10）")
    se.add_argument("--no-fuzzy", action="store_true", help="只做 exact/normalized/substring")
    se.add_argument("--exact", action="store_true", help="按完整文件名或相对路径匹配，忽略字母大小写")

    for name in ("show", "refs", "why"):
        s = sub.add_parser(name)
        s.add_argument("paths", nargs="*")
        s.add_argument("--pick", type=int, default=None,
                       help="同名/同后缀命中多个时，显式选择第 N 个候选（1 起）；不给则不猜并列出候选")
        if name == "refs":
            s.add_argument("--occurrences", action="store_true", help="展开同一关系的多处原文并报告是否齐全")
            s.add_argument("--max-ambig", type=int, default=0,
                           help="丢掉候选数 > N 的边（0=不丢，1=只留唯一目标）")
            s.add_argument("--nearest", action="store_true",
                           help="★ 只留「目录树上离引用者最近」的候选（同名消歧，推荐）")
            s.add_argument("--state", choices=["verified", "candidate", "unknown", "invalid"],
                           default=None,
                           help="★ 只留该 verification_state 的边（verified = 唯一候选且最近）")
            # ★ 遗留④：按「解析度」过滤 —— 并列候选**内容相同**的不算歧义 ✓
            s.add_argument("--resolved", action="store_true",
                           help="★ 只留「已解析」的边：唯一候选，或并列候选**内容完全相同**（同一 sha1）")
            # ★ Lattice 第二期④：按证据形态过滤（支持前缀，如 B 表示全部 B-*）✓
            s.add_argument("--evidence-class", default=None,
                           choices=list(EVIDENCE_CLASSES) + ["A", "B", "C"],
                           help="★ 按证据形态过滤：A-import / B-backtick / B-quote / B-path / "
                                "B-guide / B-assign / C-bare；也可给前缀 A/B/C")
            # ★ Lattice 第三期 · 优先级 1：按关系类型过滤（判据 §1 ①-6）✓
            s.add_argument("--edge-type", default=None,
                           choices=list(EDGE_TYPES),
                           help="★ 按关系类型过滤：reference / dependency / candidate（history 不在主图）。"
                                "★ 注意 edge_type 是 evidence_class 的**纯函数**："
                                "本工作区实测 dependency = 0 条 ⇒ 选了会返回 0 命中（那是真事实）")
            # ★ Lattice 第二期②：读**候选边通道**（物理隔离；默认不读）✓
            s.add_argument("--with-candidates", action="store_true",
                           help="★ 额外读 `<root>/.wsidx/candidates.jsonl`（AI 只能提候选）。"
                                "★ 读出来的行一律带 source + status:unverified，**永不**标 verified")
            # ★ 遗留④：**启发式**并列打破 —— 显式开启，且结果**永远是猜测** ✓
            s.add_argument("--heuristic", action="store_true",
                           help="★ 用「入度最大者」打破并列（实测可多解 61.3%%）。"
                                "★ 这是**猜测不是证据**：结果会带 tie_break_is_guess=true，"
                                "且**永不**标 verified —— 默认关闭")
            # ★ 默认限流：实测枢纽文件（claim.py）有 160 个引用者 ≈ 14.4k token，
            #   无上限输出会把上下文撑爆 ⇒ 默认 50，且**超限会被显式报告**（不静默）✓
            s.add_argument("--limit", type=int, default=50,
                           help="最多显示多少条（默认 50；超限会在 meta 里报 truncated）")

    # ★★ 判据 ④-6：帮助文本**必须写明这是小样本** ——
    #   实测默认剪枝漏失 84.8%（受控）/ 94.0%（真实）⇒ 不许让调用方以为它给了全部影响 ✗✓
    c = sub.add_parser("chain", help="多跳链式（★ 小样本，不是全部影响；要影响面用 impact）")
    c.add_argument("paths", nargs="*")
    # ★ 默认 2（原为 3）：依据 ultra-fabric code-map 研究 §10 的实测 ——
    #   深度 1→2 只多 +0.005 覆盖率、多花 201 token；2→3 多 +0.006、多花 256 token，
    #   「每 1K token 的效率在所有深度上相同」⇒ 该研究把上限定在 2 ✓
    #   ⚠ 那是【代码符号图】上量的，我们是【文档引用图】，数值不能直接搬 ⇒
    #     这里只借「默认别太深」这个方向，具体值待本地实测再定 ✓
    c.add_argument("-d", "--depth", type=int, default=2)
    c.add_argument("--out", action="store_true", help="向下展开（它引用了谁）")
    c.add_argument("--limit", type=int, default=25)
    c.add_argument("--max-ambig", type=int, default=0,
                   help="丢掉候选数 > N 的边（0=不丢，1=只留唯一目标，推荐 1）")
    c.add_argument("--nearest", action="store_true",
                   help="★ 只留「目录树上离引用者最近」的候选（同名消歧，推荐）")
    c.add_argument("--state", choices=["verified", "candidate", "unknown", "invalid"],
                   default=None,
                   help="★ 只留该 verification_state 的边（verified = 唯一候选且最近）")
    # ★ 遗留⑤：完备枚举（用于量化剪枝漏了多少）；**必须带上限**，触顶会显式报告 ✓
    c.add_argument("--exhaustive", action="store_true",
                   help="★ 枚举**全部简单路径**（与剪枝 DFS 对拍用）。会爆炸 ⇒ 有 --max-paths 上限，"
                        "触顶时 exhaustive_truncated=true")
    c.add_argument("--max-paths", type=int, default=200000,
                   help="--exhaustive 的路径数上限（默认 20 万；触顶显式报告，不当成全部）")

    # ★★ Lattice 第三期 ④：**Impact Analysis** —— 「当前任务下的可信影响面」（按关系类型分层）
    im = sub.add_parser("impact", help="影响分析：按关系类型分层的可信影响面（★ 不是全部影响）")
    im.add_argument("target", help="种子：可解析的路径，或能命中 path/head 的任务词")
    im.add_argument("--brief", action="store_true", help="保留逐条证据，用简短状态说明各层的范围")
    im.add_argument("--limit", type=int, default=50,
                    help="Direct 层最多显示多少个邻居（默认 50；超限会在该层报 truncated）")
    im.add_argument("--top", type=int, default=20, help="Historical 层最多显示多少条")
    im.add_argument("--commits", type=int, default=400, help="挖多少条 git 提交算共变")
    im.add_argument("--min-support", type=float, default=0.02)
    im.add_argument("--min-lift", type=float, default=2.0)
    im.add_argument("--seed-limit", type=int, default=20,
                    help="任务词模式下最多取多少个种子节点（默认 20）")
    # ★ 与 refs 同一约定：候选通道**默认不读**，要显式开（判据 ②-b）
    im.add_argument("--with-candidates", action="store_true",
                    help="★ 额外读候选边通道作为 Candidate 层（默认不读；读到的行恒 unverified）")

    no = sub.add_parser("node", help="节点视图：把文件升级为**带溯源的类型化节点**（★ 不凭空造节点）")
    no.add_argument("paths", nargs="*", help="路径（不给则按 --type 枚举）")
    # ★ 第四期 P4（判据 `目标22`）：choices 里**补上**三个语义类型 ——
    #   原先它们连**问都问不到**（argparse 直接 invalid choice）⇒ 协议 P4 的
    #   「人工确认 / candidate 层」在机制上是空的 ✗✓
    #   ★ 注意：能**问**到 ≠ 能**推导**出；确定性枚举仍然只产 8 类（判据 N-8）✗
    no.add_argument("--type", default=None,
                    choices=list(NODE_TYPES) + list(NODE_TYPES_NEEDS_SEMANTICS),
                    help="★ 只列该类型。前 8 个由**路径+扩展名**判定（规则写死、可复算）；"
                         "后 3 个（concept/decision/constraint）**只能**来自语义通道 ⇒ "
                         "不传下面的开关时它必然 0 命中，且会**显式说明这是结构性的**")
    no.add_argument("--limit", type=int, default=200,
                    help="--type 枚举时最多列多少个（默认 200；超限会显式报截断）")
    # ★ 第四期 P4：两条语义通道，**各自独立、默认都不读**（判据 N-2/N-9）✓
    #   ★ 为什么不合成一个开关：合成之后「AI 提的候选」与「人确认的事实」
    #     在**调用层面**就无法区分 —— 而本项目的核心区分正是「事实 vs 主张」✗✓
    no.add_argument("--with-candidates", action="store_true",
                    help="★ 额外读 `<root>/.wsidx/node_candidates.jsonl`（**默认不读**）："
                         "外部 agent/人 提的**语义**节点候选。"
                         "★ 读回来 `type` **恒为 None**（主张只在 `proposed_type`）、"
                         "`status` 恒 unverified、`tool_verified` 恒 false；"
                         "文件里自己写 `type`/`status` 一律**被忽略并留痕**在 `ignored_claims`")
    no.add_argument("--with-confirmed", action="store_true",
                    help="★ 额外读 `<root>/.wsidx/node_confirmed.jsonl`（**默认不读**）："
                         "**人**确认过的语义节点。★ 工具**没有验证**这条确认，"
                         "只把 `confirmed_by`/`confirmed_at` **原样回显**（缺则显式 null）"
                         "⇒ `tool_verified` 恒 false：**来源已记录 ≠ 已确认**")
    # ★ 与 refs 同一约定：`node -` 从 stdin 读路径（由 read_stdin_paths 处理，无需额外开关）✓

    sub.add_parser("stats")
    sub.add_parser("schema")
    # ★ P4：确定性陈旧判定（全量对拍，慢但确定；与查询里的有界探针分工）
    sub.add_parser("stale")
    # ★ Lattice 第二期①：任务下钻 —— 「为了完成这个任务，我需要哪些节点？」
    fo = sub.add_parser("focus", help="任务下钻：产出「核心/必须检查/可能影响/未加载」最小子图")
    fo.add_argument("task", help="任务描述（空格/逗号分隔的词会被分别命中）")
    # ★ 默认 hops **由实测选定**（不是随手给）：判据 ①-c 要求子图 < 全图 5%
    #   实测（火炬工作区，5665 文件）：
    #     hops=1 → 导航模块 1.99% ✓ · 打造 4.38% ✓
    #     hops=2 → 导航模块 6.07% ✗ · 打造 9.94% ✗ · 验收台账 24.64% ✗
    #   ⇒ 默认取 1（"核心 + 直接邻居"，正合「任务下钻」的用途）；
    #     需要更深时显式 `--hops 2`，但**规模会超标，判据已注明** ✗✓
    fo.add_argument("--hops", type=int, default=1,
                    help="从 core 沿**可信边**扩几跳（默认 1 —— 实测 hops=2 会使子图超过全图 5%%）")
    fo.add_argument("--limit", type=int, default=20, help="core 最多几个节点（默认 20）")
    fo.add_argument("--kind", default=None, help="只在某类文件里找 core")
    # ★ 枢纽抑制阈值：默认取**本工作区度数分布的 P99**（自适应，有实测依据）；
    #   显式给 0 表示不抑制（会退化成"拉进全图"，判据 ①-c 会判无价值）✓
    fo.add_argument("--max-degree", type=int, default=0,
                    help="度数超过它的节点**纳入结果但不继续扩**（默认 0 = 用本工作区 P99）")
    # ★ 可信边界：扩跳只走这些证据等级，默认 A+B（GPT 提案原话「在可信边界内」）✓
    fo.add_argument("--expand-class", default="AB",
                    help="扩跳只走这些证据前缀的边（默认 AB；给空串表示全走）")
    # ★ Lattice 第二期③：会话入口 —— 检查代际 → 按需增量 → 报告做了什么（无常驻进程）✓
    en = sub.add_parser("ensure", help="会话入口：检查索引代际，必要时按需增量（不常驻）")
    en.add_argument("--rebuild", action="store_true",
                    help="检出陈旧时**真的重建**（走增量）；不给则只报告不动手")
    en.add_argument("--content-cap-mb", type=float, default=DEFAULT_CONTENT_CAP_MB)
    add_execution_options(en)

    context = sub.add_parser("context", help="查看项目主要目录、入口线索、配置和测试")
    context.add_argument("--task", help="为要处理的任务返回可继续调用的查询参数")
    context.add_argument("--brief", action="store_true", help="首先查看入口、测试及配置，每类最多三项")
    context.add_argument("--limit", type=int, default=10, help="每个区段最多显示多少条")

    check = sub.add_parser("check", help="检查当前文件，选测用 check <路径> --task <源码短词或测试名> --brief")
    check.add_argument("paths", nargs="+", help="要检查的工作区文件路径")
    check.add_argument("--brief", action="store_true", help="先看测试候选、关键行和检查范围，去掉此项可查看完整记录")
    check.add_argument("--depth", type=int, default=2, help="沿已解析的 Python 导入回查几跳")
    check.add_argument("--limit", type=int, default=50, help="最多列出和检查多少个关联文件")
    check.add_argument("--test-timeout", type=float, default=120, help="指定的验证命令可运行的秒数")
    selection = check.add_mutually_exclusive_group()
    selection.add_argument("--graph-only", action="store_true", help="仅按索引关系选测，省略断言字面量的有界搜索")
    selection.add_argument("--task", help="优先匹配调用或字符串的同一行，再按测试函数名查弱线索")
    add_case_options(check)
    check.add_argument("--junit-report", help="验证命令本次生成的 JUnit XML 路径，需要有已执行的测试")
    check.add_argument("--run", nargs=argparse.REMAINDER,
                       help="显式传入验证程序和参数；放在其他参数之后")

    # ★ P3：L0 注册表 + 跨空间边（Lattice 分层）
    ix = sub.add_parser("index", help="L0 注册表 / 跨空间边（Lattice 分层）")
    ix.add_argument("action", choices=["build", "list", "refs"],
                    help="build=发现空间并做跨空间解析; list=列注册表; refs=合并查入边")
    ix.add_argument("targets", nargs="*",
                    help="`index refs` 用：空间限定路径，如 A/a_doc.md")
    # ★ Lattice 第三期 ②-1：深查每条边的字段（默认关 —— 它是全量扫描，很贵）
    ix.add_argument("--deep", action="store_true",
                    help="★ `index list` 用：**真去数**每条边有没有当前 schema 的字段"
                         "（默认只用 meta 判，便宜）。★ 也只有它能抓到"
                         "「edges.jsonl 被手工改过」这种情况")
    panel_commands = _optional_commands("panel") if include_panel else None
    if panel_commands:
        panel_commands.add_panel_parser(sub)
    tune_commands = _optional_commands("tune") if include_tune else None
    if tune_commands:
        tune_commands.add_tune_parser(sub)
    project_commands = _optional_commands("project") if include_project else None
    if project_commands:
        project_commands.add_project_parser(sub)

    cc = sub.add_parser("cochange", help="共变查询（从 git 历史挖「总是一起改」）")
    cc.add_argument("paths", nargs="*", help="给了就查「改了它还要改谁」；不给就看全局最强耦合")
    # 默认上限控制展示量，统计口径仍由命令输出。
    #   —— 每榜 ≤30 条，控制单次输出体积，避免撑爆 agent 上下文 ✓
    cc.add_argument("--top", type=int, default=30)
    # ★ 400 的依据（2026-09-27 补）：git log 回看深度。实测本仓库仅 81 次提交，
    #   取 400 是为后续增长留余量；实测该深度下 git 调用耗时 < 200ms ⇒ 成本可忽略 ✓
    cc.add_argument("--commits", type=int, default=400, help="最多回看多少次提交")
    # ★ 0.02 的依据（2026-09-27 补，**外部来源**）：
    #   Zimmermann / Weißgerber / Diehl / Zeller, "Mining Version Histories to Guide
    #   Software Changes", IEEE TSE 2005（ROSE 工具）建议 support ≈ 0.02~0.05，
    #   本工具取其**下界** 0.02（即一对文件至少出现在 2% 的提交里），
    #   理由：小仓库提交少，取上界会几乎筛空 ✓
    cc.add_argument("--min-support", type=float, default=0.02,
                    help="support 下限（默认 0.02，即出现在 ≥2%% 的提交里；"
                         "依据 Zimmermann et al., IEEE TSE 2005）")
    cc.add_argument("--min-lift", type=float, default=2.0,
                    help="lift 下限（默认 2.0 = 比随机高 2 倍，Zimmermann 的建议值）")

    return ap


def _argument_contract(action):
    positional = not bool(action.option_strings)
    action_type = type(action).__name__
    value_type = getattr(action.type, "__name__", None) if action.type else None
    if action_type == "_StoreTrueAction" or action_type == "_StoreFalseAction":
        value_type = "boolean"
    default = action.default
    if not isinstance(default, (str, int, float, bool, type(None), list, dict)):
        default = None
    nargs = action.nargs
    return {"dest": action.dest,
            "kind": "positional" if positional else "option",
            "flags": list(action.option_strings),
            "required": (bool(action.required) if not positional else nargs not in ("?", "*")),
            "type": value_type or "string",
            "action": action_type,
            "nargs": nargs,
            "choices": list(action.choices) if action.choices is not None else None,
            "default": default,
            "help": action.help}


def _command_contract(parser):
    options = {}
    positionals = []
    result = {"options": options, "positionals": positionals}
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            result["subcommands"] = {
                name: _command_contract(child) for name, child in sorted(action.choices.items())
            }
            result["subcommand_required"] = bool(action.required)
            continue
        spec = _argument_contract(action)
        if spec["kind"] == "option":
            for flag in spec["flags"]:
                options[flag] = spec
        else:
            positionals.append(spec)
    return result


def cli_contract():
    """Machine-readable argument contract rendered from the parser used by main()."""
    parser = build_parser()
    subparsers = next((a for a in parser._actions
                       if isinstance(a, argparse._SubParsersAction)), None)
    commands = {name: _command_contract(command_parser)
                for name, command_parser in sorted(subparsers.choices.items())} if subparsers else {}
    global_options = {}
    for action in parser._actions:
        if action.option_strings:
            spec = _argument_contract(action)
            for flag in action.option_strings:
                global_options[flag] = spec
    return {"argv_order": "全局选项必须放在子命令前；例如 wsidx --root DIR build",
            "global_options": global_options,
            "commands": commands,
            "failure_output": "argparse 参数错误写 usage 到 stderr，不产生 JSONL；进程退出码为 2"}


def _validate_check_options(ap, args):
    if args.limit < 0:
        ap.error("--limit 必须大于或等于 0")
    if error := case_error(args.task, args.cases, args.case_value):
        ap.error(error)
    if args.task is not None and not args.task.strip():
        ap.error("--task 需要测试关键词")
    if args.depth < 1:
        ap.error("--depth 必须大于或等于 1")
    if args.run == []:
        ap.error("--run 需要指定验证程序")
    if args.junit_report and not args.run:
        ap.error("--junit-report 需要同时提供 --run")
    if not math.isfinite(args.test_timeout) or args.test_timeout <= 0:
        ap.error("--test-timeout 必须为正的有限值")


def main(argv=None, *, parser=None, client=None, cli_actions=True):
    argv = sys.argv[1:] if argv is None else list(argv)
    # Help and schema expose the full command set. Regular queries can use the
    # original parser without importing or constructing the optional panel.
    show_help = not argv or any(arg in ("-h", "--h", "--he", "--hel", "--help") for arg in argv)
    ap = parser
    if ap is None:
        ap = build_parser(include_panel=show_help or "panel" in argv, include_tune=show_help or "tune" in argv,
                          include_project=show_help or "project" in argv)
    style = None
    if os.environ.get("WSIDX_ADAPT") != "off":
        from wsidx_core.presentation import choose, introduction

        style = choose(client)
        if style and show_help and parser is None:
            ap.description = introduction(style)
    try:
        # Keep the parser's public default, but distinguish --root=. from an
        # omitted root without scanning opaque user values for option strings.
        args = ap.parse_args(argv, namespace=argparse.Namespace(root=None))
    except SystemExit as exc:
        if exc.code == 2 and parser is None:
            from wsidx_core.command_hints import explain_error

            explain_error(argv, build_parser)
        raise
    args._presentation = style
    args._cli_transport = cli_actions
    args._cli_prefix = ()
    if args.root is None:
        args.root = os.getcwd()
    elif cli_actions:
        # The MCP adapter already binds the server root and uses structured actions.
        from wsidx_core.filesystem_paths import display_path

        args._cli_prefix = ("--root", display_path(os.path.abspath(args.root)))
    if cli_actions:
        args._cli_prefix += tuple(f"--disable-module={name}" for name in args.disable_module)
    if not args.cmd:
        (ap if show_help else build_parser()).print_help()
        return 0
    if args.cmd in ("context", "find") and args.limit < 0:
        ap.error("--limit 必须大于或等于 0")
    if args.cmd == "search":
        if args.exact and (args.content or args.literal or args.field not in (None, "path", "basename")):
            ap.error("--exact 只支持 path 或 basename")
        if args.literal and (args.field not in (None, "content") or not args.query.strip()):
            ap.error("--literal 仅支持非空正文查询")
        if args.brief and not (args.content or args.literal or args.field == "content"):
            ap.error("search --brief 需要 --content、--literal 或 --field content。跨面板请用 panel ask search 关键词 --content --all --brief")
        if args.limit is None:
            args.limit = 10 if args.brief else 50
        if args.limit < 0:
            ap.error("--limit 必须大于或等于 0")
    if args.cmd == "check":
        _validate_check_options(ap, args)
    # ★ 2026-09-27 加（P3 判据 ④-d 实测暴露）：**结构化错误信封**
    #   实测：把 registry.json 写成非法 JSON 后，`index list` 以**未捕获异常**退出 1
    #   —— 而本工具的退出码契约只有 0/2/3，**1 是契约外的** ✗✓
    #   ⇒ 任何未预期异常都必须转成**有定义的**信封 + 退出码 4，
    #     且必须写明"这不是「没有数据」"，防止调用方把崩溃当成「不存在」✓
    #   ★ 这正是我引用 okf 时说的「structured error envelopes」，此前只做了 JSONL 输出、
    #     漏了错误信封 ⇒ 补上 ✓
    try:
        if os.name == "nt":
            from wsidx_core.filesystem_paths import workspace_path

            args.root = workspace_path(args.root)
        if args.cmd == "project":
            return _optional_commands("project").cmd_project(args)
        from wsidx_core.generation_store import index_read_scope

        with index_read_scope():
            if args.cmd == "panel":
                handlers = {name: partial(_run_command, name) for name in (*_COMMAND_MODULES, "schema")}
                return _optional_commands("panel").cmd_panel(args, ap, handlers)
            if args.cmd == "tune":
                return _optional_commands("tune").cmd_tune(args)
            return _run_command(args.cmd, args)
    except Exception as exc:
        from wsidx_core.report import emit

        emit({"rec": "error", "cmd": args.cmd, "ok": False,
              "kind": type(exc).__name__, "message": str(exc)[:300],
              "exit_code": 4,
              "hint": "★ 这是【未预期的内部错误】，**不是**「没有数据」✗✓ "
                      "⇒ 禁止把本结果当成「不存在」；请检查环境（如索引文件损坏）后重试"})
        return 4


if __name__ == "__main__":
    sys.exit(main())
