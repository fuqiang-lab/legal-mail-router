"""
本地法律库（D:\\LawData\\lawdb）— 法条检索与引用核验。

用途
----
LLM 分析法律文书时，引用法条必须来自本地法律库的真实文本，而不是模型凭记忆输出。
本模块把静态法条库暴露为若干「本地工具」（OpenAI function-calling 形状，与
``app/services/mcp_client.py`` 的 ``list_openai_tools`` 完全兼容），并额外提供
``verify_citation`` 供分析后的事后核验使用。

数据源
------
``root/_index.json``（约 6.28 MB 单行 JSON）::

    {"generated_at": "...", "total": 19736, "files": {
        "民法商法/中华人民共和国民法典.docx": {
            "title": "中华人民共和国民法典", "articles": 1260,
            "category": "民法商法", "md": "民法商法/中华人民共和国民法典.md", ...}}}

``root/<md>`` 为 markdown 正文，结构为 YAML front matter → ``# 法名`` →
``## 第N章`` → ``### 第N条`` + 段落。

三条硬约束
----------
1. **只读**：法律库是外部输入，本模块绝不写入该目录。
2. **不做全库正文扫描**：19,736 个文件不可能每次分析都遍历。标题索引常驻内存，
   正文按需读取并带 LRU 缓存；检索路径有打开文件数硬上限。
3. **同步、纯文件 I/O**：刻意不使用异步 MCP 会话 —— mcp SDK 的 anyio 任务组与
   Starlette ``BaseHTTPMiddleware`` 冲突（见 ``mcp_client.py`` 模块注释），
   本地工具必须绕开这条路径。

Docker
------
库不进镜像，通过 compose 只读挂载到 ``/app/lawdb``（见 ``docker-compose.yml``）。
容器以非 root 用户（uid 10001）运行，宿主目录需 ``a+rX``；``status()``
负责把「目录不存在 / 缺索引 / 权限不足」三类失败区分开并给出可操作提示。
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

INDEX_FILENAME = "_index.json"

# ── 检索预算：单次分析内的硬上限，防止检索把邮件处理拖慢 ──
MAX_SEARCH_FILES = 200          # 单次检索最多打开的正文文件数
MAX_SEARCH_FILES_PER_ANALYSIS = 400  # 分析会话内累计上限（由调用方维护计数）
MAX_BODY_BYTES = 200 * 1024     # 单文件最多读取的字节数
MAX_ARTICLE_CHARS = 1200        # 单条法条返回给模型的最大字符数
MAX_ARTICLES_PER_CALL = 10      # 单次批量取条上限
BODY_CACHE_SIZE = 64            # 正文 LRU 缓存容量

# 条号：支持阿拉伯数字、中文数字、以及「第120条之一」
_ARTICLE_HEADING_RE = re.compile(r"^###\s*第\s*([0-9零〇一二三四五六七八九十百千万两]+)\s*条(之[一二三四五六七八九十]+)?")
_CHAPTER_HEADING_RE = re.compile(r"^##\s+(.+)$")
_ARTICLE_NO_RE = re.compile(r"^\s*第\s*([0-9零〇一二三四五六七八九十百千万两]+)\s*条(之[一二三四五六七八九十]+)?\s*$")
_CITE_RE = re.compile(r"《([^》]{2,60})》\s*第\s*([0-9零〇一二三四五六七八九十百千万两]+)\s*条(之[一二三四五六七八九十]+)?")

# 中文数字 → 整数
_CN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
              "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_UNITS = {"十": 10, "百": 100, "千": 1000, "万": 10000}


def cn_to_int(text: str) -> int:
    """把「一百二十」「120」之类的条号数字转为整数；无法解析返回 0。"""
    text = (text or "").strip()
    if not text:
        return 0
    if text.isdigit():
        try:
            return int(text)
        except ValueError:
            return 0
    total, section, number = 0, 0, 0
    for ch in text:
        if ch in _CN_DIGITS:
            number = _CN_DIGITS[ch]
        elif ch in _CN_UNITS:
            unit = _CN_UNITS[ch]
            if unit == 10000:
                section = (section + number) * unit
                total += section
                section = 0
            else:
                section += (number or 1) * unit
            number = 0
        else:
            return 0
    return total + section + number


def normalize_article_no(text: str) -> str:
    """把条号归一化为「第三百零一条」形式（保留「之一」后缀），用于比较。

    ``第120条`` / ``第一百二十条`` / ``第 120 条之一`` 均归一化为同一规范形式。
    无法解析时原样返回去空白的字符串。
    """
    raw = re.sub(r"\s+", "", text or "")
    # 模型常直接给裸数字（"301"），补成「第301条」再解析
    if raw.isdigit():
        raw = f"第{raw}条"
    m = _ARTICLE_NO_RE.match(raw)
    if not m and raw and all(ch in _CN_DIGITS or ch in _CN_UNITS for ch in raw):
        # 裸中文数字（"三百零一"）同样补成规范形态，避免调用方漏写「第」「条」就核验失败
        raw = f"第{raw}条"
        m = _ARTICLE_NO_RE.match(raw)
    if not m:
        return re.sub(r"\s+", "", text or "")
    num = cn_to_int(m.group(1))
    suffix = m.group(2) or ""
    if not num:
        return re.sub(r"\s+", "", text or "")
    return f"第{num}条{suffix}"


def _strip_title(name: str) -> str:
    """去掉《》、空白与常见前缀，得到用于匹配的裸标题。"""
    s = (name or "").strip()
    s = re.sub(r"\s+", "", s)
    for ch in "《》〈〉「」『』":
        s = s.replace(ch, "")
    return s


@dataclass(frozen=True)
class LawEntry:
    """索引中的一部法规。"""
    title: str
    category: str
    articles: int
    md: str          # 相对 root 的 markdown 路径
    source: str      # 索引里的原始 key，便于排查

    @property
    def key(self) -> str:
        return _strip_title(self.title)


class LawDB:
    """本地法律库访问入口。线程安全（索引与缓存均加锁）。"""

    def __init__(self, root: str | os.PathLike | None = None):
        if root is None or str(root).strip() == "":
            from app.settings import LDR_LAW_MD_DIR
            root = LDR_LAW_MD_DIR
        self.root = Path(root).expanduser()
        self._lock = threading.RLock()
        self._entries: list[LawEntry] | None = None
        self._by_title: dict[str, list[LawEntry]] | None = None
        self._index_sig: tuple[int, int] | None = None
        self._index_meta: dict[str, Any] = {}
        self._load_error: str = ""
        self._body_cache: dict[tuple[str, float], list[str]] = {}
        self._body_order: list[tuple[str, float]] = []
        # 每次分析会话的检索预算（由调用方通过 new_session() 重置）
        self._search_files_used = 0

    # ── 状态 ──────────────────────────────────────────────

    def status(self) -> dict:
        """返回可 JSON 序列化的可用性报告，供设置页「检测法律库」使用。

        失败原因分三类，文案直接可操作（Docker 部署最常见的是权限与漏挂载）。
        """
        info = {
            "available": False,
            "root": str(self.root),
            "reason": "",
            "total": 0,
            "titles": 0,
            "categories": 0,
            "generated_at": "",
        }
        if not self.root.exists():
            info["reason"] = (
                f"法律库目录不存在: {self.root}；"
                f"Docker 部署请确认 docker-compose.yml 已把宿主法律库挂载到该路径"
            )
            return info
        if not self.root.is_dir():
            info["reason"] = f"配置的路径不是目录: {self.root}"
            return info
        index_path = self.root / INDEX_FILENAME
        if not index_path.exists():
            info["reason"] = f"目录存在但缺少索引文件 {INDEX_FILENAME}: {self.root}"
            return info
        try:
            self._ensure_index()
        except PermissionError as e:
            info["reason"] = (
                f"权限不足: {e}；容器以 uid 10001 运行，"
                f"宿主目录需 chmod -R a+rX 或 chown -R 10001:10001"
            )
            return info
        except Exception as e:  # noqa: BLE001 — 状态接口不应抛出
            info["reason"] = f"索引加载失败: [{type(e).__name__}] {str(e)[:200]}"
            return info
        if self._load_error:
            info["reason"] = self._load_error
            return info
        entries = self._entries or []
        info.update(
            available=True,
            total=len(entries),
            titles=len(self._by_title or {}),
            categories=len({e.category for e in entries if e.category}),
            generated_at=str(self._index_meta.get("generated_at") or ""),
        )
        return info

    @property
    def available(self) -> bool:
        try:
            self._ensure_index()
        except Exception:  # noqa: BLE001
            return False
        return not self._load_error and bool(self._entries)

    # ── 索引 ──────────────────────────────────────────────

    def _ensure_index(self) -> None:
        """惰性加载索引；索引文件 mtime/size 变化时自动重载（宿主重新生成库后免重启）。"""
        index_path = self.root / INDEX_FILENAME
        try:
            st = index_path.stat()
        except FileNotFoundError:
            self._load_error = f"索引文件不存在: {index_path}"
            return
        except PermissionError as e:
            self._load_error = f"索引文件不可读: {index_path}（{e}）"
            raise
        sig = (st.st_mtime_ns, st.st_size)
        with self._lock:
            if self._entries is not None and self._index_sig == sig:
                return
            try:
                with index_path.open("r", encoding="utf-8") as f:
                    raw = json.load(f)
            except PermissionError as e:
                self._load_error = f"索引文件不可读: {index_path}（{e}）"
                raise
            except (json.JSONDecodeError, OSError) as e:
                self._load_error = f"索引文件解析失败: [{type(e).__name__}] {str(e)[:200]}"
                return

            files = raw.get("files") if isinstance(raw, dict) else None
            if not isinstance(files, dict):
                self._load_error = f"索引结构异常（缺少 files 对象）: {index_path}"
                return

            entries: list[LawEntry] = []
            by_title: dict[str, list[LawEntry]] = {}
            for key, meta in files.items():
                if not isinstance(meta, dict) or not meta.get("ok", True):
                    continue
                md = str(meta.get("md") or "").strip()
                title = str(meta.get("title") or "").strip()
                if not md or not title:
                    continue
                entry = LawEntry(
                    title=title,
                    category=str(meta.get("category") or ""),
                    articles=int(meta.get("articles") or 0),
                    md=md,
                    source=key,
                )
                entries.append(entry)
                by_title.setdefault(entry.key, []).append(entry)

            # 同名法规（修订版本）取条数最多者优先，避免引用到废止版
            for group in by_title.values():
                group.sort(key=lambda e: (-e.articles, e.md))

            self._entries = entries
            self._by_title = by_title
            self._index_sig = sig
            self._load_error = ""
            self._index_meta = {k: raw.get(k) for k in ("generated_at", "source_root", "total", "ok", "failed")}
            self._body_cache.clear()
            self._body_order.clear()
            logger.info(
                "本地法律库已加载：%d 个文件 / %d 个唯一法规标题（%s）",
                len(entries), len(by_title), self.root,
            )

    def reload(self) -> dict:
        """强制重新加载索引（索引 mtime 未变也重载），返回状态。"""
        with self._lock:
            self._entries = None
            self._index_sig = None
        return self.status()

    # ── 法规名解析 ────────────────────────────────────────

    def resolve_title(self, name: str) -> list[LawEntry]:
        """把模型给出的法规名解析为候选条目（最贴合者在前）。

        依次尝试：精确匹配 → 去《》/空白 → 去「中华人民共和国」前缀 →
        完整标题包含关系（唯一命中才采用）。
        """
        self._ensure_index()
        by_title = self._by_title or {}
        key = _strip_title(name)
        if not key:
            return []

        if key in by_title:
            return list(by_title[key])

        short = key[len("中华人民共和国"):] if key.startswith("中华人民共和国") else ""
        if short and short in by_title:
            return list(by_title[short])
        if not key.startswith("中华人民共和国") and ("中华人民共和国" + key) in by_title:
            return list(by_title["中华人民共和国" + key])

        # 包含关系：仅在结果唯一时采用，避免「民法典」误配到一堆地方性法规
        contains = [e for k, group in by_title.items() if key in k for e in group]
        if len(contains) == 1:
            return contains
        if contains:
            contains.sort(key=lambda e: (-e.articles, len(e.key)))
            best = contains[0]
            if best.key == key or len(contains) == 1:
                return [best]
        return []

    # ── 正文读取 ──────────────────────────────────────────

    def _body_lines(self, entry: LawEntry) -> list[str]:
        """读取并缓存某部法规的正文行（按 (相对路径, mtime) 键缓存）。"""
        target = self._safe_path(entry.md)
        try:
            st = target.stat()
        except FileNotFoundError:
            raise FileNotFoundError(f"法律库文件缺失: {entry.md}") from None
        key = (entry.md, st.st_mtime)
        with self._lock:
            cached = self._body_cache.get(key)
            if cached is not None:
                return cached
        text = target.read_text(encoding="utf-8", errors="replace")
        lines = text.split("\n")
        with self._lock:
            self._body_cache[key] = lines
            self._body_order.append(key)
            while len(self._body_order) > BODY_CACHE_SIZE:
                old = self._body_order.pop(0)
                self._body_cache.pop(old, None)
        return lines

    def _safe_path(self, rel: str) -> Path:
        """拼接并校验路径仍位于 root 之内（防索引被篡改后路径穿越）。"""
        root = self.root.resolve()
        target = (root / rel).resolve()
        if target != root and root not in target.parents:
            raise ValueError(f"法律库路径越界: {rel}")
        return target

    # ── 取条 ──────────────────────────────────────────────

    def get_articles(self, law_title: str, article_nos: list[str]) -> dict:
        """按法规名 + 条号列表取条文原文。

        返回 ``{"ok": bool, "title", "category", "articles": {"第N条": 原文},
        "missing": [...], "message"}``；失败时 ``message`` 以 ``ERROR:`` 开头。
        """
        entries = self.resolve_title(law_title)
        if not entries:
            return self._err(f"ERROR: 本地法律库未收录法规「{law_title}」。请勿凭记忆引用，改用其他已核验来源或标注待人工核验。")
        entry = entries[0]

        want: list[str] = []
        for raw in (article_nos or [])[:MAX_ARTICLES_PER_CALL]:
            norm = normalize_article_no(str(raw))
            if norm and norm not in want:
                want.append(norm)
        if not want:
            return self._err("ERROR: 未指定条号（article_no/article_nos 不能为空）。")

        try:
            lines = self._body_lines(entry)
        except FileNotFoundError as e:
            return self._err(f"ERROR: {e}")
        except PermissionError as e:
            return self._err(f"ERROR: 法律库文件无读取权限（{e}）。请联系运维调整宿主目录权限。")

        found: dict[str, str] = {}
        missing: list[str] = []
        current_no = ""
        buf: list[str] = []
        scan = {n: n for n in want}
        for line in lines:
            m = _ARTICLE_HEADING_RE.match(line)
            if m:
                if current_no and current_no in scan:
                    found[current_no] = _join_article(buf)
                num = cn_to_int(m.group(1))
                suffix = m.group(2) or ""
                current_no = f"第{num}条{suffix}" if num else ""
                buf = []
                continue
            if line.startswith("## ") and current_no:
                if current_no in scan:
                    found[current_no] = _join_article(buf)
                current_no, buf = "", []
                continue
            if current_no:
                buf.append(line)
        if current_no and current_no in scan:
            found[current_no] = _join_article(buf)

        for n in want:
            if n not in found:
                missing.append(n)

        header = f"法规：{entry.title}（{entry.category or '未分类'}，共{entry.articles}条）"
        if not found:
            return {
                "ok": False,
                "title": entry.title,
                "category": entry.category,
                "articles": {},
                "missing": missing,
                "message": (
                    f"ERROR: 《{entry.title}》中未找到 {'、'.join(missing)}。"
                    f"该法规在本地法律库中有 {entry.articles} 条，请核对条号后重试；"
                    f"若法规已修订，条号可能已变化，禁止凭记忆引用。"
                ),
            }
        return {
            "ok": True,
            "title": entry.title,
            "category": entry.category,
            "articles": found,
            "missing": missing,
            "message": header,
        }

    def verify_citation(self, law_title: str, article_no: str) -> dict:
        """核验单条引用，供分析后事后检查使用。

        返回 ``{"found": bool, "title": "", "article": "第N条", "text": "", "reason": ""}``。
        """
        norm = normalize_article_no(article_no)
        if not norm:
            return {"found": False, "title": "", "article": "", "text": "", "reason": "条号无法解析"}
        try:
            result = self.get_articles(law_title, [norm])
        except Exception as e:  # noqa: BLE001 — 核验失败不应中断分析
            return {"found": False, "title": law_title, "article": norm, "text": "",
                    "reason": f"{type(e).__name__}: {str(e)[:120]}"}
        if not result.get("ok"):
            return {
                "found": False,
                "title": result.get("title") or law_title,
                "article": norm,
                "text": "",
                "reason": "本地法律库未收录该法规或条号",
            }
        text = (result.get("articles") or {}).get(norm, "")
        if not text:
            return {"found": False, "title": result.get("title") or law_title,
                    "article": norm, "text": "", "reason": "本地法律库未收录该条"}
        return {"found": True, "title": result.get("title") or law_title,
                "article": norm, "text": text, "reason": ""}

    # ── 检索 ──────────────────────────────────────────────

    def search_law(self, keyword: str, limit: int = 5) -> list[dict]:
        """按法规名检索（仅标题索引，不读正文，开销极小）。"""
        self._ensure_index()
        key = _strip_title(keyword)
        if not key:
            return []
        limit = max(1, min(int(limit or 5), 20))
        by_title = self._by_title or {}
        scored: list[tuple[int, LawEntry]] = []
        for k, group in by_title.items():
            if key in k:
                score = 0 if k == key else (1 if k.startswith(key) else 2)
                scored.append((score, group[0]))
        scored.sort(key=lambda x: (x[0], -x[1].articles))
        return [self._entry_brief(e) for _s, e in scored[:limit]]

    def search_article(self, keyword: str, limit: int = 5) -> dict:
        """按关键词全文检索法条（按需读文件，受打开文件数上限保护）。

        检索顺序：先扫条数最多的常引法规，命中即停；超出预算时明确告知范围被截断。
        """
        self._ensure_index()
        kw = (keyword or "").strip()
        if len(kw) < 2:
            return {"ok": False, "hits": [], "scanned": 0,
                    "message": "ERROR: 关键词至少 2 个字符。"}
        limit = max(1, min(int(limit or 5), 10))

        remaining = MAX_SEARCH_FILES_PER_ANALYSIS - self._search_files_used
        budget = max(0, min(MAX_SEARCH_FILES, remaining))
        if budget <= 0:
            return {"ok": False, "hits": [], "scanned": 0,
                    "message": "ERROR: 本次分析的检索次数已用尽，请改用 lawdb_get_article 按条号精确取条。"}

        # 召回优先：标题含关键词的法规先扫，其余按条数降序（民法典等基本法条文覆盖广）
        key = _strip_title(kw)
        named = [e for e in (self._entries or []) if key in e.key]
        named_ids = {id(e) for e in named}
        rest = [e for e in (self._entries or []) if id(e) not in named_ids]
        named.sort(key=lambda e: (-e.articles, len(e.key)))
        rest.sort(key=lambda e: (-e.articles, len(e.key)))
        entries = named + rest
        hits: list[dict] = []
        scanned = 0
        truncated = False
        for entry in entries:
            if scanned >= budget or len(hits) >= limit:
                truncated = scanned >= budget
                break
            try:
                lines = self._body_lines(entry)
            except (FileNotFoundError, PermissionError, ValueError, OSError):
                continue
            scanned += 1
            current_no, buf, chapter = "", [], ""
            for line in lines:
                cm = _CHAPTER_HEADING_RE.match(line)
                if cm:
                    chapter = cm.group(1).strip()
                    continue
                am = _ARTICLE_HEADING_RE.match(line)
                if am:
                    if current_no and kw in "".join(buf):
                        hits.append({
                            "title": entry.title,
                            "category": entry.category,
                            "article": current_no,
                            "chapter": chapter,
                            "excerpt": _excerpt("".join(buf), kw),
                        })
                        if len(hits) >= limit:
                            break
                    num = cn_to_int(am.group(1))
                    current_no = f"第{num}条{am.group(2) or ''}" if num else ""
                    buf = []
                    continue
                if current_no:
                    buf.append(line)
            else:
                if current_no and kw in "".join(buf) and len(hits) < limit:
                    hits.append({
                        "title": entry.title,
                        "category": entry.category,
                        "article": current_no,
                        "chapter": chapter,
                        "excerpt": _excerpt("".join(buf), kw),
                    })
                continue
            if len(hits) >= limit:
                break

        self._search_files_used += scanned
        msg = f"已扫描 {scanned} 部法规，命中 {len(hits)} 条。"
        if truncated and len(hits) < limit:
            msg += "（已达单次扫描上限，检索范围被截断，建议用更精确的关键词或直接按条号取条。）"
        return {"ok": bool(hits), "hits": hits, "scanned": scanned, "message": msg}

    def new_session(self) -> None:
        """重置单次分析的检索预算（每次分析开始时调用）。"""
        self._search_files_used = 0

    # ── 本地工具（OpenAI function-calling 形状） ──────────

    def list_openai_tools(self) -> list[dict]:
        """返回 tool 定义列表，结构与 MCPClient.list_openai_tools() 完全一致。"""
        return [
            {
                "type": "function",
                "function": {
                    "name": "lawdb_get_article",
                    "description": "从本地法律库按「法规名 + 条号」取一条法条原文。引用任何法条前必须调用本工具取得原文。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "law_title": {"type": "string", "description": "法规全名，如「中华人民共和国民法典」「中华人民共和国行政处罚法」"},
                            "article_no": {"type": "string", "description": "条号，如「第三百零一条」或「301」"},
                        },
                        "required": ["law_title", "article_no"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "lawdb_get_articles",
                    "description": "从本地法律库按「法规名 + 多个条号」批量取法条原文，一次最多 10 条。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "law_title": {"type": "string", "description": "法规全名"},
                            "article_nos": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "条号列表，如 [\"第一条\", \"第二十条\"]",
                            },
                        },
                        "required": ["law_title", "article_nos"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "lawdb_search_law",
                    "description": "按关键词检索本地法律库中的法规名称，返回法规全名、类别与条数（不读正文，很快）。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "keyword": {"type": "string", "description": "法规名关键词，如「行政处罚」「劳动合同」"},
                            "limit": {"type": "integer", "description": "返回条数上限，默认 5", "default": 5},
                        },
                        "required": ["keyword"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "lawdb_search_article",
                    "description": "按关键词全文检索本地法律库中的法条，返回「法规名 + 条号 + 摘录」。用于只记得内容不记得条号的情况。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "keyword": {"type": "string", "description": "条文关键词，至少 2 个字符"},
                            "limit": {"type": "integer", "description": "返回条数上限，默认 5", "default": 5},
                        },
                        "required": ["keyword"],
                    },
                },
            },
        ]

    def call(self, name: str, args: dict) -> str:
        """执行一个本地工具，返回文本化结果（与 MCPClient.call 约定一致）。

        失败不抛异常，返回以 ``ERROR:`` 开头的消息，让模型继续完成任务。
        """
        args = args if isinstance(args, dict) else {}
        try:
            if name == "lawdb_get_article":
                return self._render(self.get_articles(
                    str(args.get("law_title") or args.get("law") or ""),
                    [str(args.get("article_no") or args.get("article") or "")],
                ))
            if name == "lawdb_get_articles":
                nos = args.get("article_nos") or args.get("articles") or []
                if isinstance(nos, str):
                    nos = [nos]
                return self._render(self.get_articles(
                    str(args.get("law_title") or args.get("law") or ""),
                    [str(n) for n in nos],
                ))
            if name == "lawdb_search_law":
                hits = self.search_law(str(args.get("keyword") or ""), int(args.get("limit") or 5))
                if not hits:
                    return "本地法律库未检索到匹配的法规名称。可换关键词，或直接用 lawdb_search_article 按内容检索。"
                return "\n".join(
                    f"- {h['title']}（{h['category'] or '未分类'}，{h['articles']}条）" for h in hits
                )
            if name == "lawdb_search_article":
                res = self.search_article(str(args.get("keyword") or ""), int(args.get("limit") or 5))
                if not res.get("hits"):
                    return res.get("message") or "本地法律库未检索到匹配条文。"
                body = "\n".join(
                    f"- 《{h['title']}》{h['article']}（{h['chapter']}）：{h['excerpt']}"
                    for h in res["hits"]
                )
                return f"{res.get('message', '')}\n{body}"
            return f"ERROR: 未知的本地法律库工具「{name}」。"
        except Exception as e:  # noqa: BLE001 — 工具失败不应中断分析
            logger.warning("本地法律库工具「%s」调用异常: [%s] %s", name, type(e).__name__, str(e)[:200])
            return f"ERROR: 本地法律库工具「{name}」调用失败: [{type(e).__name__}] {str(e)[:200]}"

    # ── 内部工具 ──────────────────────────────────────────

    def _render(self, result: dict) -> str:
        """把 get_articles 的结构化结果渲染成给模型看的文本。"""
        if not result.get("ok"):
            return str(result.get("message") or "ERROR: 取条失败。")
        lines = [str(result.get("message") or "")]
        for no, text in (result.get("articles") or {}).items():
            lines.append(f"条文：{no}")
            lines.append(f"原文：{text}")
            lines.append("")
        missing = result.get("missing") or []
        if missing:
            lines.append(f"未找到：{'、'.join(missing)}（本地法律库无此条，禁止凭记忆补写）")
        return "\n".join(lines).strip()

    @staticmethod
    def _entry_brief(e: LawEntry) -> dict:
        return {"title": e.title, "category": e.category, "articles": e.articles, "md": e.md}

    @staticmethod
    def _err(message: str) -> dict:
        return {"ok": False, "title": "", "category": "", "articles": {}, "missing": [], "message": message}


def _join_article(buf: list[str]) -> str:
    """把条文段落拼成一行，去除空行，截断到上限。"""
    text = "\n".join(l for l in buf if l.strip()).strip()
    if len(text) > MAX_ARTICLE_CHARS:
        text = text[:MAX_ARTICLE_CHARS] + "…（已截断）"
    return text


def _excerpt(text: str, keyword: str, width: int = 80) -> str:
    """截取关键词附近的片段。"""
    idx = text.find(keyword)
    if idx < 0:
        return text[: width * 2]
    start = max(0, idx - width)
    end = min(len(text), idx + len(keyword) + width)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(text) else ""
    return f"{prefix}{text[start:end]}{suffix}"


# ── 单例 ──────────────────────────────────────────────────

_instances: dict[str, LawDB] = {}
_instances_lock = threading.Lock()


def get_lawdb(root: str | os.PathLike | None = None) -> LawDB:
    """按 root 取（或建）进程内单例，避免每次分析重复加载 6.28 MB 索引。"""
    db = LawDB(root)
    key = str(db.root.resolve()) if db.root.exists() else str(db.root)
    with _instances_lock:
        inst = _instances.get(key)
        if inst is None:
            inst = db
            _instances[key] = inst
        return inst


def list_local_tools(root: str | os.PathLike | None = None) -> list[dict]:
    """返回本地法律库的 OpenAI tool 定义（库不可用时返回空列表）。"""
    db = get_lawdb(root)
    return db.list_openai_tools() if db.available else []


def resolve_lawdb_root(setting_value: str = "") -> str | None:
    """解析本地法律库根目录，返回可用目录字符串；不可用时返回 None。

    优先级：系统设置 lawdb_root（非空即覆盖）→ 环境变量 LDR_LAW_MD_DIR → BASE_DIR/lawdb
    （Docker 中即 /app/lawdb，由 compose 只读挂载宿主法律库）。
    目录不存在或不是目录时返回 None —— 调用方据此静默关闭法条核验，
    保证没部署法律库的机器照常运行邮件分析主流程。
    """
    candidates: list[Path] = []
    raw = (setting_value or "").strip()
    if raw:
        candidates.append(Path(raw).expanduser())
    try:
        from app.settings import LDR_LAW_MD_DIR  # 已包含 env 覆盖与 BASE_DIR 兜底
        candidates.append(Path(LDR_LAW_MD_DIR).expanduser())
    except Exception:  # noqa: BLE001 — 导入失败不应影响主流程
        env_root = os.getenv("LDR_LAW_MD_DIR")
        if env_root:
            candidates.append(Path(env_root).expanduser())

    for cand in candidates:
        try:
            if cand.is_dir():
                return str(cand)
        except OSError:
            continue
    return None
