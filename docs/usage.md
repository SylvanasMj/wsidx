# wsidx 使用手册

本手册随源码更新。在克隆目录运行 `git rev-parse HEAD` 可查当前提交。基准页的提交号或运行包编号对应各自的测量样本。

`wsidx` 为指定工作区建立索引，可查询文件、正文、引用和改动影响。`context` 给出项目入口线索、配置和测试路径，`check` 检查当前文件，并可运行调用方指定的验证命令。

## 安装与移动

在克隆或解压后的目录中，用 Python 3.10 或更新版本运行。

- `wsidx.py` 和 `wsidx.cmd` 是 Python 与 Windows 命令入口。
- `wsidx_core/` 是运行模块，随入口一起复制。
- `addons/pdf/` 含可选的 PDF 文字层读取依赖和 Python 3.10 配套依赖。Office、PDF 和 Python 导入分析可分别通过全局 `--disable-module` 停用。

### 从旧版本升级

替换程序目录后重启已有 MCP 服务，保留工作区的 `.wsidx/`。从 `2026.12.03` 到 `2026.12.13`，Python 导入规则从第 9 版升到第 11 版。看到 `relation_rules` 或 `reconcile-required` 时，旧索引尚能提供部分位置线索，但不宜据此判断新规则下的引用情况。

- 对用 `project enable` 建立的项目，在项目根目录执行 `project update --reconcile`。对普通索引执行 `panel maintain`。拆成子面板的项目分别在受影响面板根目录维护。
- 若已在使用本版规则，先查 `project status` 或 `panel list`。单独更新 README 或更改客户端提示无需因规则升级而重建。手动模式下仍要上报变更文件。
- 需要最新原文时重新查简报。过期编号不能当成同一条结果继续使用。

## 使用

```powershell
.\wsidx.cmd --root 'C:\path\to\workspace' build
.\wsidx.cmd --root 'C:\path\to\workspace' panel ask context --brief
.\wsidx.cmd --root 'C:\path\to\workspace' panel ask search '配置加载' --content --brief
.\wsidx.cmd --root 'C:\path\to\workspace' panel ask refs '.:src/module.py' --brief |
    .\wsidx.cmd --root 'C:\path\to\workspace' panel expand refs - --item 1
.\wsidx.cmd --root 'C:\path\to\workspace' check 'src\module.py'
.\wsidx.cmd --root 'C:\path\to\workspace' schema
```

先单独运行管道左侧可看引用简报，再用右侧命令打开选定的编号。需要整页引用时，将简报中同一条路由的目标和代际传给 `panel expand refs <target> --generation <generation_id>`。查询单项时可再加 `--occurrence 1` 只读首处原文。

也可以调用 `python wsidx.py --root <目标目录> <命令>`。Windows 启动器支持用 `WSIDX_PYTHON` 指定解释器。

从其他目录发起查询时，请显式传 `--root`。生成的 CLI 后续命令会把它换成绝对路径，参数数组可原样交给同一版本的 wsidx。没有指定根的简写命令默认在原目录继续使用。面板简报的 `task_files` 直接查子目录，`task_text` 从总面板指定所属面板。切勿给这些数组统一替换根目录。MCP 的结构化后续请求应交给原工作区的同一服务。

Windows 本地工作区的深目录可以沿用普通的 `--root` 路径写法。若 Windows 拒绝以深目录启动 `check --run`，工具会尝试通过临时目录联接进入同一个项目，核对目录身份后执行原命令。结果中的 `cwd_mode=windows-junction` 表示子进程看到的是短别名。相对路径指向实际项目。卷须支持目录联接，验证程序本身也要支持它使用的路径。

索引位于目标工作区的 `.wsidx/`。已有的单文件版索引可以继续查询。在目标工作区执行 `ensure --rebuild` 可按当前版本更新索引。`check` 的关联文件以现有索引为依据，`--run` 接受外部验证程序及其参数。

同一目录的 `build`、`ensure --rebuild`、`panel maintain` 和项目索引更新共用写入锁。已有写入时，另一个写入请求会报告忙碌。查询仍可读取已发布的代际。

`context` 会读取展示的 `package.json` 和 `pyproject.toml` 中声明的入口和脚本。TOML 提取使用 Python 3.11 及以上自带的解析器。`check` 按需读取入边。验证命令能生成 JUnit XML 时，可在 `--run` 前指定 `--junit-report <路径>` 来核验本次测试执行。

首次接手可用 `panel ask context --to .`。省略任务词时默认列出入口、测试和配置，每类最多三条并给出总数。加 `--full` 查看完整目录和声明，覆盖与时效可按代际展开 `audit`。精确查询时，裸文件名查各面板，带目录的路径按归属路由，`--to` 可限定范围。

有任务词时，用 `context --brief --task 'getlist type'`，或从总面板用 `panel ask context 'getlist type' --brief --to .`。总览仍展示项目入口，`next_queries.task_files` 和 `task_text` 分别给出查找相关文件和搜索正文的参数。手动选择下一步后才会执行。指定子面板时，后续参数保留该面板的范围。

`check` 读取 Python 测试的完整断言，列出测试路径和断言行。多行写法同时标出命中字面量所在行。若断言直接或经同文件顶层辅助函数的返回值调用 Python 子进程，且命令中写出的脚本或 `-m` 模块在目标或已知静态导入者中，结果带有启动行和入口路径。命中断言的索引关联测试也优先显示。仅共享带连字符字面量的断言标为 `shared-literal-only`；有更强线索时列在 `behavior-literal`，否则供首轮排查。所有线索均为候选，变量拼成的命令、外部辅助函数和实际执行分支仍需核对。

这项检查最多读取 64 份索引内测试、合计 1 MiB，单文件上限 128 KiB。读取量、略过数及命中数见 `behavior_test_search`。只按索引关系选测用 `--graph-only`。

选测可从 `panel ask check '.:src/jinja2/filters.py' --task 'groupby case_sensitive' --brief` 开始。直接使用 `check` 也支持 `--task` 和 `--brief`。正文搜索命中 Python 测试时，`next_check` 给出可直接执行的参数，优先选用可见的同名实现文件，否则从命中的测试文件开始。搜索本身不会启动检查。

选测会在同一读取预算内查找模块顶层或类中直接定义的 Python `test_*` 函数。优先找同一调用或字符串内同一行的全部完整词，区分大小写。只有函数名匹配时，按下划线分词并给出较弱的名称线索。例如 `compatible_operator` 能找到 `test_contains_with_compatible_operator`。每个函数最多返回一次，同一面板先列正文命中，再用剩余名额列名称命中。`--task` 与 `--graph-only` 互斥。

在简报的 `routes` 和 `related_panels` 中查看各面板的 `task_tests`。直查时位于顶层。`match` 区分 `call-or-string` 和 `name-only`，`context` 按需补充相邻字符串、调用或断言，`scan.task` 给出命中、返回和解析跳过数量。简报保留覆盖、变动、截断和检查异常的提示。有任务命中时会收起普通关联路径等细节。去掉 `--brief` 会按当前状态重新检查，完整记录中对应区段为 `behavior-task` 和 `behavior-task-name`，统计见 `behavior_test_search.task`。两种输出的检查范围相同。跨行写法、辅助函数和未扫描的文件可能漏掉。关键词命中不能证明覆盖，仍须确认输入和断言。

`function` 和 `function_line` 指向定义，`line` 指向命中行。`pytest.nodes` 按默认命名习惯给出可能执行该定义的测试入口，支持同文件内简单的单继承，每个定义最多展示 5 个入口。基类里的一个方法可能对应多个子类。跨文件继承、自定义收集规则等情况可能没有建议。wsidx 不导入测试，入口标记为 `unverified`。在信任的项目中，可从对应面板目录运行 `python -m pytest --collect-only -q "<nodeid>"` 确认入口，收集过程会加载项目代码和插件。

遇到 `from pkg import http`，请分开看包入口与子模块的引用。若 `pkg/__init__.py` 只含无操作语句或文档字符串，可直接识别现存子模块。若包含其他简单绑定且未见同名定义，现存的 `pkg/http.py` 会列为 `python-submodule-candidate`，标明 `binding-unknown`。它不参与已确认的导入链，可用 `refs --state verified` 排除。包明确绑定同名属性或初始化逻辑过于复杂时，工具会保守跳过推断。已有 Python 导入索引需按下述升级步骤刷新。

当测试先把子进程结果赋给本地变量，再用该变量做断言时，`assignment` 给出被断言变量的名称与赋值行，`launch` 给出启动行及入口。分析沿同一函数内可追踪的顺序赋值进行，支持 `.stdout`、`.strip()` 等常见取值。变量被改写、跨控制流或经过无法判断的调用时，需按返回的其余证据选测。

Markdown 单行内联链接和引用式链接按来源目录解析。引用式链接使用本文档首个有效的同名定义，支持完整、折叠及简写标签。`refs --occurrences` 或按条目展开可同时看到使用位置、定义行列和原始目的地址。独立行上的定义可以放在使用位置之后，围栏代码里的示例不计为链接。HTML 注释里的定义、链接和裸文件名都会跳过。独立注释块结束行上的余文属于原始 HTML，正文行内注释闭合后的链接仍可查询。这里核验文件路径，片段所指的标题需另查。Python 模块的显式导入和可识别的字面量动态导入有不同的关系类型。变量决定的运行时目标需结合源码和测试确认。从旧索引升级，在对应项目执行 `project update --reconcile`，普通索引执行 `panel maintain`，使已有文件也按新规则解析。

## 总面板和子面板

把项目根作为总面板，用 `panel register` 登记子目录。子面板能继续登记下一级。面板 ID 用 `/` 表示层级，登记的目录相对于直属父面板。构建时，每个面板只处理自己的文件，已登记的子目录由子面板维护。

下面的例子使用 `backend/login` 和 `frontend` 两个已有目录。

```powershell
$entry = '.\wsidx.cmd'
$project = 'C:\path\to\workspace'
& $entry --root $project panel register 后端 backend
& $entry --root $project panel register 后端/登录 login --topic 登录
& $entry --root $project panel register 前端 frontend --depends-on 后端/登录

foreach ($directory in @($project, "$project\backend", "$project\backend\login", "$project\frontend")) {
    & $entry --root $directory panel maintain
}

& $entry --root $project panel list
& $entry --root $project panel ask context --to 后端/登录
& $entry --root $project panel ask search '登录配置' --topic 登录
& $entry --root $project panel ask check '后端/登录:config.py'
```

`panel ask` 支持 `context`、`search`、`refs` 和 `check`。文件查询可直接给总面板相对路径，或用 `面板ID:文件路径` 精确指定。一般任务词可以按登记的名称和主题路由。AI 可以通过 `schema` 读取实际参数和调用流程。

从总面板执行 `panel ask search '要找的文字' --content --brief` 会读取根面板已收录的文件。用 `--to 面板ID` 指定子面板，用 `--all` 搜整棵树，也可用 `--topic` 限定主题。每个已查询面板给出实际读到正文的文件数 `content_scanned` 和命中的 `matches`。普通文本中能逐字定位的词附首个命中行。仅匹配文件名、标题、模糊词或提取文稿时列出匹配字段。部分文件无法读取或只读了开头时，简报会给出相应数量。

| 已知的信息 | 用法与范围 |
| --- | --- |
| 几个线索 | `panel ask search 'groupby case_sensitive' --content --brief` 保留只命中部分词的候选，优先覆盖更多不同词的非模糊命中。覆盖相同时优先连续原文，其中完整词优先于长词的一部分（`partial_word`），其次是同一行命中（`same_line`）。词分散时优先指向出现文件较少的词。单词查询仍指向首次逐字命中，可能是调用或注释。 |
| 所有词都需要 | 加 `--all-terms` 要求所有词在同一文件命中，可以分散于不同字段和行，保留原有模糊匹配。独立 `search` 也接受旧写法 `--all`。面板命令的 `--all` 始终选择所有面板，可和 `--all-terms` 一起使用。 |
| 连续原文 | `panel ask search 'def sync_do_groupby' --literal --brief` 只查正文，区分大小写和空格，每个文件只取首次出现。也可用独立 `search --literal`。仍受面板清单和读取上限约束。MCP 的 `workspace_workflow(search="literal", query="def sync_do_groupby")` 直接搜索工作树，忽略规则和范围可能不同。 |

`refs` 和 `check` 会查看沿路上级面板已发布的路径和模块名证据，也会查显式依赖目标面板的直接关联方。JavaScript 和 TypeScript 相对导入省略扩展名时，可回查同路径文件和目录入口。Python 分析模块也能收录可以从字符串字面量确定模块名的 `importlib.import_module` 调用。跨面板结果会带面板、文件、行号和原文，并标为候选。`check` 会从候选文件继续找该面板里的相关测试。用 `--local` 只查已路由的面板。实际执行测试可在对应目录调用 `wsidx check --run`。

已有面板索引可直接读取。要补入字面量动态导入的证据，运行源文件所属子面板的 `panel maintain`。它会根据分析版本按需重建。

源码和测试分在两个面板时，测试可能导入包入口，再由入口导出要改的模块。运行 `panel ask check` 后，如果直接跨面板候选为零，可在首条记录的 `routes[].cross_from_first_hops` 查看本页已有证据的第一跳。例如查 Click 的 `src:formatting.py` 时，可沿 `src:__init__.py` 继续。在同一总面板执行提示里的 `command` 参数，才会读取这一步的跨面板候选。打开候选的来源行和测试断言，可以进一步判断该跑哪一项。

若相关面板覆盖不完整，`incomplete_panels` 提示可能漏掉的范围，`unscanned_test_panels` 标出本次未扫描测试正文的面板。当前面板已确认的第一跳仍可追查。

| 入口 | 在第一跳继续选测 | 展开指定代际的跨面板证据 |
|---|---|---|
| CLI 的 `panel ask check` | `check_commands` 中的参数数组 | `command` 参数数组 |
| MCP 的 `workspace_workflow(search="tests")` | 将 `next_checks` 中的一个参数对象送回同一服务的 `workspace_workflow` | 用 `tool` 和 `arguments` 调用同一服务的 `expand_evidence` |

以上字段位于 `cross_from_first_hops`。继续选测时使用当前索引，最多提供三个第一跳。MCP 旧版在此处返回的 CLI 数组已移除，客户端请改读表中对应字段。路径纠正用 `panel_hint.next_check`。完整总览的 `next_queries` 是带面板名的工具模板，替换占位符后使用。终端当前目录可能属于另一个项目。

跨面板精确输入命中时先看 `case_match_panels`，它只列出本次查到匹配的面板。单个面板的 `not-found` 不能代表整个工作区。核对原文时请保留面板、路径和行号。

查 Python 动态导入时，工具会核对调用处的名字绑定。先用 `load("fee_rules")` 导入、后把 `load` 改成预览函数，两处调用可区分。分支、延迟执行或运行时替换都可能使绑定无法静态确认，遇到零引用仍应核对源码。

对 `unittest.mock` 的 `with` 块和函数装饰器，分析器识别 `patch("importlib.import_module", ...)` 和 `patch.object(importlib, "import_module", ...)`。在调用处取得替身时，不会把这次调用记作目标模块的已验证导入。测试是否检验了某项生产行为，还需核对断言及实际运行结果。

Python 项目常把源码放在 `src/` 下。可将 `src/` 整层登记为子面板，也可直接登记 `src/flask/` 这样的包目录。测试若在独立面板，登记它对库面板的依赖后，从库文件按代际展开 `cross` 可查看测试中的候选导入及来源行。

没有外层 `__init__.py` 的命名空间包使用已登记的目录层级判断常规项目根或 `src/` 下的包名。仅把一个孤立目录交给索引时，运行环境的包名前缀可能无法推知。自定义 `PYTHONPATH`、多个发行包共享同一命名空间时，仍要核对实际启动环境。

遇到 `scope-outdated` 时先看当前索引是否也过期。当前范围已更新，旧编号仍指向原来的范围，请重新查询并核对新条目。反复维护不会改变旧条目。若面板重新挂载，带面板 ID 的查询跟随当前登记，带绝对根的独立命令始终指向指定目录。

`panel maintain` 只检查当前面板，按需增量发布。加 `--interval 300` 可在前台每隔五分钟检查一次，按 Ctrl+C 结束。总面板查询时读取各子面板已经发布的代际。`panel list` 显示范围、代际和可用状态。查询中的 `partial` 提醒调用方查看未完成的路由，`row.panel` 标明每条结果的来源。

登记保存在直属父面板的 `.wsidx/panels.json`。`panel unregister 后端/登录` 删除登记，父面板下次维护时按普通目录处理该路径。仅打包普通命令时可以省略 `wsidx_core/commands/panel.py`。构建核心依然按现有登记划定文件范围。

### 精确查询和按需展开

`search --exact` 按完整文件名或相对路径匹配，忽略大小写。用 `--to` 指定子面板后，可以用文件名列出所有同名路径。用 `面板ID:相对路径` 或总面板下的相对路径，可以直接定位到指定文件。JSONL 从清单定位文件，SQLite 用路径和文件名索引直接定位。已有 JSONL 索引可继续读取。

`panel ask search` 和 `panel ask refs` 可加 `--compact` 返回简明首屏，默认每个面板最多显示 10 条。首屏给出来源面板、`generation_id`、时效探针和截断状态。普通查询默认返回完整记录。引用首屏的 `cross_panel=deferred` 表示跨面板候选尚待查询。

```powershell
& $entry --root $project panel ask search 'config.py' --to 后端/登录 --exact --compact
& $entry --root $project panel ask refs '后端/登录:config.py' --compact
& $entry --root $project panel expand refs '后端/登录:config.py' --generation $generation
& $entry --root $project panel expand cross '后端/登录:config.py' --generation $generation
& $entry --root $project panel expand audit 后端/登录 --generation $generation
```

`$generation` 取自首屏对应 `routes` 项的 `generation_id`。展开引用返回存档的原文和位置。跨面板展开锁定目标代际，并在读取时分别锁定和报告各来源面板的代际。审计展开给出覆盖范围、排除项和错误样例，并用当前文件复查该代的时效。代际已不可用或面板边界已变时，工具会返回明确状态。旧平铺索引的 `generation_id` 为空，仍可查询首屏。

日常定位可选 `--brief`。精确文件查询返回每个面板的 `paths`。引用查询返回 `references` 里的路径、行号、关系类型和 `item`。用同一个 `routes[]` 对象的 `target`、`generation_id` 和所选 `item` 展开单条关系。需要其中一处原文时再给出 `--occurrence`。关系和出现位置都从 1 编号。

```powershell
& $entry --root $project panel ask search 'config.py' --to 后端/登录 --exact --brief --limit 1
& $entry --root $project panel ask refs '后端/登录:config.py' --brief --limit 5
& $entry --root $project panel expand refs '后端/登录:config.py' --generation $generation --item 5 --occurrence 2
```

`--item` 选定一条关系。省略 `--occurrence` 会交付该关系全部已存的出现位置及片段。若 CLI 简报列出一个目标及可展开的引用，`expand_from_stdin` 给出管道右侧的命令参数。把原简报传给同一工作区的 `panel expand refs - --item 3`，即可按原代际打开第 3 条。需要完整一行时按返回的路径与行号打开源码。查单项时列表中其他关系的数量仍可见。`new_paths=not-checked` 表示本次抽查范围是已有清单；需要确认新增时运行 `stale` 或上报已知变更。引用中的 `verification_state` 省略时表示 `verified`。`cross_panel=deferred` 提示可另取跨面板候选。完整审计由 `panel expand audit` 读取。

CLI 的 `impact 文件路径 --brief` 返回同一批影响证据，以及各层的可用性、返回数量和截断状态。需要 Git 历史和候选层的完整诊断时，运行 `impact 文件路径`。

`panel expand refs` 和 `refs --occurrences` 返回同一关系的首条原文及 `additional_occurrences`。`count` 仍按出现次数计数，查询的 `--limit` 按关系条数计数。只有计数的旧记录会报告 `occurrences_complete=false`，用新版建库后可补齐原文。Python 导入分析可还原 `sys.path.insert(0, str(Path(__file__).resolve().parents[n]))` 这种脚本内声明的路径，候选目标仍来自当前索引的文件范围。

使用 JSONL 时，每代完整索引先写入独立目录，完成后切换 `CURRENT.json`。已开始的查询可以继续读取原来的一代，简明首屏也可按原代际展开。每代保存文件清单、关系和查找数据，项目源文件留在原处。历史代际保留在 `.wsidx/generations/`，因此多次发布会增加占用。

看到 `relation_rules.state=rebuild-for-current-rules` 时，此次证据来自旧解析规则。更新当前项目基线后再做迁移决策。在 Windows PowerShell 5.1 中传递含中文路径的简报时，可先设置 `$OutputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)`，让管道两端都使用 UTF-8。


### 从关键词查到测试输入

用 `panel ask check … --task … --brief` 选测时，子面板的 `workspace_paths` 把面板内文件名对应到从总面板目录出发的实际路径。比如 `lib:main.py` 是 wsidx 的查询目标，打开源码用 `src/dotenv/main.py`。面板名可以与目录不同。

知道关键词但不清楚所属面板时，用 `panel ask search set_key --content --brief` 查根面板。先看 `search_scope`，它列出已查询的面板以及尚未查的直接子面板。即使 `partial=false`，范围也可能仅为根面板。按 `hint` 加 `--all` 才会搜索整个登记树。独立的 `search set_key --content --brief` 也能返回行号。`search --all` 仅要求所有关键词同时命中，跨面板要用 `panel ask --all`。

已知路径时，优先用 `panel ask check src/dotenv/main.py --task set_key --brief`。独立 `check` 或 `refs` 的目标落在已登记的子目录时，查看 `panel_hint.command`。例如 `lib` 已划给子面板，`refs lib/paint.py` 会提示去子面板查，避免误选 `archive/lib/paint.py`。该建议按目录推断归属，不证明子面板已收录目标，也不会自动重放 `--run`。面板路径纠错会保留 `--local`。

带 `--state` 等筛选的引用查询、指定非默认深度的检查和上限为零的查询，会建议直接在所属子面板运行原类型的查询。可在末尾追加选项，结果按独立 `refs` 或 `check` 格式读取，仅覆盖该面板。两条独立命令在运行时会核对索引与当前登记范围、Python 包路径。遇到 `scope-outdated` 时先核对 `hint` 指向的目录，维护后再查。通过此项检查仍需留意尚未上报的源码变化。

选测结果中的 `parameterization` 给出 pytest 参数表的源码范围和可静态识别的条目数。保留原查询，加 `--cases` 展开。每个候选最多四个参数块。最多 12 项、12 行且不超过 640 个 UTF-8 字节的静态短表逐项列出，其余每块抽样最多四项，优先保留首尾空白差异。长表从首尾各 64 项中选取。每项最多六行、240 字符。检查 `truncated` 和 `more_blocks` 了解省略。动态生成、星号展开等情况可见 `unresolved` 或 `partial`。静态条目数不代表 pytest 实际收集数。

已有断言行号时，可用 `line tests/test_utils.py 132` 或已登记的面板路径，例如 `line qa:test_utils.py 132`。MCP 对应 `workspace_workflow(search="line", path="tests/test_utils.py", line=132)`。只读当前工作区内可见、直接指定的 Python 文件（最多 1 MiB），不需要索引。需要一段原文时加 `--end-line` 或 `end_line`，每页最多 24 行、4096 字符，按 `next_line` 继续。超长单行另有截断标记。文件变化后，当前行可能已经偏离旧简报。核对旧代保存的片段请用证据展开。

行查询的 `owner` 给出类和函数的位置，`bindings` 给出可静态追溯的局部定义、赋值或导入。选测简报只给相关名称的线索，用 `class_line`、`function_line` 标出所属定义。分支、动态替换和复杂赋值仍需核对。测试节点仅供选择，查询不会导入业务模块或启动 pytest。需要确认能否执行时，在项目环境另行收集和运行。

### 已知测试输入时

下面以 packaging 25.0 为例。源码目录登记为 `lib`，测试面板已声明依赖它。在 PowerShell 中，把 `$entry` 设为 `wsidx.cmd` 的完整路径、`$project` 设为项目根目录，即可查找输入 `100!0.0` 的默认规范化结果。

```powershell
& $entry --root $project panel ask check lib:utils.py --task canonicalize_version --case-value="100!0.0" --brief
```

MCP 等价调用为 `workspace_workflow(search="tests", path="lib:utils.py", task="canonicalize_version", case_value="100!0.0")`。单根索引的 `check` 也接受相同选项。任务关键词仍限定测试候选。本功能在这些候选的参数表中精确比较字符串输入，保留空格和大小写，允许空字符串，最多 1024 字符。输入以短横线开头时用 `--case-value=-x`。只查字面量位置仍可使用 rg 或 `--literal`。

1. 先看各面板的 `scan.task.case_lookup`。有匹配会优先展示。即使 `state=matched` 也要检查 `truncated` 和 `unresolved`，其他项可能超限或不能静态判断。`not-found` 只说明本次分析边界内未命中。确认 `files_read`、面板范围和本次跳过项后再判断。
2. 在 `task_tests[].case_lookup.matches` 看源表行号、原文和 `input`。简单的直接调用与等值断言可附带 `expected` 和 `assertion_line`。例如上述测试的参数行是 80，字符串预期为 `100!0`，实际断言在 87。一个参数可以同时作输入和预期。`render(prefix, raw.strip())` 能核对直接传入的 `prefix`，同时会将转换过的参数标为未解析。解包、重新赋值、复杂断言和动态表也可能返回 `unresolved`。只识别已有语法树里的静态线索，不运行测试代码。
3. 每块最多检查前 1024 项，每个测试最多给出 4 条匹配。只请求精确输入且已经找到匹配时，简报用 `omitted_nonmatches` 计数略去的已确认非命中。加 `--cases` 同时查看样例。`--cases` 不带参数。表格有省略时，CLI 的 `next_line` 是参数数组，MCP 的 `next_line` 是可再次传给 `workspace_workflow` 的参数对象。它们指向测试文件。跨面板时 `pytest.nodes` 仍以面板为根，`pytest.workspace_nodes` 以工作区为根。

若一个测试只有两条直接等值断言、调用同一简单函数且任务词就是函数名，可分别识别每条断言中直接传入的参数。第一条的预期值也可能是第二条的输入。`assertion_line` 指向使用该参数的断言，`verify` 按首个命中提供复核入口。同一表项在多条断言里使用时，只列首个明确匹配的位置。`truncated=false` 不能证明该值的所有使用处都已列出。涉及转换、重绑或无法确定归属时，请查看源码。

MCP 查看长表时，先把参数表的 `next_line` 送给 `workspace_workflow`。读取原文后，`next_line` 是下一页的起始行号。需要继续时直接提交 `next_request`，它会保留文件路径和原始结束行。原文是实时读取的。

普通 `line` 查询可加 `--brief` 省略定义跨度。输出里 `role=callee` 标记直接调用方，`via[].arguments` 是有限的直接参数绑定线索。例如 `env = Environment(undefined=StrictUndefined)` 的构造器是 `Environment`。遇到点号导入时，`origin` 表示名称绑定，`imported` 可记录不同的导入路径。约定命名的嵌套测试类和直接继承标准库 `TestCase` 的部分写法能返回候选；`.pyi` 仍可查行，默认不给 pytest 节点。

### 出错后如何继续

例如 `ask check lib:utils.py` 漏了 `panel`，或把结束行写成 `line tests/test_utils.py 68 84`。可识别的参数错误会在标准错误末尾附一条 JSON 建议，退出码仍为 2。读取 `suggestion` 的参数数组并核对工作区与意图后再发起新请求。已经解析的路径错误可在回包中看到 `panel_hint.command` 或 `suggestion`。不会自动重跑。原命令若请求外部验证，请自行检查，提示不代为拼接执行程序。语法通过也不能保证文件存在。

如果补上 `panel` 后仍有参数冲突，例如 `ask check x.py --content`，诊断只给出 `reason` 和 `executed: false`。独立 `check` 能检查多个文件，`check a.py --task paint --cases b.py` 既可能多给了一个目标，也可能想查字符串输入。前者用 `check a.py b.py --task paint --cases`，后者用 `check a.py --task paint --case-value=b.py`。单目标的 `panel ask check` 仍可提示查值写法。

当正文搜索遇到读取问题或只读了前缀时，可通过 `content_by_extension` 核对不同文件后缀的影响。明细最多列三组后缀，其余合并。无后缀只表示文件名特征。全局完整性、未读原因和本次读取范围仍需分别看。

### 可选的只读 MCP 插件

已知源码时可直接调用 `workspace_workflow(search="tests", query="src/dotenv/main.py", task="set_key")`。字面检索可以同时返回 `next_search`（扩查位置）和 `next_check`（查看候选测试）。自动扩查建议最多到 100 条，之后建议缩小关键词。为给出选测线索，首屏截断后从同一次 rg 输出额外查看最多 128 条记录、256 KiB、32 个 Python 路径。这些限制只约束额外解析，rg 本身仍会搜完整个指定范围。`next_check_basis` 标明选取依据、是否在首屏和抽样限制。文件同名不证明测试覆盖实现。选测返回的 `next_cases` 可继续展开参数化样例，也可显式传 `cases=true`。这些入口不运行测试。使用[按客户端调整提示](presentation.md)可以改变建议，不改变当前查询的证据。

`addons/mcp/` 通过本地标准输入输出接入支持 MCP 的 AI 客户端。安装到独立的 Python 环境，启动时用 `--root` 指向已建索引的工作区或总面板。子面板按各自的 JSONL 或 SQLite 索引应答。

在 wsidx 程序目录运行下面的 PowerShell 示例。请把第一行换成实际安装的解释器路径。Windows 的 `python` 有时指向 Microsoft Store 占位程序。MCP 依赖须能在所选环境中安装，本项目在 Python 3.14.8 上验证了完整接入。

```powershell
$wsidxPython = 'C:\path\to\Python314\python.exe'
& $wsidxPython --version
$mcpAddon = Join-Path (Get-Location) 'addons/mcp'
$mcpEnv = Join-Path $env:LOCALAPPDATA 'wsidx-mcp'
& $wsidxPython -m venv $mcpEnv
& (Join-Path $mcpEnv 'Scripts\python.exe') -m pip install -r (Join-Path $mcpAddon 'requirements.txt')
```

在客户端的 stdio 服务器设置中填写虚拟环境解释器及参数。将工作区路径换成要查询的总面板目录。

```json
{
  "command": "C:\\path\\to\\wsidx-mcp\\Scripts\\python.exe",
  "args": ["-B", "C:\\path\\to\\wsidx\\addons\\mcp\\wsidx_mcp.py", "--root", "C:\\path\\to\\workspace"]
}
```

- `workspace_overview()` 列出面板。给出 `panel` 默认看简明入口、测试和配置，`.` 表示根面板。传 `format="full"` 可看目录、完整区段和诊断。
- `find_file(path)` 精确查文件。裸文件名查已登记的整棵树，可用 `panel` 限定面板。相对路径按目录归属路由。查工作区根目录的文件时，`./settings.json`、Windows 的 `.\settings.json` 和 `.:settings.json` 指向同一目标。这些写法也适用于 `find_references` 和 `workspace_workflow`。`format="brief"` 返回简报。
- `find_references(target)` 返回简明入边，优先用 `面板ID:相对路径` 指定目标。`format="brief"` 为每条引用给出展开编号。如果简报提示当前面板未定位到目标，可用 `find_file` 查所属面板，再传入限定路径。已有代际的索引找到文件但没有入边时，简报会保留 `target` 并返回空的 `references`。
- `expand_evidence(target, generation, view)` 用首屏的 `routes[].generation_id` 展开。`refs` 看原文，可传 `item` 和 `occurrence` 精确到一处。`cross` 看跨面板候选，`audit` 看索引覆盖和时效。`audit` 的目标用面板 ID。
- `workspace_workflow(query, search, include, limit)` 为定位任务选择读法，并按请求补查引用或两层影响。路径模式也可用 `path`。使用 `enabled_tools` 的客户端需要把 `workspace_workflow` 加入允许列表。
- `query_cache_status()` 查看本 MCP 进程的档位、缓存估算字节数、命中和代际失效次数。使用工具允许列表的客户端可单独允许它。

前四个工具的 `exit_code` 和 `records` 沿用 CLI 口径。关注 `partial`、`truncated`、`stale_probe` 和 `cross_panel`，并按需展开。SQLite 面板提交更新后，旧凭证需要重新查询。需要普通命令时可只打包 CLI 和核心目录。

#### 组合查询

接手项目时可以先用 `workspace_overview(panel=".")` 看入口和测试，再按眼下的问题选择查询。改动范围由 Git 核对，行为由项目自己的测试验证。

| 需求 | 读法 |
| --- | --- |
| 确认已知相对路径或 `面板ID:路径` | 直接核对磁盘路径 |
| 精确查同名文件 | 查现有 SQLite 文件名索引或 JSONL 面板。索引缺失、未找到或检测到过期时核对磁盘 |
| 定位固定文本 | `search="literal"` 调用 `rg`，返回文件和行号。此项需要 `rg` 在 PATH 中 |
| 查看引用或改动影响 | `include="references"` 或 `include="impact"` 复用 wsidx 关系索引。需要先确定一个文件 |

`workspace_workflow(query="src/pricing.py")` 只返回 `primary`。仅传文件名时，索引命中的数量以已发布清单为依据；`primary.new_paths="not-checked"` 表示尚未枚举新增路径。此时即使清单内只有一个命中，补查引用或影响也会返回 `needs-selection`。确认目标后，将该项的 `target` 原样作为 `path` 再查，例如 `workspace_workflow(path=".:pricing.py", include="impact")`。直接提供具体路径可在一次调用内得到补充证据。

`workspace_workflow(query="src/pricing.py", include="impact")` 先发一条含路径的 MCP 进度，再在同一次调用的 `supplement` 中返回一、二跳位置、有变化的现场检查状态等。跨面板线索会标成 `candidate`。关系索引过期、缺目标或查询中途换代时，`supplement.state` 指明问题，`primary` 仍可用。若状态为 `rebuild-for-current-rules`，在该面板目录为已启用的项目运行 `project update --reconcile`，普通面板运行 `panel maintain`，再查关系。支持 MCP 进度的客户端可以提前显示路径。

已经知道要检查哪条链时，用 `workspace_workflow(path="src/pricing.py", include="impact", via="src/checkout.py")`。`via` 是同一面板内直接引用目标的路径，查询只沿这条直接引用继续向外查一层，跨面板证据可另行展开。`graph_access` 给出参与计算的目标和关系数。结果的 `item` 与同代普通引用查询共用编号。

`first_hop` 标出该代索引是否确认这次静态导入。第一跳未确认时核对该文件的导入，已确认时可看证据行和面板内已知的第二跳数量。寻找其他面板的测试时，按 `cross_from_first_hops` 给出的目标和参数调用 `expand_evidence`，可选 `format="brief"`。返回的跨面板候选附来源面板与行号；测试是否实际执行到目标函数还需查断言或运行验证。

如果第一跳有其他类型的引用证据，例如 JS 打包清单写出了目标文件名，且现场检查通过，`first_hop.follow_up` 会给出下一次 MCP 调用。原样传入其中的 `tool` 和 `arguments`，可在同一面板和索引代际查谁引用了这个打包文件，再按行核对两段关系。打包清单列出某个模块与启动脚本实际加载该模块是两种不同的证据。

如果客户端不显示 MCP 进度，可以把同一已知路径的纯定位调用和需要的补充调用放进一个并行批次。两个结果分别完成，在原任务中使用。查询复用已发布索引，项目实时更新可单独开启。

需要查看某处原文时，从 `supplement.reference_page` 取 `target` 和 `generation_id`，从该引用或直接影响项取 `item`，调用 `expand_evidence`。可再给 `occurrence` 只读一个位置。间接影响项的 `via` 指出应该进一步核对的中间文件。

同一关系有多处引用时，简报用 `count` 给出总数，`line` 仍为代表行。两跳 Python 导入在已有片段内能匹配到名称时，会给出 `import_hint`，包含候选名称、行号和出现序号。查看它时先查中间文件 `面板:via` 的引用简报，确认代际与原影响页一致，按下游文件路径和关系类型取得该简报的 `item`，再用 `import_hint.occurrence` 展开。名称可能只在函数内有效，也可能被重新赋值，名称匹配只用于导航。片段截断、缺失或无法解析时可能没有提示。

#### MCP 查询缓存

MCP 额外查询缓存默认关闭。频繁重复查询时，可在启动参数追加 `--query-cache auto` 或以 MiB 为单位的上限 `16`、`32`、`64`、`128`。同一 MCP 进程里的面板共用预算。自动档从 16 MiB 起步，需要保留更多有复用价值的数据时才升档，所有数字档也会随当前可用内存下调。Windows 与 Linux 可自动探测内存。

缓存按近期复用次数、读索引时省下的时间、缓存准备开销和实际占用大小分配，复用的是当前 SQLite 代际的引用、影响关系或抽查清单。查询依旧实时比对抽查文件和需核验的目标。发布新代际后，读到该代际的那次查询就会淘汰该 SQLite 库的旧缓存。后台维护的 `project start --cache` 是单独的设置。

每秒检测一次系统可用物理内存。预算取设置上限、总内存的约 0.25% 和当前可用内存的 2% 之间的最小值，再向下取档。可用内存低于 1.5 GiB 时清空额外缓存，连续采到两次同一较高上限后恢复。用 `query_cache_status` 查看档位、缓存估算占用和命中数。这里的预算仅用于额外查询缓存，不能据此推算整个进程的内存上限。

## 项目级局部更新

`project enable` 为所选根目录建立基线，并把更新模式记在 `.wsidx/project-update.json`。项目也可以是已登记的一个子面板。

```powershell
& $entry --root $project project enable
& $entry --root $project project update 'src/config.py'
& $entry --root $project project status
& $entry --root $project project watch
```

手动更新接收已知路径。新增传新路径，删除传旧路径，重命名同时传两端。`project update --reconcile` 核验整个项目并重建维护基线，适用于缺少完整改动清单、目录迁移、旧基线损坏等情况。

已知整个目录被移动时，可以把原目录和新目录一起传给 `project update`。工具只枚举该新目录，结合旧清单移除旧路径，并继续核验受影响的引用。

Windows 项目可独立开启后台维护。首次启动会自动建立或核验基线，后续等操作系统发来变化通知，再将短时间内的路径合成一批。一次将含有文件的目录移进项目时，后台会枚举该目录并补齐文件。监听期间没有变动时会等待通知。后台进程以低优先级运行，源文件读取使用单线程。

```powershell
& $entry --root $project project start --cache off
& $entry --root $project project status
& $entry --root $project project mode manual
```

`--cache light` 可保留一份小型的已解码维护记录，最多约 8 MiB，使用整份记录的校验。默认档 `--cache off` 关闭这项已解码缓存，SQLite 监听可复用上一批已经核验的记录。缓存档位按项目保存，切回手动并等监听结束后可以用 `project start --cache light` 更换档位。

`project status` 的 `watching` 表示当前监听是否运行，`last_background` 给出后台最后记录的阶段、上次更新读取了多少文件、是否重新核验过基线和缓存命中情况。切回手动时，进行中的批次完成后退出。再次启动、通知丢失或范围规则变化时，后台会自动核验基线。

Windows 上的 `project watch` 会选择实时模式并在当前进程监听实际目录通知。每次启动先核验一份连续基线。监听期间将事件合并为短批次，正常批次按路径处理。通知中断或范围规则变化时会报告并重新核验。可在另一个终端运行 `project mode manual` 停止监听，也可用 Ctrl+C 结束监听进程。`project status` 同时给出已选模式和监听是否运行。

局部更新的 `audit` 列出正文读取及其字节数、核对路径、重新解析的来源、变更的清单和关系，以及存储层的写入结果。新增或改名会按文件名、K 编号、相对路径和 Python 模块定位受影响的解析位置。JSONL 发布完整快照，SQLite 在同一笔事务中提交本批变动。

SQLite 项目默认以固定编码保存维护行。一次性局部更新核验维护记录内容和行边界。持续监听在同一 SQLite 连接上核对代际、文件状态和外部提交，条件匹配时复用上一批已验证的清单与维护记录。更换连接、发现其他连接写入或超过内存预算时，重新核验。复用预算按机器内存估算，上限 32 MiB。每次发布从当前记录生成旧版可读的校验值。旧库可按原方式更新，或用 `project update --reconcile` 建立采用固定编码的基线。

关系更新会区分候选内容与链接数量。候选内容改变时复核涉及的候选组。链接数量改变时先比较同名候选的排序提示，只为实际变动的提示读取完整关系。`audit.relation_work` 分别记录评分数量、提示调整和用于判断的简要记录数量。

Python 调用检查使用当前索引中的导入和参数证据。`needs-change` 表示原来能绑定参数的调用在新声明下绑定失败。`compatible` 表示调用参数能绑定，业务结果仍由项目测试验证。`review` 给出需要人工或 AI 继续核对的来源。工作区文件由开发者或调用方修改，后续实际改动进入自己的更新批次。

精简打包可省略 `wsidx_core/commands/project.py`，普通构建、查询和已发布索引仍可使用。

### SQLite 单库

用 `project enable --storage sqlite` 为指定项目或子面板重建基线并切换存储。新项目默认建立 JSONL 索引。总面板可以在同一次查询中读取 SQLite 和 JSONL 子面板。切换某个子面板时，将 `--root` 指到它自己的目录。

```powershell
& $entry --root $project project enable --storage sqlite
& $entry --root $project project status
& $entry --root $project project update 'src/config.py'
& $entry --root $project project start --cache light
```

单库使用 4 KiB 页。引用的起点、终点和类型存入查询键，返回证据时补回这三个字段。局部更新读取发生变化的来源和受影响的候选组。若目标内容或入边数改变，会重新评分受影响的同名候选组。每批将文件、引用、外部锚点和维护记录一起提交。`project status` 给出当前数据库路径。`audit.relation_work` 记录本批读取和评分的关系，`audit.storage_writes` 给出实际增删的记录数。后台遇到读写争用时保留批次并重试，`last_background.pending_commit_retries` 给出次数。

`inventory_complete` 表示目录范围、文件清单和指纹已经核验。清单可信且锚点覆盖未受限时，遇到个别正文解码或提取失败也可以直接建 SQLite。此时 `baseline_integrity` 仍报告 `incomplete`，审计保留失败位置，局部更新会一直保留这些诊断，直到对应文件被修复或移除。

切换存储时重建基线，正常按路径更新时复用当前库。监听启动或通知中断后会重新核验范围。手动全量构建也会在库内提交完整结果。已有 JSONL 快照保留。需要恢复兼容格式时，运行 `project enable --storage jsonl` 重建。旧版 `df8d19f5` 读取 SQLite 指针时会报格式不支持。

单库每次提交生成一个查询凭证。`panel expand` 可以用当前凭证展开。同一面板再次提交后，旧单库凭证会提示重新运行 `panel ask`。已保存的 JSONL 代际仍可按原编号读取。只使用 JSONL 的部署可省略 `wsidx_core/sqlite_store.py`。

## 本机调参

AI 可从 `schema` 的 `tuning_workflow` 和 `tune status` 读到参数范围与当前档位。线程数控制并发文件读取和指纹检查，每批文件数控制每次提交的读取量。关系解析与索引发布仍保持顺序。默认是 1 个线程，每批 64 个文件。

```powershell
& $entry --root $project tune auto --workload build
& $entry --root $project tune auto --workload reconcile
```

`tune auto` 在同卷的一份样本上测线程数，再测批次，最后将入选者与默认串行档复测。结果同时给出复测最快档和推荐档。可用 `--fixture DIR` 提供代表性样本，或用 `--files` 设定合成规模。项目初次启用和重新校准可测 `reconcile`，日常全范围维护可测 `clean`、`edit` 或 `add`。已知路径上的局部更新按变更范围处理。

```powershell
& $entry --root $project tune status
& $entry --root $project tune run --workload edit --files 2500 --values 1 2 4 8 --repeats 4
& $entry --root $project tune run --workload edit --files 2500 --vary io_batch_files --base-io-workers 4 --values 16 32 64 128
& $entry --root $project panel maintain --io-workers 4 --io-batch-files 32
```

先测线程数，再把实测推荐的线程数填到下一轮的 `--base-io-workers`，固定它来比较批次。默认用合成样本，也可用 `--fixture DIR` 指定代表性的样本目录，复制其按忽略规则和面板边界纳入的普通文件。样本副本会添加一个校准文件。五种工作负载分别模拟普通建库（`build`）、项目基线（`reconcile`）、无改动的面板维护（`clean`）、修改一个同大小文件后的维护（`edit`）和新增一个文件后的维护（`add`）。后两种测的是面板维护，不能代替按已知路径执行 `project update` 的实测。

每轮使用同卷的隔离副本，固定内容、分析模块、上限和旧代际，并轮换档位测试顺序。结果给出每次耗时、CPU 时间、峰值内存及与串行参考不同的产物。参与选择的档位须在每次测量通过证据对拍。与最快档相差 5% 以内时优先选用较少的线程和较小的批次。`--max-peak-mib` 可按实测峰值筛选档位。夹具复制结束后开始计时，结果反映复制后的磁盘缓存状态。

加 `--apply` 会保存当轮验证通过的推荐，文件存于当前用户的本地状态目录。`build` 和 `ensure --rebuild` 共用构建档，`panel maintain` 读取维护档。`tune status` 显示档位和用于测量的工作负载。档位按本机、工作区、卷和 Python 运行环境匹配。可以用命令行覆盖档位，或用 `tune reset --scope maintain` 恢复维护默认值。

按路径局部更新会复用已有记录，并发扫描带来的收益可能很小。后台 `project start` 的工作进程使用默认读取参数。校准不会设置处理器频率、占满所有逻辑线程或强制限制进程内存。[推荐档、最快档和校准成本](benchmarks.md#本机调参)可以分别核对。

精简打包时可省略 `wsidx_core/commands/tune.py`。手工传入执行参数的能力由执行模块提供。
