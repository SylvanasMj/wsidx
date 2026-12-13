# wsidx 的功能、模块与取舍

[2026.12.13 正式版](https://github.com/SylvanasMj/wsidx/releases/tag/2026.12.13) · [同证据实测](benchmarks.md) · [用户手册](usage.md) · [模型与提示实验](presentation.md)

接手陌生仓库，最容易搞错的两件事是**查错范围**和**把候选当成已经验证的事实**。wsidx 给文件关系和测试线索带上来源、行号和范围，让下一个人或 AI 可以接着核对。

## 一次改动如何沿依赖传播

假设 `b.py` 调用 `a.py` 中的 `value(1)`，`c.py` 再调用 `b.py` 中的包装函数。把 `value(x)` 改为 `value(x, y)`，以前存下的调用参数就有用了。

| 事件 | 实际重读的源码 | 检查结果 |
|---|---|---|
| 上报 `a.py` | `a.py` | 用已记录的实参检查新声明，标记 `b.py` 的调用为 `needs-change` |
| 把调用改成 `value(1, 2)` 并上报 `b.py` | `b.py` | 再检查 `c.py` 对包装函数的调用，形状仍为 `compatible` |

[这个回归样例](../tests/test_project_updates.py)还把增量结果与从头建库的清单、关系和外部锚点逐项比较。只读一个源文件，仍要访问库内记录、核验基线、计算关系和提交事务。文件改名、包入口变动、同名候选增加都可能让其他源文件需要重读。

`compatible` 只说明记录到的调用参数能与声明绑定。分析只覆盖能静态识别的部分 Python 导入与函数声明。数据含义变化、装饰器、动态替换、运行时加载等情况要靠源码和实际测试核验。[参数检查实现](../wsidx_core/python_impact.py)

## 按任务找模块

完整版有 **22 个顶层 CLI 命令**。在安装目录运行 `python wsidx.py schema` 可检查当前安装的命令和分析模块。用 `--help` 查看各命令的选项。

| 任务 | CLI 入口 | 主要输出和边界 |
|---|---|---|
| 首次接手 | `context`、`focus` | 入口、项目声明、测试和任务相关文件。名称和文本线索仍需确认。 |
| 查位置和源码 | `find`、`search`、`line` | 路径、摘要、正文位置。已知行号时可直接读当前 Python 文件，不要求先建库。 |
| 看一个文件 | `show`、`node`、`why` | 查看文件记录、节点或索引依据。按需下钻。 |
| 查下游 | `refs`、`chain`、`impact` | 入边、链路和分层影响。短链展示不承诺穷举所有路径。 |
| 选择和执行验证 | `check` | 检查目标和相关文件，可按任务词或 pytest 字符串输入找候选。只有显式 `--run` 才启动用户指定的外部验证程序。 |
| 分目录协作 | `panel`、`index` | `panel` 按登记目录路由、维护和展开证据。`index` 提供跨空间登记表及合并引用查询。 |
| 建库和更新 | `build`、`ensure`、`project` | 初始构建、检查是否需要维护、按路径更新或监听。手动模式下新文件要上报。 |
| 评估状态 | `stats`、`stale`、`schema` | 统计、全范围核对、接口与模块说明。平时查询用有限抽查。 |
| 补看 Git 历史 | `cochange` | 哪些文件常在相同提交里变化。共同修改无法证明真实依赖。 |
| 按机器调参 | `tune` | 比较并发读取线程与批次，给出经过产物比对的推荐。只在明确要求时保存。 |

## 总面板与子面板

一个面板可以是库、应用、测试目录或文档区。给源码和测试分别注册面板、声明测试依赖源码后，总面板能把请求发到相应范围。每个子面板自行维护自己的索引，父面板不重复收录划出去的子目录。子面板可以各自选用不同存储。

```mermaid
flowchart LR
    user["CLI 或只读 MCP"] --> main["总面板"]
    main --> lib["源码面板"]
    main --> qa["测试面板"]
    lib --> a["本地 SQLite"]
    qa --> b["本地 JSONL"]
    qa -. "声明依赖" .-> lib
```

- **问到了哪一步？** 直接引用可查回来源行。指定 `via` 的第二跳要求确认第一跳为 Python 静态导入。第一跳没确认、分支文件没找到、第一跳成立但没有第二跳，含义不同。跨面板结果单独标记为候选。
- **证据属于哪一次建库？** 简报里的编号绑定目标和索引代际。用 `expand_evidence` 读取索引保存的片段，用 `line` 查看当前源码。SQLite 更新后旧编号失效，应重新查简报。JSONL 可以回看仍保留且范围有效的旧代际。
- **为什么可能查不到？** 先看目标是否定位，再看 `partial`、`truncated`、面板范围和 `baseline_integrity`。文件进入清单不保证正文读取成功。抽查没发现变化也不能保证新增文件已被发现。

## 哪些组件可以取舍

| 组件 | 默认行为或开关 | 使用成本 |
|---|---|---|
| [内容读取](../wsidx_core/content_readers.py) | 普通文本和代码按范围读取。可用全局 `--disable-module office`、`pdf` 或 `python-imports` 分别停用分析模块。 | 文件大小、编码、忽略规则和依赖可影响可读范围。二进制文件通常只记文件信息。 |
| Office 与 PDF | 可选提取 `.docx`、`.xlsx`、`.pptx` 及 PDF 的文字层。PDF 依赖随 `addons/pdf/` 提供。 | 没有扫描件 OCR。表格、版面和图形未必能完整还原。 |
| [Python 分析](../wsidx_core/python_imports.py) | 静态导入、部分字面量动态导入、包入口及子模块候选。 | JS/TS 相对路径和其他文本关系也能提供线索。不能据此保证多语言的符号解析或没有运行时依赖。 |
| [存储](../wsidx_core/generation_store.py) | 首次启用项目默认 JSONL，可显式选择 SQLite。 | JSONL 易于逐行检查，保留历史占磁盘。SQLite 在当前库内事务更新，需保留数据库和写入所需空间。 |
| [Windows 监听](../wsidx_core/commands/project.py) | 默认手动上报。需要时显式开启后台维护，合并文件通知；启动或通知丢失时核验范围。 | 消耗后台资源。编辑后的结果需要等更新提交。 |
| [硬件调参](../wsidx_core/commands/tune.py) | 运行 `tune auto` 后按机器和工作负载推荐。 | 需要额外校准时间和同卷临时空间。[实测与配置](benchmarks.md#本机调参) |
| [MCP](../addons/mcp/wsidx_mcp.py) | 独立安装依赖，提供 6 个只读工具。CLI 可单独运行。 | 客户端须允许相关工具。服务有启动、通信和状态核对成本。 |
| [额外查询缓存](../wsidx_core/query_cache.py) | MCP 的 SQLite 查询缓存默认关闭，`--query-cache auto` 可按可用内存升降档。 | 缓存部分常用查询数据。预算不等于进程内存上限。后台维护的 `--cache` 是另一项设置。 |
| [客户端偏好](presentation.md) | 默认分步引导。可拆下 `addons/client_profiles/`，或显式配置模型名、档位与提示的映射。 | 额外提示会增加输出。只有调用方提供可靠信息时才有条件按型号匹配。 |

## 和别的工具怎么搭配

**一次查找**用文件系统或 [ripgrep](https://github.com/BurntSushi/ripgrep) 往往更省事。核对提交差异时直接看 [Git diff](https://git-scm.com/docs/git-diff)。**固定报表**适合自己建 SQLite 表，按设计好的键取结果。**经常换问题又要持续更新**时，wsidx 提供现成的关系提取、面板路由、证据回看和更新记录。SQLite 也正是 wsidx 可用的存储引擎之一。

下面依据各项目公开文档比较用途。没有在同一台机器上对这些项目做横向性能排名。

| 更需要什么 | 可以一起评估 | 和 wsidx 的分工 |
|---|---|---|
| 刷新文件清单，另建深层符号索引 | [Code Index MCP](https://github.com/johnhuang316/code-index-mcp) | wsidx 侧重文件关系、目录归属与可回看的证据。 |
| 追踪函数调用者、被调用者 | [CodeGraphContext](https://github.com/CodeGraphContext/CodeGraphContext) | 要判定某个函数实际由谁调用，符号级分析更对题。 |
| 在符号间追踪路径、分析改动影响 | [GitNexus](https://github.com/nxpatterns/gitnexus) | wsidx 可先缩小到某个面板和文件分支，再做符号级核查。 |
| 生成交互式架构图 | [CodeBoarding](https://github.com/CodeBoarding/CodeBoarding) | wsidx 适合在命令行或助手内逐次取位置和原文。 |
| 一次打包仓库或压缩代码上下文 | [Repomix](https://github.com/yamadashy/repomix) | wsidx 适合反复查同一份索引、按需展开相关片段。 |

## 使用成本和已验范围

实测以 Windows 与 Python 项目为主。公开发布包在 Python 3.14.8 通过 289 项回归。本地 3.10.11、3.12.16 各通过 286 项，各跳过 3 项可选 MCP 测试。多个解释器运行同一套用例。可在仓库目录运行 `python -m unittest discover -s tests -v`。

[性能页](benchmarks.md)列出首次建库、落盘体积、单次查询和维护成本。[模型实验](presentation.md#五轮接手实验)单列会话操作与正确性。尚无充分证据证明安装 wsidx 能普遍缩短整个 AI 开发任务或减少总 token。
