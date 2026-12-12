# 按客户端调整提示（试验功能）

默认提供分步提示。只有显式选择 `auto` 才按调用方提供的模型名和推理档位查表。偏好只影响帮助和后续查询建议，不自行跨面板、不执行测试，也不调整已有候选的顺序、证据等级或警告。

| WSIDX_ADAPT | 行为 |
|---|---|
| `off` | 通用帮助和查询建议 |
| `guided` 或未设置 | 帮助先指向跨面板搜索，提示如何继续查测试和按行核对 |
| `evidence` | 帮助先给出按路径选测的命令。遇到合适的 Python 测试命中，在下一步选测建议里带上 `--cases` 或 `cases=true` |
| `auto` | 用调用方提供的模型和档位精确匹配 `WSIDX_PROFILES`。未知组合或配置无效时保留通用行为 |
| `coach` | 提醒保留子命令，区分示例开关与具体输入。若把 Python 文件名当正文查，另提示顶层行查询 |
| `verify` | 为简报里每个可见的测试候选提供自己的 `review_line`，由调用者选择要核对的源码行 |

### 拆装与偏好

选测时先对照 `task_tests` 里的函数和片段，再使用所选条目上的 `review_line`。例如第一个测试检查空值、第二个检查正常值时，可以直接打开第二个。行号指向候选命中的位置，可能是调用、函数定义或断言。CLI 返回参数数组，MCP 返回 `workspace_workflow` 参数对象。打开时读取当前源码。提供入口本身不会多读文件。多项候选会增加 `verify` 的回包长度，默认 `guided` 没有这项开销。

`addons/client_profiles/` 单独承载模型映射及 `coach`、`verify`。不复制这个目录即可拆下。重启 CLI 或 MCP 后，相关模式回退到 `guided`，无需更新索引。原有的 `guided`、`evidence`、`off`、参数纠错和静态分析由核心提供。默认不加载模型映射。

[示例映射](../addons/client_profiles/profiles.example.json)只用于试验。若要使用，在启动进程前将文件的 JSON 文本设为 `WSIDX_PROFILES`，同时指定 `WSIDX_ADAPT=auto`。档位允许独立配置。示例没有预设某一档更可靠。未配置映射时，也可以显式选 `WSIDX_ADAPT=coach` 或 `verify`。可选模块不执行建议，不读取历史会话，也不改变已查到的事实。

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

需要最小接入时直接选 `guided` 或 `evidence`。人工判断哪种方式更合适时，应把候选命中、关键证据、实际测试结果与主观评分分开。
