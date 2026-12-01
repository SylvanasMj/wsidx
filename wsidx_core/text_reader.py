"""Text decoding used by WSIDX index and query operations.

This module owns file-to-text behavior only. It does not emit diagnostics or
write to stdout/stderr.
"""

import io


def _text_ok(t):
    """★ 反污染守卫（判据 G-2）：解码结果**明显不像文本**就判"读不出"，**不给乱码** ✗✓

    ★ 量 = 替换符 U+FFFD 的**占比**（因为解码一律用 `errors="replace"`）✗
    ★ 门槛 0.2 的**依据**（`_r39_guard.py` 实测，见 `验收判据_第四期_目标29.md` §1）：
      现在能读的 UTF-8 文本 200 个 ⇒ max **0.1197**；目标日志 9 个 ⇒ 0.0408~**0.1349**；
      合成"BOM+二进制" ⇒ **0.5000** ⇒ 0.2 落在 **0.135 与 0.500 的空隙**里 ✓
    ★★ **边界**：它是**启发式**，不是分辨性证明 —— 以可打印 ASCII 为主的二进制
      **挡不住** ⇒ 本函数只声称"能挡住替换符密集的二进制" ✗
    """
    if not t:
        return None
    if t.count("\ufffd") / float(len(t)) > 0.2:
        return None
    return t


def read_at_most(stream, limit, size=None):
    """Use a known size as a read hint, including room to detect file growth."""
    if type(size) is not int or not 0 <= size < limit - 1:
        return stream.read(limit)
    data = stream.read(size + 1)
    if len(data) > size:
        data += stream.read(limit - len(data))
    return data


def read_text(path, cap_bytes=None, *, size=None):
    try:
        if cap_bytes:
            with io.open(path, "rb") as f:
                raw = read_at_most(f, cap_bytes, size)
        else:
            with io.open(path, "rb") as f:
                raw = f.read()
    except Exception:
        return None
    return decode_text(raw)


def decode_text(raw):
    # ★★ 2026-09-28（第 37 轮）：**BOM 必须判在二进制探测之前** ✗✓
    #   病因（读码确认）：原先二进制探测在前，而 **UTF-16LE 文本每隔一字节就是 `\x00`**
    #     ⇒ 被判成"二进制" ⇒ 返回 None ⇒ 无 sha1、无 head、**内容完全不参与建边** ✗
    #   影响面（`_r37_impact.py` 实测，火炬 5665 条）：**98 个带 BOM 的 UTF-16 文件被误杀**
    #     ⇒ 这是第 36 轮「`refs` 漏 8/88 = 9.1%」的**根因在更大尺度上的表现** ✗✓
    #   ★ 为什么"先认 BOM"是对的：**BOM 本身就是"这是文本"的强信号** ——
    #     一个开头写着 `\xff\xfe` 的文件**不可能**是二进制（那是 UTF-16LE 的法定开头）✓
    #   ★ 为什么**只认 BOM、不猜**：无 BOM 的 UTF-16 需要启发式（看 `\x00` 的分布），
    #     而启发式会误判真二进制 ⇒ ★ 宁可不知道，不要污染（协议 §2 原则 1）；
    #     火炬实测"无 BOM 的 UTF-16" = 0 个 ⇒ 不猜的代价为零 ✗
    #   ★ 为什么**不加 latin-1 兜底**：latin-1 永不失败、但解出的是**乱码**，
    #     而 `head` 是要给人/agent 看的摘要 ⇒ 乱码比"读不出"更糟 ✗✓
    #   ★ 为什么**不加 GBK**：GBK 文本现在走下面的 `errors="replace"`（"能读、有替换符"），
    #     不属于"读不出"；改了它会**动到原本能读的文件** ⇒ 违反判据 U-1（只许影响读不出的）✗
    #   ★ 判据：`验收判据_第四期_目标27.md` U-1/U-3/U-4/U-5；对照 PC-1（四文件夹具）✓
    if raw[:2] == b"\xff\xfe" or raw[:2] == b"\xfe\xff":
        _enc = "utf-16" if raw[:2] == b"\xff\xfe" else "utf-16-be"
        try:
            return _text_ok(raw.decode(_enc))
        except Exception:
            return None            # ★ 认了 BOM 却解不出来 ⇒ 照实说"读不出"，**不兜底** ✗
    # ★★ 2026-09-28（第 39 轮 · 判据 `验收判据_第四期_目标29.md`）：
    #   **UTF-8 BOM 也必须判在二进制探测之前** —— 第 37 轮修了 UTF-16，但漏了同一族这一类：
    #     「**UTF-8 BOM + 正文含 `\x00`**」的文件被下面的二进制探测拦下 ⇒ 火炬残留 **10 个** ✗✓
    #   ⇒ 修法：**有 BOM ⇒ 是文本**（与 UTF-16 那条同一理由），且**带反污染守卫** ✗
    #   ★★ 守卫的门槛是**量出来的**（`_r39_guard.py`，见判据 §1）：
    #     对照组（现在能读的 UTF-8 文本，200 个）替换符占比 max **0.1197**；
    #     目标 9 个日志 **0.0408~0.1349**；合成"BOM+二进制" **0.5000**
    #     ⇒ 门槛取 **0.2**（落在 0.135 与 0.500 的**空隙**里）✓
    #   ★★ **边界（比门槛本身重要）**：这个量是**启发式**，**不是分辨性证明** ——
    #     一个**以可打印 ASCII 为主**的二进制占比也会低 ⇒ **守不住**它 ✗
    #     ⇒ 本判据只声称"能挡住**替换符密集**的二进制"，**不**声称"能判所有二进制"✗
    #   ★ 为什么**不给无 BOM 路径**也加守卫：会动到**现在能读**的文件 ⇒ 违反判据 G-3 ✗
    # ★★ 2026-09-28（第 39 轮 · **判据 G-3 当场抓住了我**）：
    #   上面那版我写成 `if raw[:3] == b"\xef\xbb\xbf":` ⇒ **对所有 BOM 文件**都走守卫 ✗
    #   ⇒ 实测后果：夹具里一个 **占比 0.2126 的 BOM 文件**（旧版**本来能读**）
    #     被新守卫判成"读不出" ⇒ ★ **把"能读"改成了"读不出"** ⇒ 违反 G-3（只许影响读不出的）✗✓
    #   ⇒ 修正：**只有"旧版会拒"的那一类**（BOM **且** 前 4096 字节含 `\x00`）才走新分支；
    #     其余 BOM 文件**照旧**走下面的 `utf-8-sig` + `replace`（行为逐字节不变）✓
    #   ★ 教训：**加守卫时容易忘掉"守卫的作用域"** —— 守卫必须只作用在**新放行的那一类**上 ✗
    if raw[:3] == b"\xef\xbb\xbf" and b"\x00" in raw[:4096]:
        return _text_ok(raw.decode("utf-8-sig", errors="replace"))
    if b"\x00" in raw[:4096]:          # 二进制探测
        return None
    # ★ 2026-09-27 改 utf-8 → utf-8-sig（P3 判据 ④-d 实测暴露）：
    #   实测把 registry.json 写成**带 BOM** 的 UTF-8 后，`utf-8` 解码直接抛
    #   `Unexpected UTF-8 BOM` ⇒ 整个命令崩成未捕获异常 ✗✓
    #   而 Windows PowerShell 5.1 的 `Set-Content -Encoding utf8` **默认就写 BOM**
    #   ⇒ 用户/工具用 PS 存一下索引文件就可能触发 ⇒ 必须容忍 ✓
    #   `utf-8-sig` 对「有 BOM」和「无 BOM」都能正确解码，是安全的超集 ✓
    return raw.decode("utf-8-sig", errors="replace")


__all__ = ("_text_ok", "decode_text", "read_at_most", "read_text")
