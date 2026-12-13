# 客户端提示与模型实测

**模型配置改变的是下一步怎么提示。** 同一份代码、索引和查询条件下，调用方可以要求更多示例，或者给每个可见的测试候选加一条回看源码的请求。模型没有参与建库，切换提示无需重建。默认 `guided`，映射功能需要显式启用。

[五轮实验与模型清单](#五轮接手实验) · [CLI 示例](#cli) · [MCP 示例](#mcp) · [映射文件](../addons/client_profiles/profiles.example.json)

## 选择一种提示方式

| WSIDX_ADAPT | 行为 |
|---|---|
| `off` | 通用帮助和查询建议 |
| `guided` 或未设置 | 帮助先指向跨面板搜索，提示如何继续查测试和按行核对 |
| `evidence` | 帮助先给出按路径选测的命令。遇到合适的 Python 测试命中，在下一步选测建议里带上 `--cases` 或 `cases=true` |
| `auto` | 用调用方提供的模型和档位精确匹配 `WSIDX_PROFILES`。未知组合或配置无效时保留通用行为 |
| `coach` | 提醒保留子命令，区分示例开关与具体输入。若把 Python 文件名当正文查，另提示顶层行查询 |
| `verify` | 为简报里每个可见的测试候选提供自己的 `review_line`，由调用者选择要核对的源码行 |

### 拆装与偏好

选测时先对照 `task_tests` 里的函数和片段，再使用所选条目上的 `review_line`。例如第一个测试检查空值、第二个检查正常值时，可以直接打开第二个。精确输入有可确认的匹配时，优先打开首个匹配所用的断言。其他情况下行号可能指向调用、函数定义或断言。CLI 返回参数数组，MCP 返回 `workspace_workflow` 参数对象。打开时读取当前源码。提供入口本身不会多读文件。多项候选会增加 `verify` 的回包长度，默认 `guided` 没有这项开销。

`addons/client_profiles/` 单独承载模型映射及 `coach`、`verify`。不复制这个目录即可拆下。重启 CLI 或 MCP 后，相关模式回退到 `guided`，无需更新索引。原有的 `guided`、`evidence`、`off`、参数纠错和静态分析由核心提供。默认不加载模型映射。

[示例映射](../addons/client_profiles/profiles.example.json)只提供 5 个标识的 11 个映射项，包括一个用于演示的 ultra 档。它们可以替换成自己的模型名和档位。若要使用，在启动进程前将文件的 JSON 文本设为 `WSIDX_PROFILES`，同时指定 `WSIDX_ADAPT=auto`。档位允许独立配置。示例没有预设某一档更可靠。未配置映射时，也可以显式选 `WSIDX_ADAPT=coach` 或 `verify`。可选模块不执行建议，不读取历史会话，也不改变已查到的事实。

MCP 的 `wsidx.dev/client` 对象还接受 `reasoning_effort` 作为 `effort` 的别名。在 `auto` 模式，如果宿主确实知道某次需要更多指引，可只传 `{"preference":"coach"}`，这次请求优先采用明确偏好。后续调用重新选择。没有身份信息时无需推断模型。

## CLI

下面用一条进程级命令示范。示例映射只用于试验，按实测结果自行设定。停用时不设置这些变量即可。

```python
import json, os, subprocess, sys

prefs = {"gpt-6.2-sol": {"low": "guided", "high": "evidence"}}
env = dict(os.environ, WSIDX_ADAPT="auto", WSIDX_PROFILES=json.dumps(prefs),
           WSIDX_MODEL="gpt-6.2-sol", WSIDX_REASONING_EFFORT="low")
subprocess.run([sys.executable, "wsidx.py", "--help"], env=env, check=True)
```

## MCP

把 `WSIDX_ADAPT` 和 `WSIDX_PROFILES` 传给 MCP 服务进程。专用服务可以再显式固定模型和档位。多模型共用的服务建议只传前两个变量，由客户端在每次 `tools/call` 的 `_meta` 中提供以下自定义字段。该字段不属于业务工具参数。

```json
{"wsidx.dev/client": {"model": "gpt-6.2-sol", "effort": "low"}}
```

一次完整的调用方示例使用 [Codex App Server](https://developers.openai.com/codex/app-server/) 的 `mcpServer/tool/call`。调用方维护当前线程生效的模型与档位，包括新一轮覆盖的设置。仅在能够确认时提供。下例的 `active` 由调用方提供，初值可来自 `thread/start` 回复的 `model` 和 `reasoningEffort`。

```python
def literal_call(thread_id, active, text):
    params = {"threadId": thread_id, "server": "wsidx", "tool": "workspace_workflow",
              "arguments": {"search": "literal", "query": text, "limit": 20}}
    if active.get("model") and active.get("reasoningEffort"):
        params["_meta"] = {"wsidx.dev/client": {"model": active["model"],
                                               "effort": active["reasoningEffort"]}}
    return {"method": "mcpServer/tool/call", "params": params}
```

自定义身份仅供展示参考。提供了该字段时优先使用整组值，字段残缺不会与进程身份拼接。每个请求单独决策。没有自定义字段时才使用进程环境。客户端不一定自动传送模型或档位，不能从线程号推断。wsidx 不读取 Codex 聊天记录、认证数据或全局配置，不保存模型偏好历史。修改 MCP 启动环境后需重启对应的试验连接。

## 五轮接手实验

2026-12-12 至 13，独立测试在五个开发候选上共留下 **240 份有效会话记录**，覆盖 9 个模型标识，low 和 high 各 120 份。这里统计 Codex 会话里的模型标识。普通 ChatGPT 聊天窗口能否调用本地工具，取决于客户端接入方式。其他提供方也可以传入自定义标识并配置映射，本轮没有对它们做实测。

下表把同一会话内的多张工单计作一份。追加实验单独开会话，包括 16 份固定材料试读和 12 份只交首答的冷启动纠错。合计数不含调试、失败替换、模拟身份调用、离线重放或常规软件回归。不同批次会换项目、版本和任务，不能把 240 当成同一版的 240 次完整开发任务。

| 本地候选 | 项目 | 主组 | 追加 | 观察重点 |
|---|---|---:|---:|---|
| [3a268aa](https://github.com/SylvanasMj/wsidx/commit/3a268aa3462ce2f25888e762f376667ee03baf0c) | python-dotenv | 18 | 6 | 第一次接手、交接说明与实际操作 |
| [b3c09d1](https://github.com/SylvanasMj/wsidx/commit/b3c09d100593c01ae7f54b0d648a297085550adf) | Jinja | 54 | 16 | 三种提示及固定材料复查 |
| [da74452](https://github.com/SylvanasMj/wsidx/commit/da74452e26d0db64b140ef2849b727a9e3eedfb3) | packaging，另用 Jinja 追测 | 54 | 8 | 是否看见用法、是否主动用行查询 |
| [90c1ca2](https://github.com/SylvanasMj/wsidx/commit/90c1ca2b4a6ba3cc96044f481c903254a7876789) | Requests 2.32.5 | 32 | 16 | 纠错、复核入口和任务的相关性 |
| [1c6f247](https://github.com/SylvanasMj/wsidx/commit/1c6f247c5ea2095d1280409135a300eb5ac86b1f) | iniconfig 2.3.1 | 24 | 12 | 真实操作、首答纠错与实际执行结果 |

### 每个模型测了多少次

每列合并 low 和 high 两档，同一格中各占一半。标识按实验环境记录，不能据此推断其他平台的模型名称、可用性或默认档位。

| 模型标识 | 3a268aa | b3c09d1 | da74452 | 90c1ca2 | 1c6f247 | 合计 |
|---|---:|---:|---:|---:|---:|---:|
| `gpt-6.3-astra` | 4 | 6 | 8 | 12 | 8 | 38 |
| `gpt-6.2-astra` | 2 | 6 | 6 | 0 | 2 | 16 |
| `gpt-6.2-sol` | 4 | 10 | 6 | 12 | 2 | 34 |
| `gpt-6.1-terra` | 2 | 6 | 6 | 0 | 2 | 16 |
| `gpt-6.1-sol` | 2 | 6 | 6 | 0 | 2 | 16 |
| `gpt-6-astra` | 2 | 6 | 6 | 0 | 2 | 16 |
| `gpt-6-sol` | 2 | 10 | 8 | 0 | 2 | 22 |
| `gpt-6-luna` | 4 | 10 | 8 | 12 | 8 | 42 |
| `gpt-5.6-luna` | 2 | 10 | 8 | 12 | 8 | 40 |
| **合计** | **24** | **70** | **62** | **48** | **36** | **240** |

按批次和编号去重。其中 138 份还可使用归档的线程和轮次标识复核，包含 packaging 主组、Requests 全组和 iniconfig 全组。使用核对后的实际档位，避免把计划分组当成实际运行值。这里只公开汇总，未发布会话标识、个人路径或原始对话。

更早在 [54f1ec6](https://github.com/SylvanasMj/wsidx/commit/54f1ec602c078799c7714bc3da34426b4c19e89e) 上还有一次 Click 8.2.1 验证。GPT-6.2 Sol、6.1 Terra、5.6 Luna 分别使用 medium 和 high，共 6 个配置，每个配置做 2 道选测工单。先锁定测试再注入 3 种故障。六组都选到了能发现各故障的测试，其中五组实际采纳了第一跳提示。任务与计数单位不同，单列在上述五轮之外。

### 什么提示真正改变了操作

**纠错末行。** 在 iniconfig 的一张新工单中，接手者要修正漏写 `panel` 的选测命令，还要保留字符串开头的两个空格。选择 3 个模型、各 low 和 high 两档，每个组合分别开两个新会话。唯一改变的是报错末尾是否展示 wsidx 自带的建议。先取首条改写，再原样执行其参数。展示建议的 6 份全部命中，遮掉的 6 份都只删了 `ask`，执行退出码为 5。这是单题的首答表现。通用纠错保留在核心中，未配置模型也能使用。

**多给提示的代价。** Requests 主试验的 A 题每个模型每种提示各 4 份。下表只统计实际送达 wsidx、rg 和文件读取工具的操作，排除外层封装拒绝的尝试。

| 模型 | guided 操作 | coach 操作 | guided 答对 | coach 答对 |
|---|---:|---:|---:|---:|
| GPT-5.6 Luna | 29 | 11 | 2/4 | 4/4 |
| GPT-6 Luna | 32 | 35 | 4/4 | 3/4 |
| GPT-6.2 Sol | 6 | 7 | 4/4 | 4/4 |
| GPT-6.3 Astra | 6 | 5 | 4/4 | 4/4 |
| 合计 | 73 | 58 | 14/16 | 15/16 |

总操作量下降主要来自一个模型。另一种模型操作变多，还少答对一份。iniconfig 主组 18 份中，low 与 high 各 9 份，各答对 27/27 个小题，两边各调用 wsidx 25 次。另 6 份换提示复测加入后，24 份共 72 个小题，完整交付 71 个。每格样本很少，没有据此固定“高档更好”或某型号必须用某种风格的策略。

**给维护者的建议。** 先保留默认模式。若日志显示经常漏写命令，再比较 `coach`。若习惯先看候选再核对断言，再试 `verify`。在自己的仓库固定工单、模型和档位，同时核对答对率、实际工具请求、额外回包长度与总耗时。少调几次工具并不能直接换算成节省多少 token 或费用。
