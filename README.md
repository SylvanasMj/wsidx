# wsidx · 结构体索引

**给 AI 编程助手用的本地工作区索引。** 接手项目先看入口和文件位置，改动前查谁在引用，需要核对时展开到具体一行。

Local workspace indexing for AI coding assistants. Find entry points, trace references, and retrieve source evidence through a CLI or a read-only MCP server.

**第一次接手已建索引的项目，可以从一份简报开始。** 在 CLI 的 `--root <项目目录>` 后面，按手头的问题选一条命令。

| 想知道什么 | 先查什么 | 需要核对时 |
| --- | --- | --- |
| 接到任务，先从哪里读？ | `context --brief --task "getlist type"` | 先看入口和测试。按需用 `next_queries` 里的参数查文件或搜正文。 |
| 这句业务用语写在哪？ | `panel ask search "业务用语" --content --brief` | 默认查根面板。加 `--all` 查所有面板。命中 Python 测试时，可照 `next_check` 给的参数继续选测。 |
| 手里有一整段原文？ | `panel ask search "def calculate_total" --literal --brief` | 区分大小写。只记得几个词时用 `--content --all-terms`，要求同一文件命中所有词。 |
| 改这段行为先看哪些测试？ | `panel ask check ".:filters.py" --task "groupby case_sensitive" --brief` | 看 `task_tests` 的命中行和相邻断言。`name-only` 仅命中函数名。有 `parameterization` 时加 `--cases` 看参数样例，运行前仍需确认 pytest 能收集该入口。 |
| 只拿到文件和行号？ | `line tests/test_utils.py 132` | 读当前 Python 文件，查看所属类、函数、静态导入线索和候选测试节点。加 `--end-line 140` 看一段原文。 |
| 已知 pytest 的输入值？ | `panel ask check "lib:utils.py" --task canonicalize_version --case-value="100!0.0" --brief` | 用项目自己的面板路径和关键词。查看 `case_lookup` 的输入、静态预期及断言行。动态值可能无法解析。 |
| 谁引用这个文件？ | `panel ask refs "面板ID:相对路径" --brief` | 选中一项，把原简报通过管道传给同一工作区的 `panel expand refs - --item 1`，读取该代保存的证据。 |

通过 MCP 接手时，用 `workspace_overview(panel=".")` 看根面板入口。已知目标可直接用 `find_references(target=".:src/module.py", format="brief")`。需要原文时，将同条路由的 `target`、`generation_id` 和所选 `item` 传给 `expand_evidence`，其中 `generation_id` 对应参数 `generation`。下面的示例演示首次建库到更新后复查。

用 MCP 选测试时可直接调用 `workspace_workflow(search="tests", query="src/pricing.py", task="calculate_total")`。已知字符串输入可加 `case_value`，想看样例可用 `next_cases`。简报中省略的参数表可按 `next_line` 查原文。部分 CLI 拼写错误会给出 `suggestion`，请先核对再重试。更多用法见[选测与范围](docs/usage.md#从关键词查到测试输入)和[可拆卸的客户端偏好](docs/presentation.md)。

## 它能做什么

- **从位置查到证据。** 查入口、配置和测试线索，定位同名文件，或查看引用和两层影响。返回路径、行号和可展开编号，并标出歧义、候选、截断与时效状态。
- **分范围维护项目。** 总面板统一路由，子面板维护各自的目录和索引。查询可以沿指定分支展开，适合只核对和当前改动有关的关系。
- **复用已建好的数据。** JSONL 保留可读的索引产物。SQLite 可以用一个当前库事务化地提交受影响的记录。已知改动路径时可以局部更新，Windows 可选后台监听。
- **用 MCP 接进 AI 工作流。** 同一份索引既可用 CLI 查，也可接入支持 MCP 的客户端。先拿路径，按需补查引用、影响或一处原文。固定文本搜索可调用本机 `rg`。
- **按机器和工作负载调参。** `tune auto` 在同卷样本上实测线程数和批次大小，把最快档与默认串行档复测，只有产物对拍通过的档位参与推荐。额外的 MCP 查询缓存可以随可用内存升降档，默认关闭。

完整功能、适用范围及与五个同类项目的比较见 [项目能力、实测与取舍](docs/project-review.md)。

## 跑一次示例

需要已安装 Python 3.10 或更新版本。Windows 在仓库目录打开 PowerShell，使用随包的 `.\wsidx.cmd`。如果启动器找不到解释器，可将 `WSIDX_PYTHON` 设为已安装的 `python.exe` 完整路径。macOS 和 Linux 将下面各条命令开头的 `.\wsidx.cmd` 换成 `python3 wsidx.py`。

示例里的 `app.py` 调用 `checkout.py`，后者从 `pricing.py` 导入计价函数。

```powershell
.\wsidx.cmd --root examples/checkout project enable --storage sqlite
.\wsidx.cmd --root examples/checkout panel ask refs pricing.py --brief
```

简报会列出 `checkout.py:1` 和展开编号。把简报传给下一条命令，可沿用它的索引代际读取该处原文片段。

```powershell
.\wsidx.cmd --root examples/checkout panel ask refs pricing.py --brief |
    .\wsidx.cmd --root examples/checkout panel expand refs - --item 1 --occurrence 1
```

原文是 `from pricing import apply_tax`。接入 MCP 后，可调用 `workspace_workflow`，用 `{"path":"pricing.py","include":"impact","via":"checkout.py"}` 查这条分支。示例的直接引用是 `checkout.py:1`，第二层是 `app.py:1`。

要试一次维护，在示例目录新建 `quote_preview.py`，写入 `from pricing import apply_tax`。PowerShell 可用下面第一条命令创建文件，遇到同名文件会报错。文件保存后，运行后两条命令更新索引并复查。

```powershell
New-Item -ItemType File -Path examples/checkout/quote_preview.py -Value 'from pricing import apply_tax' -ErrorAction Stop
.\wsidx.cmd --root examples/checkout project update quote_preview.py
.\wsidx.cmd --root examples/checkout panel ask refs pricing.py --brief
```

更新结果的 `audit` 给出实际读取的源码和 SQLite 库路径。复查会同时看到原有的 `checkout.py:1` 和新增的 `quote_preview.py:1`。

## 和传统工具一起用

| 想做的事 | 直接用传统工具 | wsidx 适合的情况 |
| --- | --- | --- |
| 核对一个已知路径或找固定文本 | 文件系统和 [`rg`](https://github.com/BurntSushi/ripgrep) 直接读当前文件，无需预建库。 | MCP 能用统一入口查位置。需要时再补查同名路径、面板归属和引用。 |
| 核对本次到底改了什么 | [`git diff`](https://git-scm.com/docs/git-diff) 查看实际补丁，项目的测试验证行为。 | 用索引找值得检查的下游文件、入口和测试线索，再逐条复核。 |
| 反复查同一工作区里的关系 | `rg` 加脚本可以现场提取证据，任务固定时也可以维护一个更窄的 SQLite 表。 | 复用已经建好的清单和关系，让多次查询、多个子面板和后续更新共用证据。 |

首次建库需要时间和磁盘空间。一轮 Django 实测中，查同一分支的 4 条导入关系，传统工具约 399 ms，已建库的 wsidx MCP 约 40 ms，任务专用 SQLite 约 1 ms。已知道路径和行号时，直接读文件更快。测试条件和建库开销见 [同证据性能对照](docs/benchmarks.md)。

## 安装、接入与调参

- **CLI。** 下载或克隆仓库，用 Python 3.10 或更新版本运行 `wsidx.py`。参数、总面板注册和索引维护见 [使用手册](docs/usage.md)。
- **MCP。** 安装 `addons/mcp/requirements.txt`，把 `addons/mcp/wsidx_mcp.py` 配成客户端的本地 stdio 服务，`--root` 指向工作区。MCP 工具提供只读查询。索引保存在本机，客户端接收被请求的证据。 [MCP 配置](docs/usage.md#可选的只读-mcp-插件)
- **调参。** 使用 `tune auto --workload build` 先试跑再看推荐。确认采用时加 `--apply`，配置按机器、工作区、磁盘卷和 Python 环境匹配。MCP 的 `--query-cache auto` 单独配置，用于调节查询缓存内存。 [本机调参](docs/usage.md#本机调参)

## 验证范围

当前实测集中在 Windows 和 Python 项目。引用结果按文件给出，应结合覆盖和时效状态判断。Office 和 PDF 文字层读取是可选功能。

## 回归测试

```text
python -m unittest discover -s tests -v
```

## 项目贡献

- **SylvanasMj** 发起并维护 wsidx，提出总面板与子面板的设计，决定功能取舍和发布标准。
- **SylvanasMj 的 Codex 伙伴** 编写了 wsidx 的程序代码和自动化测试，也负责调试、性能优化和发布前的回归验证。

## 许可证

wsidx 采用项目专用的源码可见许可。个人和企业均可使用、修改、免费分享，也可以用它提供收费托管、API、部署或维护服务。对外分享改版时，发行名称须保留 **wsidx**，注明原项目、非官方身份和所作修改。收费分发软件副本或将其装进付费软件包，须另获书面授权。[完整许可条款](LICENSE)

例如，你可以按月收取索引服务费，也可以免费分享“wsidx — Rust 扩展版”。把这个扩展版打包成收费下载，需要另行授权。随包的 `pypdf` 与 `typing_extensions` 按各自许可证使用。
