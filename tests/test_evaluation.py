"""
تست‌های ماژول ارزیابی RAG (تولید سوال، بازبینی، متریک‌ها و harness)
قابل اجرا با pytest یا به‌صورت مستقیم: python tests/test_evaluation.py
"""

import json
import sys
import tempfile
from pathlib import Path

# محافظت از خروجی فارسی در کنسول‌های با کدپیش‌فرض غیر از UTF-8 (ویندوز)
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from evaluation.models import EvalQuestion, CATEGORIES
from evaluation.dataset import EvalDataset
from evaluation import metrics
from evaluation.runner import gold_targets, relevant_ranks, score_question, EvaluationRunner
from evaluation.question_generator import _parse_llm_questions, CHUNK_REF_PREFIX
from evaluation import review as review_ops


def _q(question="متن آزمایشی", category="article", **kwargs):
    defaults = dict(
        expected_doc_ids=["91"],
        expected_articles=["4"],
    )
    defaults.update(kwargs)
    return EvalQuestion(question=question, category=category, **defaults)


# ---------------------------------------------------------------------
# ۱. متریک‌ها
# ---------------------------------------------------------------------

def test_metrics_recall_and_rr():
    retrieved = ["c1", "c2", "c3", "c4", "c5"]
    gold = ["c3", "c9"]

    assert metrics.recall_at_k(retrieved, gold, 5) == 0.5  # c3 در ۵تا، c9 نه
    assert metrics.recall_at_k(retrieved, gold, 2) == 0.0
    assert metrics.reciprocal_rank(retrieved, gold) == 1 / 3
    assert metrics.reciprocal_rank(["x", "y"], gold) == 0.0
    assert metrics.hit_at_k(retrieved, gold, 3) is True
    assert metrics.hit_at_k(retrieved, ["zz"], 5) is False


def test_metrics_precision_and_ndcg():
    retrieved = ["c1", "c2", "c3"]
    gold = ["c2"]

    assert abs(metrics.precision_at_k(retrieved, gold, 3) - 1 / 3) < 1e-9
    # nDCG: اولین نتیجه مرتبط در رتبه ۲ → dcg = 1/log2(3)، idcg = 1/log2(2)
    expected = (1 / 1.5849625) / 1.0
    assert abs(metrics.ndcg_at_k(retrieved, gold, 3) - expected) < 1e-3
    assert metrics.ndcg_at_k(retrieved, [], 3) == 0.0
    assert metrics.mean_values([]) == 0.0
    assert metrics.mean_values([0.5, 1.0]) == 0.75


# ---------------------------------------------------------------------
# ۲. اهداف طلایی و امتیازدهی سؤال
# ---------------------------------------------------------------------

def test_gold_targets_and_relevance():
    q = _q(expected_chunk_ids=["chunk-1"], expected_articles=["4", "5"])
    targets = gold_targets(q)
    assert ("chunk", "chunk-1") in targets
    assert ("doc", "91", "4") in targets
    assert ("doc", "91", "5") in targets

    chunk_match_article = {"chunk_id": "other", "document_source_id": "91", "article_number": "4"}
    chunk_match_chunkid = {"chunk_id": "chunk-1", "document_source_id": "999", "article_number": None}
    chunk_miss = {"chunk_id": "x", "document_source_id": "91", "article_number": "7"}

    ranks = relevant_ranks([chunk_miss, chunk_match_article, chunk_match_chunkid], targets)
    assert ranks == [2, 3]


def test_score_question_doc_level():
    q = _q(expected_articles=[])  # فقط سطح سند
    chunks = [
        {"chunk_id": "a", "document_source_id": "91", "article_number": "1"},
        {"chunk_id": "b", "document_source_id": "91", "article_number": "2"},
    ]
    record = score_question(q, chunks, (1, 5))
    assert record["has_gold"] is True
    assert record["n_targets"] == 1
    assert record["recall@1"] == 1.0
    assert record["rr"] == 1.0

    # سؤالی که سندش در نتایج نیست → صفر
    other = [{"chunk_id": "z", "document_source_id": "92", "article_number": "1"}]
    record2 = score_question(q, other, (1, 5))
    assert record2["recall@1"] == 0.0
    assert record2["first_relevant_rank"] is None


def test_score_question_without_gold():
    q = EvalQuestion(question="سؤال بدون برچسب", category="insufficiency")
    record = score_question(q, [{"chunk_id": "a"}], (5,))
    assert record["has_gold"] is False


# ---------------------------------------------------------------------
# ۳. مخزن دیتاست
# ---------------------------------------------------------------------

def test_dataset_roundtrip_and_dedup():
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "questions.jsonl"
        ds = EvalDataset(path)
        q1 = _q(question="ماده ۴ چه شرایطی دارد؟")
        q2 = _q(question="شرایط کلی افزایش سرمایه چیست؟", category="conceptual", expected_articles=[])

        assert ds.add(q1) is True
        assert ds.add(q2) is True
        # همان متن با فاصله/نقطه‌ی اضافی → تکراری
        dup = _q(question="ماده ۴ چه شرایطی دارد؟ ")
        assert ds.add(dup) is False

        ds.save()
        assert path.exists()

        ds2 = EvalDataset(path)
        assert ds2.get(q1.id) is not None
        assert len(ds2.list_questions()) == 2

        # به‌روزرسانی و آمار
        ds2.update(q1.id, status="approved", reviewer="tester")
        ds2.save()
        ds3 = EvalDataset(path)
        assert ds3.get(q1.id).status == "approved"
        stats = ds3.stats()
        assert stats["total"] == 2
        assert stats["by_status"]["approved"] == 1
        assert stats["with_gold_labels"] == 2


def test_dataset_finds_stale_lines():
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "questions.jsonl"
        path.write_text('{"invalid json}\n' + json.dumps(_q().to_dict(), ensure_ascii=False) + "\n", encoding="utf-8")
        ds = EvalDataset(path)  # خط خراب باید نادیده گرفته شود
        assert len(ds.list_questions()) == 1


# ---------------------------------------------------------------------
# ۴. تجزیه‌ی خروجی LLM
# ---------------------------------------------------------------------

def test_parse_llm_questions_messy_output():
    ref_map = {"C1": {"chunk_id": "chunk-1", "article_number": "4", "content": "متن"}}
    raw = """
بفرمایید، این هم خروجی:
```json
{"questions": [
  {"category": "article", "chunk_ref": "C1", "question": "ماده ۴ چه شرایطی دارد؟", "expected_answer": "ج", "citation": "سند ۹۱ ماده ۴"},
  {"category": "unknown_category", "chunk_ref": "C1", "question": "رد شود"},
  {"category": "conceptual", "chunk_ref": null, "question": "هدف کلی چیست؟"}
]}
```
"""
    parsed = _parse_llm_questions(raw, "91", ref_map, ["article", "conceptual"])
    assert len(parsed) == 2
    assert parsed[0]["chunk"]["chunk_id"] == "chunk-1"
    assert parsed[1]["chunk"] is None

    # خروجی کاملاً بی‌ربط
    assert _parse_llm_questions("متن بدون JSON", "91", ref_map, ["article"]) == []


# ---------------------------------------------------------------------
# ۵. گردش کار بازبینی
# ---------------------------------------------------------------------

def test_review_workflow():
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "questions.jsonl"
        ds = EvalDataset(path)
        q = _q(question="سؤال پیش‌نویس", source="llm_generated")
        q.status = "llm_generated"
        ds.add(q)
        ds.save()

        pending = review_ops.list_pending(ds)
        assert len(pending) == 1

        review_ops.approve(ds, q.id, reviewer="reviewer1")
        ds.save()
        assert ds.get(q.id).status == "approved"
        assert ds.get(q.id).reviewer == "reviewer1"
        assert review_ops.list_pending(ds) == []

        # ویرایش فیلدها
        updated = review_ops.edit_question(ds, q.id, expected_articles=["5"])
        assert updated.expected_articles == ["5"]
        assert updated.question == "سؤال پیش‌نویس"  # فیلدهای None دست‌نخورده


# ---------------------------------------------------------------------
# ۶. انتخاب چانک و دسته‌ها در تولیدکننده
# ---------------------------------------------------------------------

def test_applicable_categories_and_selection():
    from evaluation.question_generator import QuestionGenerator, DocumentCorpus

    corpus = DocumentCorpus()
    corpus.docs["91"] = {
        "doc_id": "91", "title": "دستورالعمل نمونه", "document_type": "دستورالعمل",
        "status": "معتبر (اصلاحی)", "approval_date": "2020-01-01", "has_attachments": True,
        "attachments_count": 2, "source_url": "https://example.invalid",
    }
    corpus.chunks_by_doc["91"] = [
        {"chunk_id": f"c{i}", "document_source_id": "91", "article_number": str(i),
         "content": "متن کافی و بلندی برای چانک " + ("واژه " * 30), "is_toc": False}
        for i in range(1, 11)
    ]
    corpus.chunks_by_doc["91"].append(
        {"chunk_id": "toc", "document_source_id": "91", "article_number": None,
         "content": "فهرست مطالب", "is_toc": True}
    )

    class FakeLLM:
        pass

    gen = QuestionGenerator(llm=FakeLLM(), corpus=corpus)
    cats = gen.applicable_categories(corpus.docs["91"], corpus.usable_chunks("91"))
    assert "amendment" in cats and "attachment" in cats and "temporal" in cats and "article" in cats
    assert "repeal" not in cats

    selected = gen.select_chunks("91", per_doc=3)
    assert len(selected) == 3
    assert all(not c.get("is_toc") for c in selected)

    docs = gen.select_documents(max_docs=1)
    assert len(docs) == 1


# ---------------------------------------------------------------------
# ۷. Runner با retriever ساختگی
# ---------------------------------------------------------------------

def test_runner_end_to_end_fake():
    class FakeRetriever:
        def search(self, query, mode="hybrid_weighted", top_k=10, alpha=0.7, filter_toc=True):
            return [
                {"chunk_id": "wrong", "document_source_id": "92", "article_number": "1"},
                {"chunk_id": "right", "document_source_id": "91", "article_number": "4"},
            ][:top_k]

    ds_questions = [_q(question="ماده ۴ چیست؟", expected_chunk_ids=[])]
    runner = EvaluationRunner(retriever=FakeRetriever(), k_values=(1, 5))
    report = runner.run(ds_questions)

    assert report["meta"]["scorable_questions"] == 1
    rec = report["records"][0]
    assert rec["first_relevant_rank"] == 2
    assert rec["recall@1"] == 0.0
    assert rec["recall@5"] == 1.0
    assert abs(report["overall"]["recall@5"] - 1.0) < 1e-9
    assert "article" in report["by_category"]


# ---------------------------------------------------------------------

# ---------------------------------------------------------------------
# ۸. استخراج شماره ماده از ارقام حروفی (اصلاح نرمال‌ساز)
# ---------------------------------------------------------------------

def test_extract_numeric_article_word_numbers():
    from preprocessor.normalizer import extract_numeric_article

    # مسیر ارقام (بدون تغییر)
    assert extract_numeric_article("ماده 12") == "12"
    assert extract_numeric_article("ماده 24 مکرر") == "24"
    assert extract_numeric_article("ماده ۴") == "4"  # رقم فارسی

    # ارقام حروفی (قابلیت جدید)
    assert extract_numeric_article("ماده یک") == "1"
    assert extract_numeric_article("ماده چهار") == "4"
    assert extract_numeric_article("ماده بیست و یک") == "21"
    assert extract_numeric_article("تبصره سه") == "3"
    assert extract_numeric_article("عنوان بدون شماره") is None


def test_article_matching_normalization():
    from evaluation.runner import _norm_article, _target_hit

    assert _norm_article("ماده ۴") == "4"
    assert _norm_article("4") == "4"
    assert _norm_article("ماده چهار") == "چهار"  # پیشوند حذف می‌شود؛ حروفی عددی نمی‌شود

    # چانک با article_number حروفی از مسیر سلسله‌مراتبی (چانک‌های قدیمی)
    chunk = {"chunk_id": "x", "document_source_id": "91", "article_number": None,
             "section_path": ["بخش یک", "ماده ۴"]}
    assert _target_hit(chunk, ("doc", "91", "4")) is True
    assert _target_hit(chunk, ("doc", "91", "5")) is False


# ---------------------------------------------------------------------

ALL_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]


def main():
    print("--- تست ماژول ارزیابی RAG ---")
    passed = 0
    failed = 0
    for test in ALL_TESTS:
        name = test.__name__
        try:
            test()
            print(f"✅ {name}")
            passed += 1
        except Exception as exc:
            print(f"❌ {name}: {exc}")
            import traceback
            traceback.print_exc()
            failed += 1
    print(f"\nنتیجه: {passed} موفق / {failed} ناموفق")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())