"""File extension classification and bounded human-readable summaries."""

import hashlib
import os
import re


# ── 会进清单、但 ★ 不读正文（当二进制处理，避免无谓 IO）
BINARY_EXT = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico",
    ".zip", ".7z", ".rar", ".gz", ".tar", ".whl", ".exe", ".dll", ".so", ".dylib",
    ".pyc", ".pyd", ".bin", ".dat", ".rep", ".pak", ".etl", ".pcapng",
    ".mp4", ".webm", ".woff", ".woff2", ".ttf", ".db", ".sqlite",
}
DOC_EXT = {".md", ".txt", ".rst", ".log", ".diff", ".csv", ".tsv",
           ".docx", ".xlsx", ".pptx", ".pdf"}
CODE_EXT = {".py", ".ps1", ".sh", ".mjs", ".js", ".ts", ".java", ".c", ".h",
            ".cpp", ".hpp", ".cs", ".go", ".rs", ".rb", ".bat", ".cmd", ".sql",
            ".bms", ".yaml", ".yml", ".toml", ".ini", ".xml", ".json", ".jsonl"}


# ★ 清单里为每个文件抽一行「摘要」的上限
HEAD_CAP_MB = 1.0


def kind_of(ext):
    if ext in DOC_EXT:
        return "doc"
    if ext in CODE_EXT:
        return "code"
    if ext in BINARY_EXT:
        return "binary"
    return "other"


def manifest_record(relative, info):
    ext = os.path.splitext(relative)[1].lower()
    return {"path": relative, "size": info.st_size, "mtime": int(info.st_mtime),
            "mtime_ns": getattr(info, "st_mtime_ns", int(info.st_mtime * 1e9)),
            "ext": ext, "kind": kind_of(ext)}


def summarize(text, ext):
    """★ 抽一行「这是什么」—— ★ 优先 docstring 第一行；★ 正则要认 r\"\"\" / u\"\"\" 前缀
    （抄 `建工具索引.py` 修过的版本：旧正则漏带前缀的 docstring，14 条被填成编码声明 ✗✓）"""
    if not text:
        return ""
    if ext == ".py":
        m = re.search(r'^\s*(?:#\s*-\*-\s*coding[^\n]*\n)?\s*[rRuUbBfF]{0,2}"""(.*?)"""',
                      text, re.S)
        if m:
            for ln in m.group(1).strip().splitlines():
                if ln.strip():
                    return ln.strip()[:140]
    for ln in text.splitlines():
        s = ln.strip()
        if not s or s.startswith("```") or s.startswith("<!--"):
            continue
        return s.lstrip("#").strip()[:140]
    return ""


def add_plain_summary(record, text):
    if text is None:
        record["content_errors"] = {"summary": "read_text returned no text"}
        return
    record["head"] = summarize(text, record["ext"])
    record["lines"] = text.count("\n") + 1
    record["sha1"] = hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:16]


_RX_TEST_NAME = re.compile(r"(^|[_\-.])tests?([_\-.]|$)|测试|_selftest|selftest_|^test_|_test$",
                           re.I)
_EXT = {
    "doc": (".md", ".markdown", ".txt", ".rst", ".adoc"),
    "script": (".py", ".ps1", ".psm1", ".sh", ".bash", ".bat", ".cmd", ".js", ".mjs",
               ".ts", ".rb", ".pl", ".lua"),
    "schema": (".json", ".jsonl", ".yaml", ".yml", ".toml", ".xsd", ".proto"),
    "config": (".ini", ".cfg", ".conf", ".properties", ".env"),
    "artifact": (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico", ".bmp",
                 ".csv", ".tsv", ".log", ".zip", ".tar", ".gz", ".7z", ".pdf",
                 ".bin", ".dat", ".db", ".sqlite", ".wav", ".mp3", ".mp4", ".gpr",
                 ".pdb", ".dll", ".exe", ".so", ".dylib", ".whl"),
}
NODE_TYPE_RULES = {
    "test": "basename 命中测试命名模式（test_/_test/_selftest/测试/tests 目录）",
    "fixture": "路径段里出现 fixture（夹具目录约定）",
    "config": "扩展名 ∈ 配置类（.ini/.cfg/.conf/.properties/.env）",
    "schema": "扩展名 ∈ 结构化数据类（.json/.jsonl/.yaml/.yml/.toml/.xsd/.proto），或 basename 含 schema",
    "doc": "扩展名 ∈ 文档类（.md/.txt/.rst/.adoc）",
    "script": "扩展名 ∈ 源码/脚本类（.py/.ps1/.sh/.bat/.js/.ts/…）",
    "artifact": "扩展名 ∈ 产物/二进制/媒体类（.png/.csv/.log/.zip/.exe/…）",
    "file": "兜底：以上都不命中",
}


def node_type_of(rel):
    """★ 判节点类型（判据 ③-3）：**只看路径与扩展名**，不看正文、不看语义、不调模型 ✓

    返回 (type, rule_name)；rule_name 会作为 `derive_rule` 落进输出，
    ⇒ 任何一条判定都**可被复算**（把 rel 再喂一遍就得到同样结果）✓
    """
    p = rel.replace("\\", "/")
    base = os.path.basename(p).lower()
    ext = os.path.splitext(base)[1].lower()
    parts = [x.lower() for x in p.split("/")[:-1]]
    if _RX_TEST_NAME.search(base) or any(x in ("test", "tests", "__tests__") for x in parts):
        return "test", NODE_TYPE_RULES["test"]
    if any("fixture" in x for x in parts) or "fixture" in base:
        return "fixture", NODE_TYPE_RULES["fixture"]
    for t in ("config", "schema", "doc", "script", "artifact"):
        if ext in _EXT[t]:
            return t, NODE_TYPE_RULES[t]
    if "schema" in base:
        return "schema", NODE_TYPE_RULES["schema"]
    return "file", NODE_TYPE_RULES["file"]


__all__ = ("BINARY_EXT", "DOC_EXT", "CODE_EXT", "HEAD_CAP_MB", "kind_of", "summarize", "node_type_of")
