"""Isolated candidate/confirmed channels for edges and semantic nodes."""

import io
import json
import os

from wsidx_core.contracts import (CANDIDATES_FILE, INDEX_DIRNAME, NODE_CHANNEL_FILES, NODE_TYPE_DOMAIN)


def load_candidates(root, target, diag=None):
    """★ Lattice 第二期②：读**候选边通道** —— `<root>/.wsidx/candidates.jsonl`

    ★ 设计原则（照抄 GPT 提案，它这条是对的）：
      **AI 只能提「可能相关」，不能宣布「相关」** ✓
    ★ 物理隔离（判据 ②-a）：候选只存在于**独立文件**里，`edges.jsonl` **永不**出现
      `edge_type=="semantic_candidate"` ✓
    ★ 调用方**必须显式**（`--with-candidates`）才走这里；默认不读 ✓
    ★ 读出来的每一行**强制**打上 `source` + `status:"unverified"`，
      **永不**标 verified —— 即便候选文件自己写了 `verified` 也不认 ✓

    ★★ 2026-09-27（Phase 4 第 31 轮）**新增可选 `diag`**（判据 `目标21`）：
      动机：第 30 轮实测发现**畸形行被静默跳过** —— 命令输出里**一句提示都没有** ✗✓
        而这与本项目「**最忌静默消失**」的原则直接冲突（同族：0 命中 / 覆盖率 / 截断都要出声）✗
      ★ 跳过**仍然是对的**（一行坏数据不该毁掉整次查询），**错的是沉默** ⇒ 只补"出声" ✓
      ★ 为什么用**可选 out 参数**而不是改返回值：返回值类型不变 ⇒ **调用点不会因此破** ✗
      ★ 为什么不让调用方再读一遍文件去统计：那是**两次读同一文件**，会引入"两次结果可能不同" ✗
    """
    p = os.path.join(os.path.abspath(root), INDEX_DIRNAME, CANDIDATES_FILE)
    if not os.path.isfile(p):
        return []
    out = []
    seen_lines = 0
    for line in io.open(p, encoding="utf-8-sig"):
        seen_lines += 1
        line = line.strip()
        if not line:
            continue
        try:
            c = json.loads(line)
        except Exception:
            # ★★ 判据 `目标21` D-1：**跳过照旧，但必须记下行号**（不再静默）✗
            if diag is not None:
                diag.setdefault("malformed", []).append(seen_lines)
            continue
        if not isinstance(c, dict) or not isinstance(c.get("to"), str):
            # ★ `to` 缺失/非字符串的行**不可用** ⇒ 单列（不混进 malformed）✗
            if diag is not None:
                diag.setdefault("missing_to", []).append(seen_lines)
            continue
        if c.get("to") != target:
            continue
        out.append({
            "from": c.get("from"), "to": c.get("to"),
            "form": c.get("form") or "semantic_candidate",
            "edge_type": "candidate",
            # ★ 无论候选文件自己声称什么，这里一律降级为"未验证"✗✓
            "verification_state": "candidate",
            # ★ 第三期把候选收进统一枚举 `edge_type: "candidate"`（原为 "semantic_candidate"）——
            #   判据 §1 ①-3 要求 `edge_type` 是一个**统一枚举**；
            #   `form: "semantic_candidate"` 保留了"这是语义候选"这一更细的信息，没丢 ✓
            "status": "unverified",
            "source": CANDIDATES_FILE,
            "confidence": c.get("confidence"),
            "producer": c.get("producer"),
            "note": c.get("note"),
            "line": c.get("line"),
            "snippet": c.get("snippet"),
            # ★★ 2026-09-27 修的**真 bug**（被 `_验收二期.py` 判据 ②-c 抓到）：
            #   主边 schema 里的这几个字段，候选边**根本没有**。
            #   而 `refs` 的行输出用的是 `e["token"]` 这种**下标**（不是 `.get`）
            #   ⇒ 加 `--with-candidates` 立刻 `KeyError: 'token'`
            #   ⇒ 退出码 **4**，**整个结果集被摧毁**（连原本 1 条正常边也看不到了）✗✓
            #   ★ 教训：**新增一类「合法但形状不同」的记录时，必须补齐下游 emit 读的每一个键**；
            #     「中间层给对了」≠「端到端跑得通」—— 必须真跑一次带新数据的查询 ✗
            #   ★ 为什么填 `None` 而不是 0/False：**0 会被误读成「确实没有歧义/确实没有候选」**，
            #     而候选边的这些属性是**未知**，不是"零" ✗✓（不明值必须显式表示未知）
            "token": None, "count": None, "ambiguous": None, "candidates": None,
            "scope_distance": None, "nearest": None, "resolution": None,
            "evidence_class": None, "tie_break": None, "tie_break_is_guess": None,
        })
    if diag is not None:
        diag["lines"] = seen_lines
        diag["returned"] = len(out)
        diag.setdefault("malformed", [])
        diag.setdefault("missing_to", [])
    return out


# ══════════════════════════════════════════════════════════════════════
# ★★ Lattice 第四期 · P4（判据 `验收判据_第四期_目标22.md`）：
#   **节点语义候选通道** —— 给 `concept`/`decision`/`constraint` 一个**机制上的落点**
#
# ★ 起因（第 32 轮 recon 实测，不是推测）：
#   这三个类型**只被声明、从未被产出**（`NODE_TYPE_RULES` 里一条都没有），
#   而 `node --type` 的 choices 里**根本没有它们** ⇒ 协议 P4 写的
#   「必须人工确认或走 candidate 层」**在机制上是空的** ✗✓
#
# ★★ 与边通道（`load_candidates`）**同族的三条硬规矩**，逐条照抄：
#   ① **物理隔离**：候选/确认只存在于**独立文件**里，
#      `manifest.jsonl` / `edges.jsonl` **永不**出现这些行；
#   ② **默认不读**：只有显式 `--with-candidates` / `--with-confirmed` 才读；
#   ③ **不许自称事实**：候选行的 `type` **恒为 None**；文件自己写
#      `type` / `status:"confirmed"` **一律被忽略并降级**（同判据 ②-c）✗
#
# ★★ 边界声明（必须随 `schema` 一起给，同 ⑥-3）：
#   工具**不产生**语义节点，也**不验证**任何一条语义主张 ——
#   它只保证「**主张不会冒充事实**」，**不保证主张是对的**（质量完全取决于写入方）✗✓
# ══════════════════════════════════════════════════════════════════════


# ★ 候选/确认行的 `derive_rule`：★ 刻意与 `NODE_TYPE_RULES` 的**任何一条都不相等**，
#   且**不以它们为子串** —— 判据 N-4 会机械求交集，必须为空 ✗✓
DERIVE_RULE_CANDIDATE = ("★ **非推导**：本行不是由任何确定性规则算出来的，而是**外部 agent/"
                         "人写在候选文件里的主张**；工具只做登记与降级，不做推导 ✗✓")
DERIVE_RULE_CONFIRMED = ("★ **非推导**：本行是**人写在 node_confirmed.jsonl 里的确认**；"
                         "工具**没有验证**它，只原样回显来源 ✗✓")


def load_node_candidates(root, mode="candidate", diag=None):
    """★ Lattice 第四期 · P4：读**节点语义通道**（候选层 或 确认层）✓

    ★ 两个通道**物理隔离**、**默认都不读**：
      · `candidate` ⇒ `<root>/.wsidx/node_candidates.jsonl`（外部 agent/人 提的）
      · `confirmed` ⇒ `<root>/.wsidx/node_confirmed.jsonl`（★ **只有人**该写）
    ★ 为什么**不合并成一个文件**：合并之后，「AI 提的候选」与「人确认的事实」
      在**调用层面**就无法区分了 —— 而本项目的核心区分正是「事实 vs 主张」✗✓

    ★ 每一行**强制降级**（照抄边通道判据 ②-c 的立场 —— 写入方写什么都会被覆盖）：
      · 候选层：`type` **恒 None**，文件的主张只落在 `proposed_type`；
        `status` 恒 `unverified`；`verification_state` 恒 `candidate`；
      · 确认层：`type` 取文件值，但 `status=confirmed` **只表示「文件这么说」**，
        `tool_verified` **恒 false** ⇒ 工具**永不**替人的确认背书 ✗✓
      · 两层都带 `ignored_claims`：把**被覆盖掉的**字段原样留痕（覆盖 ≠ 看不见）✓

    ★ 行号纪律（第 31 轮教训，这次**在出生时就应用**）：
      非法 JSON 行 / 缺 `path` 行 / 类型越域行 —— **跳过照旧**（一行坏数据不该毁掉整次查询），
      但**必须**把行号记进 `diag`（`malformed` / `missing_path` / `bad_type`），
      **不许静默** ✗✓
      ★ 统计口径特意**分开命名**，避免第 31 轮那次「拿读数去比过滤后的行数」的重演：
        `lines`=文件总行数 · `parsed`=读出来的候选行数（**未过滤**）·
        `emitted`=**按目标过滤后**真正进入输出的行数（由 `cmd_node` 填）✗
    """
    if mode not in NODE_CHANNEL_FILES:
        raise ValueError("未知的节点语义通道：%r" % (mode,))
    fn = NODE_CHANNEL_FILES[mode]
    p = os.path.join(os.path.abspath(root), INDEX_DIRNAME, fn)
    if diag is not None:
        diag["file"] = fn
        diag["exists"] = os.path.isfile(p)
    if not os.path.isfile(p):
        return []
    out = []
    seen = 0
    for line in io.open(p, encoding="utf-8-sig"):
        seen += 1
        line = line.strip()
        if not line:
            continue
        try:
            c = json.loads(line)
        except Exception:
            # ★ 判据 N-6：**跳过但要出行号**（第 31 轮的教训）✗
            if diag is not None:
                diag.setdefault("malformed", []).append(seen)
            continue
        if (not isinstance(c, dict)) or (not isinstance(c.get("path"), str)) \
                or (not c["path"].strip()):
            if diag is not None:
                diag.setdefault("missing_path", []).append(seen)
            continue
        path = c["path"].strip().replace("\\", "/")
        # ★ 候选层**只**认 `proposed_type`；文件里写 `type` 无效（判据 N-3）✗
        want = c.get("proposed_type") if mode == "candidate" else c.get("type")
        bad = None
        if want is not None and want not in NODE_TYPE_DOMAIN:
            bad = ("★ 文件里写的类型 %r **不在允许域**内（域 = %s，共 %d 个）⇒ "
                   "本行**不采用**它（降级为 None）。★ **不静默**：行号已随 meta 报出 ✗✓"
                   % (want, "/".join(NODE_TYPE_DOMAIN), len(NODE_TYPE_DOMAIN)))
            if diag is not None:
                diag.setdefault("bad_type", []).append(seen)
            want = None
        if mode == "candidate":
            t, pt, pt_reason = None, want, bad
            status, vstate, rule = "unverified", "candidate", DERIVE_RULE_CANDIDATE
            ignored_keys = ("type", "status", "verification_state", "tool_verified")
        else:
            t, pt, pt_reason = want, None, None
            status, vstate, rule = "confirmed", "human-claim", DERIVE_RULE_CONFIRMED
            ignored_keys = ("status", "verification_state", "tool_verified")
        out.append({
            "path": path,
            # ★★ 候选层 `type` 恒 None —— 「事实」与「主张」在**字段层面**就分得开 ✗
            "type": t,
            "proposed_type": pt,
            "proposed_type_reason": pt_reason,
            "status": status,
            "verification_state": vstate,
            "channel": fn,
            "source": fn,
            "derive_rule": rule,
            "tool_verified": False,
            "tool_verified_reason": ("★ 工具**无从**验证这条语义主张（判定它要读懂句子 ⇒ "
                                     "确定性做不到，见判据 ③-4）⇒ 恒 false，**永不**标 true ✗✓"),
            "ignored_claims": {k: c.get(k) for k in ignored_keys if k in c},
            "src_line": c.get("line"),
            "producer": c.get("producer"),
            "confidence": c.get("confidence"),
            "note": c.get("note"),
            "confirmed_by": (c.get("confirmed_by") if mode == "confirmed" else None),
            "confirmed_at": (c.get("confirmed_at") if mode == "confirmed" else None),
        })
    if diag is not None:
        diag["lines"] = seen
        diag["parsed"] = len(out)
        diag["malformed"] = sorted(diag.get("malformed") or [])
        diag["missing_path"] = sorted(diag.get("missing_path") or [])
        diag["bad_type"] = sorted(diag.get("bad_type") or [])
        diag["means"] = ("★ `malformed` / `missing_path` / `bad_type` 里的行**被跳过或降级**了"
                         "（一行坏数据不该毁掉整次查询），但**跳过 ≠ 不存在**："
                         "这些行没有参与本次结果 ✗✓。"
                         "★ `parsed` 是**读出来的**候选行数（未过滤），"
                         "`emitted` 是**按目标过滤后**进入输出的行数 —— "
                         "两个数**不是一回事**，不要拿一个去核另一个 ✗")
    return out
