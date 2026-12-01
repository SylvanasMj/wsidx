# wsidx · 结构体索引

给 AI 编程助手用的本地工作区索引。AI 接手项目时，可以先看入口和文件位置，再查改动会影响哪些文件，最后按需展开一行原文核对。

Local workspace indexing for AI coding assistants. Find project entry points, trace file references, and retrieve the exact source evidence on demand.

## 跑一次示例

在仓库目录打开终端，使用 Python 3.10 或更新版本。示例包含三个文件，`app.py` 调用 `checkout.py`，后者从 `pricing.py` 导入计价函数。

```text
python wsidx.py --root examples/checkout project enable --storage sqlite
python wsidx.py --root examples/checkout panel ask refs pricing.py --brief
```

简报会列出 `checkout.py:1` 和展开编号。PowerShell 下可以直接拿简报里的目标和代际，展开这一条引用。

```powershell
$route = (python wsidx.py --root examples/checkout panel ask refs pricing.py --brief | ConvertFrom-Json).routes[0]
python wsidx.py --root examples/checkout panel expand refs $route.target --generation $route.generation_id --item 1 --occurrence 1
```

原文是 `from pricing import apply_tax`。接入 MCP 后，AI 也可以查询同一份索引，用文件路径和编号取回同一行证据。

## 用在自己的项目里

- **接手项目**。查看入口、配置和测试线索。可以从总面板查文件，也可以指定一个子面板钻进去。
- **改动前后**。按文件查直接引用或两层影响。简报给出位置和证据编号，需要时再展开原文。过期、候选和结果截断都有状态提示。
- **持续维护**。子面板维护各自的范围。SQLite 可以提交指定路径的增量，Windows 可启用后台自动更新。索引保存在对应工作区的 `.wsidx/`。

CLI 自带 [使用手册](docs/usage.md)。AI 客户端可选用 [只读 MCP 插件](docs/usage.md#可选的只读-mcp-插件)，连接时把 `--root` 指到需要查询的项目。固定文本查找会用到 `rg`。索引在本机生成，客户端接收所请求的证据。

当前验证集中在 Windows 和 Python 项目。文件级引用需要结合覆盖状态判断，业务结果由项目自己的测试验证。Windows 上整目录更新遇到 `.cmd` 文件时可能中断，可以用明确的变动路径更新。

## 回归测试

```text
python -m unittest discover -s tests -v
```

PDF 文字层读取是可选功能。随包的 `pypdf` 与 `typing_extensions` wheel 保留了各自的许可证。
