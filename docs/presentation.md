# 按客户端调整提示（试验功能）

默认提供分步提示。只有显式选择 `auto` 才按调用方提供的模型名和推理档位查表。偏好只影响帮助和后续查询建议，不自行跨面板、不执行测试，也不调整已有候选的顺序、证据等级或警告。

| WSIDX_ADAPT | 行为 |
|---|---|
| `off` | 通用帮助和查询建议 |
| `guided` 或未设置 | 帮助先指向跨面板搜索，提示如何继续查测试和按行核对 |
| `evidence` | 帮助先给出按路径选测的命令。遇到合适的 Python 测试命中，在下一步选测建议里带上 `--cases` 或 `cases=true` |
| `auto` | 用调用方提供的模型和档位精确匹配 `WSIDX_PROFILES`。未知组合或配置无效时保留通用行为 |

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
