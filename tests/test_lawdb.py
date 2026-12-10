"""
本地法律库（法条原文核验）— 纯逻辑单元测试。

全部使用临时构造的迷你语料库（临时目录 + _index.json + 两个 .md），
因此不依赖服务器上的真实法律库：没部署法律库的机器也能跑通。
"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

from app.services.lawdb import (
    LawDB,
    cn_to_int,
    get_lawdb,
    normalize_article_no,
    resolve_lawdb_root,
)
from app.services.llm_analyzer import (
    _CITE_PATTERN,
    _LAWDB_USAGE_INSTRUCTION,
    _append_note,
    _verify_lawdb_citations,
)

CIVIL_MD = """# 中华人民共和国民法典

## 第一编 总则

### 第一章 基本规定

### 第一条
为了保护民事主体的合法权益，制定本法。

### 第二条
民法调整平等主体的自然人、法人和非法人组织之间的人身关系和财产关系。

### 第三百零一条
处分共有的不动产或者动产以及对共有的不动产或者动产作重大修缮、变更性质或者用途的，应当经占份额三分之二以上的按份共有人或者全体共同共有人同意，但是共有人之间另有约定的除外。
"""

PENALTY_MD = """# 中华人民共和国行政处罚法

### 第一条
为了规范行政处罚的设定和实施，保障和监督行政机关有效实施行政管理，制定本法。

### 第五十一条
违法事实确凿并有法定依据，对公民处以二百元以下罚款的，可以当场作出行政处罚决定。
"""


@pytest.fixture()
def corpus(tmp_path):
    """构造迷你语料库，返回根目录字符串。

    索引格式与宿主真实法律库一致：``files`` 是以相对路径为 key 的对象。
    """
    law_dir = tmp_path / "lawdb"
    (law_dir / "民法典").mkdir(parents=True)
    (law_dir / "行政法").mkdir(parents=True)
    civil = law_dir / "民法典" / "中华人民共和国民法典.md"
    civil.write_text(CIVIL_MD, encoding="utf-8")
    penalty = law_dir / "行政法" / "中华人民共和国行政处罚法.md"
    penalty.write_text(PENALTY_MD, encoding="utf-8")
    index = {
        "total": 2,
        "ok": 2,
        "failed": 0,
        "generated_at": "2026-01-01T00:00:00",
        "files": {
            "民法典/中华人民共和国民法典.md": {
                "title": "中华人民共和国民法典",
                "category": "民法典",
                "articles": 3,
                "md": "民法典/中华人民共和国民法典.md",
                "ok": True,
            },
            "行政法/中华人民共和国行政处罚法.md": {
                "title": "中华人民共和国行政处罚法",
                "category": "行政法",
                "articles": 2,
                "md": "行政法/中华人民共和国行政处罚法.md",
                "ok": True,
            },
        },
    }
    (law_dir / "_index.json").write_text(
        json.dumps(index, ensure_ascii=False), encoding="utf-8"
    )
    return str(law_dir)


class TestNumberNormalization:
    def test_cn_to_int(self):
        assert cn_to_int("三百零一") == 301
        assert cn_to_int("一百二十") == 120
        assert cn_to_int("120") == 120
        assert cn_to_int("乱写") == 0

    def test_normalize_variants(self):
        assert normalize_article_no("第120条") == "第120条"
        assert normalize_article_no("第一百二十条") == "第120条"
        assert normalize_article_no("301") == "第301条"
        assert normalize_article_no("第 120 条之一") == "第120条之一"
        # 裸中文数字（无「第」「条」）也要能归一化，否则引用核验会漏判
        assert normalize_article_no("三百零一") == "第301条"

    def test_normalize_garbage(self):
        assert normalize_article_no("乱写") == "乱写"


class TestLawDBBasics:
    def test_status_reports_corpus(self, corpus):
        st = LawDB(corpus).status()
        assert st["available"] is True
        assert st["total"] == 2
        assert st["titles"] == 2
        assert st["reason"] == ""

    def test_missing_dir_degrades_silently(self, tmp_path):
        st = LawDB(str(tmp_path / "nope")).status()
        assert st["available"] is False
        assert st["reason"]

    def test_get_articles_by_cn_and_arabic_number(self, corpus):
        db = LawDB(corpus)
        res = db.get_articles("中华人民共和国民法典", ["第三百零一条"])
        assert res["ok"] is True
        assert "三分之二以上" in res["articles"]["第301条"]
        # 阿拉伯数字与中文数字必须指向同一条
        res2 = db.get_articles("民法典", ["301"])
        assert res2["articles"]["第301条"] == res["articles"]["第301条"]

    def test_unknown_law_is_error_not_exception(self, corpus):
        res = LawDB(corpus).get_articles("不存在的法", ["第一条"])
        assert res["ok"] is False
        assert res["message"].startswith("ERROR:")
        assert "未收录" in res["message"]

    def test_missing_article_is_error(self, corpus):
        res = LawDB(corpus).get_articles("中华人民共和国民法典", ["第九千条"])
        assert res["ok"] is False
        assert "第9000条" in res["message"]

    def test_verify_citation_true_false(self, corpus):
        db = LawDB(corpus)
        assert db.verify_citation("中华人民共和国民法典", "第三百零一条")["found"] is True
        assert db.verify_citation("中华人民共和国民法典", "301")["found"] is True
        assert db.verify_citation("中华人民共和国民法典", "第9000条")["found"] is False
        assert db.verify_citation("不存在的法", "第一条")["found"] is False

    def test_search_law_and_article(self, corpus):
        db = LawDB(corpus)
        assert db.search_law("行政处罚")[0]["title"] == "中华人民共和国行政处罚法"
        hits = db.search_article("处分共有的不动产")["hits"]
        assert hits and hits[0]["title"] == "中华人民共和国民法典"

    def test_path_traversal_blocked(self, corpus):
        db = LawDB(corpus)
        with pytest.raises(ValueError):
            db._safe_path("../../../etc/passwd")

    def test_tool_call_shapes(self, corpus):
        db = LawDB(corpus)
        names = {t["function"]["name"] for t in db.list_openai_tools()}
        assert names == {
            "lawdb_get_article", "lawdb_get_articles",
            "lawdb_search_law", "lawdb_search_article",
        }
        out = db.call("lawdb_get_article",
                      {"law_title": "中华人民共和国民法典", "article_no": "301"})
        assert "三分之二以上" in out
        assert db.call("lawdb_nope", {}).startswith("ERROR:")

    def test_search_budget_resets_per_session(self, corpus):
        db = LawDB(corpus)
        db._search_files_used = 10 ** 6  # 模拟预算耗尽
        assert "检索次数已用尽" in db.search_article("处分共有")["message"]
        db.new_session()
        assert db.search_article("处分共有")["hits"]


class TestResolveLawdbRoot:
    def test_existing_dir(self, corpus):
        assert resolve_lawdb_root(corpus) == corpus

    def test_missing_dir_returns_none(self, tmp_path, monkeypatch):
        monkeypatch.delenv("LDR_LAW_MD_DIR", raising=False)
        import app.settings as s
        monkeypatch.setattr(s, "LDR_LAW_MD_DIR", tmp_path / "definitely-missing")
        assert resolve_lawdb_root(str(tmp_path / "nope")) is None


class TestPostHocCitationCheck:
    """分析完成后的事后核验：查不到的要就地标注，查到的汇总成依据小节。"""

    def _out(self, ai, rd=None):
        return {
            "doc_type": "民事起诉状",
            "case_summary": "t",
            "ai_interpretation": ai,
            "revised_document": rd,
            "urgency": "medium",
            "key_date": None,
            "case_number": None,
            "involved_parties": "甲",
            "confidence": 0.8,
        }

    def test_pattern_only_matches_full_citations(self):
        m = _CITE_PATTERN.search("依据《中华人民共和国民法典》第三百零一条处理")
        assert m.group(1) == "中华人民共和国民法典"
        assert m.group(2) == "三百零一"

    def test_verified_citation_gets_reference_section(self, corpus):
        db = LawDB(corpus)
        out = _verify_lawdb_citations(
            self._out("依据《中华人民共和国民法典》第三百零一条，须三分之二以上同意。"), db)
        ai = out["ai_interpretation"]
        assert "【引用依据·本地核验】" in ai
        assert "第301条" in ai
        assert "⚠️" not in ai

    def test_unverified_citation_is_marked(self, corpus):
        db = LawDB(corpus)
        out = _verify_lawdb_citations(
            self._out("依据《中华人民共和国民法典》第9000条处理。"), db)
        assert "（⚠️ 本地法律库未收录，待人工核验）" in out["ai_interpretation"]

    def test_marked_and_reference_can_coexist(self, corpus):
        db = LawDB(corpus)
        out = _verify_lawdb_citations(
            self._out("依据《中华人民共和国民法典》第三百零一条；另据"
                      "《中华人民共和国民法典》第9000条。"), db)
        ai = out["ai_interpretation"]
        # 两条改动不能互相覆盖：既要有 ⚠️ 标注，也要有依据小节
        assert "第9000条（⚠️ 本地法律库未收录，待人工核验）" in ai
        assert "【引用依据·本地核验】" in ai

    def test_idempotent(self, corpus):
        db = LawDB(corpus)
        once = _verify_lawdb_citations(
            self._out("依据《中华人民共和国民法典》第9000条，另见第三百零一条。"), db)
        twice = _verify_lawdb_citations(dict(once), db)
        assert once["ai_interpretation"] == twice["ai_interpretation"]
        assert (once.get("revised_document") or "") == (twice.get("revised_document") or "")

    def test_no_citations_passthrough(self, corpus):
        db = LawDB(corpus)
        out = _verify_lawdb_citations(self._out("本文书无具体法条引用。"), db)
        assert out["ai_interpretation"] == "本文书无具体法条引用。"

    def test_unavailable_lawdb_passthrough(self, corpus):
        src = self._out("依据《中华人民共和国民法典》第9000条。")
        out = _verify_lawdb_citations(dict(src), None)
        assert out["ai_interpretation"] == src["ai_interpretation"]

    def test_revised_document_also_checked(self, corpus):
        db = LawDB(corpus)
        out = _verify_lawdb_citations(
            self._out("正文引用第三百零一条。",
                      "修改后：依据《中华人民共和国行政处罚法》第99999条处理。"), db)
        assert "（⚠️ 本地法律库未收录，待人工核验）" in out["revised_document"]

    def test_append_note_is_idempotent(self):
        note = "（⚠️ 测试）"
        once = _append_note("见《X法》第九千条，又见《X法》第九千条。", ["《X法》第九千条"], note)
        assert once.count(note) == 2
        assert _append_note(once, ["《X法》第九千条"], note) == once


class TestInstruction:
    def test_instruction_forbids_recall(self):
        assert "lawdb_get_article" in _LAWDB_USAGE_INSTRUCTION
        assert "严禁凭记忆" in _LAWDB_USAGE_INSTRUCTION

    def test_singleton_shared_per_root(self, corpus):
        assert get_lawdb(corpus) is get_lawdb(corpus)
