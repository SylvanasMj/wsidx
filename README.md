# wsidx · 结构体索引

**给 AI 编程助手用的本地工作区索引。** 准备改一个文件，先查谁依赖它、哪些测试值得先跑，再打开支撑判断的那一行。

Local workspace indexing for coding agents. Trace file dependencies, select candidate tests, and inspect source evidence through a CLI or a read-only MCP server.

[下载正式版](https://github.com/SylvanasMj/wsidx/releases/latest) · [快速试用](#快速试用) · [功能与限制](docs/project-review.md) · [接入 MCP](docs/usage.md#可选的只读-mcp-插件) · [性能与复跑](docs/benchmarks.md) · [模型实测](docs/presentation.md#五轮接手实验) · [许可](LICENSE)

## 一个改动，三个问题

假设要改计价函数 `apply_tax`。在[随包示例](examples/checkout)里，`app.py` 调用结账逻辑，`checkout.py` 再导入计价函数。

| 接手者的问题 | wsidx 能交付的证据 |
|---|---|
| 改 `pricing.py` 会牵连谁？ | 直接导入在 `checkout.py:1`。指定沿它继续查，第二跳是 `app.py:1`。 |
| 这条关系从哪来？ | 简报只给位置和编号。按编号展开当时保存的 `from pricing import apply_tax`，也可另读当前源码。 |
| 刚补了一条测试，下次能找到吗？ | 上报新增路径后，引用清单出现新文件。按函数名查测试，可回到具体的调用和断言。 |

**适合长期维护、反复接手或经常跨目录追引用的项目。** 已经知道文件和行号，直接打开更快。只找一段固定文字，先用 [rg](https://github.com/BurntSushi/ripgrep)。要检查运行时行为，仍要执行项目自己的测试。

## 快速试用

下载或克隆仓库，安装 Python 3.10 或更新版本。基础 CLI 可直接运行。下面在仓库目录用 Windows PowerShell 操作。若启动器找不到解释器，可把 `WSIDX_PYTHON` 设为实际的 `python.exe` 路径。macOS、Linux 可将 `.\wsidx.cmd` 换成 `python3 wsidx.py`，新增文件时用自己的编辑器。

**1. 建库并查引用。** 示例使用 SQLite，在 `examples/checkout/.wsidx/` 保存当前索引。

```powershell
.\wsidx.cmd --root examples/checkout project enable --storage sqlite
.\wsidx.cmd --root examples/checkout panel ask refs .:pricing.py --brief
```

`.` 代表根面板。首次查到 `checkout.py:1`。只想确认位置时，到这里就够了。

**2. 要看原文时再展开。** 管道会带上简报里的索引版本和条目编号。若索引已更新，先重查，避免用昨天的编号打开今天的另一条结果。

```powershell
.\wsidx.cmd --root examples/checkout panel ask refs .:pricing.py --brief |
    .\wsidx.cmd --root examples/checkout panel expand refs - --item 1 --occurrence 1
```

**3. 新增一条测试，再查一次。** 以下操作只在示例里新建 `test_pricing.py`，若已有同名文件请跳过创建步骤。

```powershell
$test = @'
from pricing import apply_tax

def test_tax():
    assert apply_tax(1200, 500) == 1260
'@
New-Item -ItemType File -Path examples/checkout/test_pricing.py -Value $test -ErrorAction Stop | Out-Null
.\wsidx.cmd --root examples/checkout project update test_pricing.py
.\wsidx.cmd --root examples/checkout panel ask refs .:pricing.py --brief
.\wsidx.cmd --root examples/checkout panel ask check .:pricing.py --task apply_tax --brief
```

本例的 `audit.source_reads` 只列出 `test_pricing.py`。原来的引用还在，新增引用在第 1 行，测试候选 `test_tax` 的断言在第 4 行。选测命令只提供线索。安装 pytest 后，可在示例目录执行 `python -m pytest -q` 验证。

## 让助手接手真实项目

在目标项目上建立索引，或复用已有索引。CLI 在启动器后加 `--root <项目目录>`，再按任务选命令。第一次接手建议先用简报。

| 任务 | CLI 命令片段 |
|---|---|
| 先看入口、配置、测试和下一步建议 | `context --brief --task "set_key"` |
| 从业务词查正文，覆盖所有已登记面板 | `panel ask search "set_key" --content --all --brief` |
| 只匹配给定原文 | `panel ask search "def set_key" --literal --brief` |
| 沿指定文件查引用 | `panel ask refs .:src/config.py --brief` |
| 查第一批测试和参数样例 | `panel ask check .:src/config.py --task set_key --cases --brief` |
| 已知 pytest 输入，找它对应的断言 | `panel ask check lib:utils.py --task canonicalize_version --case-value="100!0.0" --brief` |
| 按行查看当前 Python 源码和所属函数 | `line tests/test_utils.py 132 --end-line 140` |

将路径、关键词和 `lib` 等面板名替换为项目实际值。Python 的静态导入证据最完整。跨面板同名匹配和测试推荐可能只是候选。先确认目标、面板范围、覆盖、截断和时效，再解释零结果。

### 通过 MCP 调用

安装 [MCP 依赖并配置本地 stdio 服务](docs/usage.md#可选的只读-mcp-插件)。服务提供 6 个只读工具，客户端若设置了工具允许列表，需要显式允许希望使用的工具。把服务的 `--root` 指向上面的 `examples/checkout`，向 `workspace_workflow` 提交以下参数即可复核两跳关系。

```json
{"path":".:pricing.py","include":"impact","via":"checkout.py"}
```

显式写出根面板可直接指定目标。只给裸文件名时，工具可能先要求选定路径。查测试可用 `{"search":"tests","path":".:pricing.py","task":"apply_tax"}`。第一跳给出的 `next_checks` 和后续分页请求应送回同一服务。索引留在本机，查询返回的证据会进入所用客户端。

## 哪些能力值得长期保留

- **总面板统一查询，子面板独立维护。** 源码、测试、文档可以分开建库和更新。CLI 和 MCP 都能按范围查，跨面板候选标明来源。[面板示例](docs/usage.md#总面板和子面板)
- **改动沿有证据的关系传播。** 已知路径可局部更新，Windows 可选后台监听。在可静态确认的 Python 样例里，只重读改过的函数文件，就能用之前记录的调用参数指出谁少传了一个参数。[改签名实测](docs/project-review.md#一次改动如何沿依赖传播)
- **让机器实测再选档。** `tune auto` 比较并发读取与批次，先核对索引产物，再给推荐。MCP 额外查询缓存可另选 `--query-cache auto`，按可用内存升降档。[^machine]
- **按模型与思考档位调整提示。** 默认提供分步建议。可选模块通过调用方传入的模型名和档位匹配偏好，例如多给一条纠错指引，或为每项候选提供回看断言的入口。五轮测试共 240 份有效记录，覆盖 9 个 GPT 模型标识。[^models]
- **按需要拆装。** CLI 可独立使用。MCP、客户端偏好、PDF 文字层读取和调参等组件可按需部署。普通文本、Office、PDF 和不同编程语言的分析深度有区别。[全部模块、22 个 CLI 命令与同类工具比较](docs/project-review.md)

## 速度、磁盘和限制

在 Django 6.0.4 的 6,995 个文件上，wsidx 两次初建约 **70–71 秒**，SQLite 库约 **115 MiB**。若业务只反复查少数固定字段，任务专用表更省，实测初建约 26–27 秒，占 2.68 MiB。wsidx 额外维护文件指纹、其他类型的引用、覆盖状态和后续更新所需记录。

| 交付相同的事实 | 直接工具 | 专用 SQLite | wsidx MCP |
|---|---:|---:|---:|
| 两个同名文件的路径 | 69.96 ms | 0.144 ms | 21.30 ms |
| 指定分支的 4 条导入关系 | 170.39 ms | 0.184 ms | 37.15 ms |
| 已知文件和行号的一行原文 | 0.293 ms | 0.108 ms | 17.33 ms |

数值为 Windows 本机预热后 18 次查询的中位数。关系查询的直接工具为按目录预筛的 rg 加 Python AST。专用表复用进程内连接，wsidx 包含本地 MCP 通信。新增一份只有一行导入的文件，手动更新约 1.16 秒。单次查询的优势不能直接换算成完整 AI 任务的时间或 token 收益。[测试方法、原始数据和复跑脚本](docs/benchmarks.md)

清单能记录文件存在，正文仍可能因编码、二进制内容、大小上限或缺少读取模块而不可用。动态加载和多语言符号级调用关系也需另行确认。手动模式下未上报的新增文件可能暂时查不到。[如何判断覆盖与时效](docs/usage.md#项目级局部更新)

## 版本与验证

[正式版 2026.12.13](https://github.com/SylvanasMj/wsidx/releases/tag/2026.12.13) 的公开下载包在 Windows、Python 3.14.8 下通过 289/289 项回归。Python 3.10.11 和 3.12.16 各通过 286 项并跳过 3 项可选 MCP 测试。运行同一套用例可用 `python -m unittest discover -s tests -v`。从 2026.12.03 升级请先看[旧索引维护步骤](docs/usage.md#从旧版本升级)。

## 项目贡献

- **SylvanasMj** 发起并维护 wsidx，提出总面板与子面板的设计，决定功能取舍和发布标准。
- **SylvanasMj 的 Codex 伙伴** 编写了 wsidx 的程序代码和自动化测试，也负责调试、性能优化和发布前的回归验证。

## 许可证

wsidx 采用项目专用的源码可见许可。个人和企业均可使用、修改、免费分享，也可以用它提供收费托管、API、部署或维护服务。对外分享改版时，发行名称须保留 **wsidx**，注明原项目、非官方身份和所作修改。收费分发软件副本或将其装进付费软件包，须另获书面授权。[完整许可条款](LICENSE)

例如，你可以按月收取索引服务费，也可以免费分享“wsidx — Rust 扩展版”。把这个扩展版打包成收费下载，需要另行授权。随包的 `pypdf` 与 `typing_extensions` 按各自许可证使用。

[^machine]: 正式版在 1,024 份合成文件上测了 45 次，默认 3.072 秒，推荐档 1.927 秒，构建耗时少 37.3%。校准本身约 133 秒，默认不保存，显式加 `--apply` 才采用。结果随机器和任务变化。[本机调参实测](docs/benchmarks.md#本机调参)
[^models]: 五个候选版本的 Codex 会话，low、high 各 120 份，包括固定材料试读和单题纠错。示例只预填 5 个模型标识，用户可自行映射。wsidx 不会从聊天记录猜测模型。其他厂牌本轮未测。[逐型号次数、实验结果与局限](docs/presentation.md#五轮接手实验)
