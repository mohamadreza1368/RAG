"""
اجرای مجموعه سؤالات ارزیابی روی موتور بازیابی و محاسبه‌ی معیارهای §19

جریان:
  1. بارگذاری سؤالات (پیش‌فرض فقط approved؛ با flagهای CLI حتی reviewed/draft)
  2. اجرای جست‌وجوی هر سؤال روی همان مسیر بازیابی خط تولید
     (HybridRetriever + GraphAugmentedRetriever، مشابه run_search.py)
  3. تطبیق نتایج با برچسب‌های طلایی و محاسبه‌ی Recall/Precision/MRR/nDCG
  4. گزارش JSON + جدول خلاصه در کنسول + امکان مقایسه با گزارش قبلی (Regression Gate)

هدف طلایی (Gold Target) یک یا چند مورد از این‌هاست:
  - ("chunk", chunk_id)        — شناسه‌ی دقیق چانک
  - ("doc", doc_id, article)   — سند (با یا بدون شماره ماده)
این طراحی پایداری برچسب‌ها را در برابر re-chunking حفظ می‌کند: با تغییر
chunk_idها، برچسب سند+ماده همچنان معتبر است.
"""

import json
import logging
import math
import re
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from .models import EvalQuestion

logger = logging.getLogger(__name__)

REPORTS_DIR = Path("data/evaluation/reports")

GoldTarget = Tuple  # ("chunk", id) یا ("doc", doc_id, article_or_None)


# ---------------------------------------------------------------------
# تبدیل برچسب‌های سؤال به اهداف طلایی
# ---------------------------------------------------------------------

def gold_targets(question: EvalQuestion) -> List[GoldTarget]:
    """فهرست اهداف طلایی سؤال از برچسب‌های ثبت‌شده"""
    targets: List[GoldTarget] = []
    targets.extend(("chunk", cid) for cid in question.expected_chunk_ids if cid)

    articles = {str(a).strip() for a in question.expected_articles if str(a).strip()}
    for doc in question.expected_doc_ids:
        if not doc:
            continue
        if articles:
            targets.extend(("doc", str(doc), a) for a in sorted(articles))
        else:
            targets.append(("doc", str(doc), None))

    # اگر فقط مقاله بدون سند داریم (حالت نادر)، با doc خالی قابل تطبیق نیست
    return targets


def _norm_article(value) -> str:
    """نرمال‌سازی شماره ماده برای تطبیق: حذف پیشوند «ماده» و یکسان‌سازی ارقام فارسی/لاتین"""
    s = str(value or "").strip()
    s = re.sub(r"^(ماده|بند|تبصره)\s*", "", s)
    s = s.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
    return s.strip()


def _chunk_article_values(chunk: dict) -> List[str]:
    """مقادیر ممکن شماره ماده یک چانک: فیلد مستقیم یا آخرین بخش مسیر سلسله‌مراتبی"""
    values = []
    art = str(chunk.get("article_number") or "").strip()
    if art:
        values.append(art)
    path = chunk.get("section_path") or []
    if isinstance(path, list) and path:
        last = str(path[-1] or "").strip()
        if last and last not in values:
            values.append(last)
    return values


def _target_hit(chunk: dict, target: GoldTarget) -> bool:
    kind = target[0]
    if kind == "chunk":
        return str(chunk.get("chunk_id") or "") == target[1]
    _, doc, article = target
    doc_id = str(chunk.get("document_source_id") or chunk.get("doc_id") or "")
    if doc_id != doc:
        return False
    if article is None:
        return True
    norm_target = _norm_article(article)
    return any(_norm_article(v) == norm_target for v in _chunk_article_values(chunk))


def relevant_ranks(chunks: List[dict], targets: List[GoldTarget]) -> List[int]:
    """رتبه‌ی چانک‌های بازیابی‌شده که حداقل یک هدف طلایی را می‌زنند"""
    if not targets:
        return []
    return [rank for rank, c in enumerate(chunks, start=1) if any(_target_hit(c, t) for t in targets)]


# ---------------------------------------------------------------------
# متریک‌های سطح سؤال
# ---------------------------------------------------------------------

def _ndcg(relevant_flags: List[bool], k: int, n_ideal: int) -> float:
    dcg = sum(1.0 / math.log2(rank + 1) for rank, rel in enumerate(relevant_flags[:k], start=1) if rel)
    ideal_len = min(n_ideal, k)
    idcg = sum(1.0 / math.log2(rank + 1) for rank in range(1, ideal_len + 1))
    return dcg / idcg if idcg > 0 else 0.0


def score_question(question: EvalQuestion, chunks: List[dict], k_values: Sequence[int]) -> dict:
    """محاسبه‌ی متریک‌های یک سؤال از نتایج رتبه‌دار"""
    targets = gold_targets(question)
    ranks = relevant_ranks(chunks, targets)

    record = {
        "question_id": question.id,
        "question": question.question,
        "category": question.category,
        "has_gold": bool(targets),
        "n_targets": len(targets),
        "n_retrieved": len(chunks),
        "first_relevant_rank": ranks[0] if ranks else None,
        "n_relevant_in_results": len(ranks),
    }

    if not targets:
        return record

    # پرچم مرتبط‌بودن هر نتیجه (برای nDCG و precision)
    rel_flags = [any(_target_hit(c, t) for t in targets) for c in chunks]

    # recall@k = سهم اهداف طلایی که در k نتیجه‌ی اول زده شده‌اند
    for k in k_values:
        top = chunks[:k]
        hit_targets = {
            ti for ti, t in enumerate(targets)
            if any(_target_hit(c, t) for c in top)
        }
        record[f"recall@{k}"] = len(hit_targets) / len(targets)
        record[f"precision@{k}"] = sum(rel_flags[:k]) / k if k > 0 else 0.0
        record[f"hit@{k}"] = bool(ranks) and ranks[0] <= k

    record["rr"] = (1.0 / ranks[0]) if ranks else 0.0
    record[f"ndcg@{max(k_values)}"] = _ndcg(rel_flags, max(k_values), n_ideal=len(targets))
    return record


# ---------------------------------------------------------------------
# ساخت موتور بازیابی
# ---------------------------------------------------------------------

def build_retriever(
    qdrant_path: Path = Path("data/qdrant_db"),
    bm25_path: Path = Path("data/search/bm25.pkl"),
    graph_path: Path = Path("data/graph/graph.json"),
    model_name: str = "google/embeddinggemma-2",
    dim: int = 768,
    use_graph: bool = True,
):
    """مسیر ساخت بازیابی مشابه run_search.py / RegulatoryRAGEngine"""
    # بررسی آماده‌بودن شاخص‌ها پیش از import تا خطای تمیز و قابل اقدام داده شود
    if not qdrant_path.exists() or not bm25_path.exists():
        raise FileNotFoundError(
            "شاخص‌های بازیابی آماده نیستند. ابتدا run_preprocessor.py و run_indexer.py را اجرا کنید "
            f"(qdrant: {qdrant_path}, bm25: {bm25_path})"
        )

    from vector_store.config import VectorStoreConfig
    from vector_store.client import QdrantStore
    from embeddings.manager import EmbeddingManager
    from search.bm25_index import BM25SearchIndex
    from search.hybrid_retriever import HybridRetriever

    vec_config = VectorStoreConfig(storage_path=qdrant_path, vector_size=dim)
    qdrant = QdrantStore(config=vec_config)
    embed_mgr = EmbeddingManager(model_name=model_name, dimension=dim)
    bm25 = BM25SearchIndex.load(bm25_path)
    hybrid = HybridRetriever(vector_store=qdrant, embedding_manager=embed_mgr, bm25_index=bm25)

    if use_graph and graph_path.exists():
        from search.graph_retriever import GraphAugmentedRetriever
        from knowledge_graph.traverser import GraphTraverser
        traverser = GraphTraverser.load_from_json(graph_path)
        return GraphAugmentedRetriever(hybrid, traverser)
    return hybrid


# ---------------------------------------------------------------------
# اجرای ارزیابی
# ---------------------------------------------------------------------

def _mean(values: List[float]) -> float:
    return round(sum(values) / len(values), 4) if values else 0.0


class EvaluationRunner:
    """اجرای سؤالات بر روی بازیابی و تجمیع معیارها"""

    def __init__(self, retriever, mode: str = "hybrid_weighted", alpha: float = 0.7, k_values: Sequence[int] = (5, 10)):
        self.retriever = retriever
        self.mode = mode
        self.alpha = alpha
        self.k_values = tuple(k_values)

    def _retrieve(self, query: str, top_k: int) -> List[dict]:
        """اجرای جست‌وجو؛ سازگار با HybridRetriever و GraphAugmentedRetriever"""
        if hasattr(self.retriever, "retrieve"):
            result = self.retriever.retrieve(query=query, top_k=top_k, mode=self.mode, alpha=self.alpha, filter_toc=True)
            return result.get("chunks", []) if isinstance(result, dict) else (result or [])
        return self.retriever.search(query=query, mode=self.mode, top_k=top_k, alpha=self.alpha, filter_toc=True)

    def run(self, questions: List[EvalQuestion], limit: Optional[int] = None) -> dict:
        """اجرای کل مجموعه و تولید گزارش"""
        if limit:
            questions = questions[:limit]

        max_k = max(self.k_values)
        records = []
        for i, q in enumerate(questions, start=1):
            logger.info("[%d/%d] ارزیابی: %s", i, len(questions), q.question[:60])
            try:
                chunks = self._retrieve(q.question, max_k)
            except Exception as exc:
                logger.error("جست‌وجو برای سؤال %s خطا داد: %s", q.id, exc)
                chunks = []
            records.append(score_question(q, chunks, self.k_values))

        scorable = [r for r in records if r["has_gold"]]
        unannotated = len(records) - len(scorable)

        metric_keys = ["rr"]
        for k in self.k_values:
            metric_keys += [f"recall@{k}", f"precision@{k}", f"ndcg@{k}", f"hit@{k}"]

        def aggregate(subset: List[dict]) -> dict:
            agg = {"question_count": len(subset)}
            for key in metric_keys:
                vals = [r[key] for r in subset if key in r]
                if key.startswith("hit@"):
                    agg[key] = _mean([1.0 if v else 0.0 for v in vals])
                    agg[key.replace("hit@", "hit_rate@")] = agg[key]
                else:
                    agg[key] = _mean(vals)
            return agg

        overall = aggregate(scorable)

        by_category = {}
        for cat in sorted({r["category"] for r in scorable}):
            by_category[cat] = aggregate([r for r in scorable if r["category"] == cat])

        return {
            "meta": {
                "run_at": datetime.now().isoformat(),
                "mode": self.mode,
                "alpha": self.alpha,
                "k_values": list(self.k_values),
                "total_questions": len(records),
                "scorable_questions": len(scorable),
                "unannotated_questions": unannotated,
            },
            "overall": overall,
            "by_category": by_category,
            "records": records,
        }


# ---------------------------------------------------------------------
# داوری LLM (اختیاری) — صحت پاسخ و ارتباط آن با سؤال
# ---------------------------------------------------------------------

JUDGE_SYSTEM_PROMPT = (
    "تو داور بی‌طرف ارزیابی سامانه‌های پاسخ‌گویی حقوقی هستی. "
    "فقط و فقط خروجی JSON معتبر تولید می‌کنی."
)


def judge_answer(llm, question: EvalQuestion, retrieved_context: str, generated_answer: str) -> dict:
    """
    داوری دو بعدی ۱ تا ۵:
      faithfulness — آیا پاسخ فقط بر پایه‌ی شواهد ارائه‌شده است؟
      answer_relevance — آیا پاسخ به پرسش کاربر پاسخ می‌دهد؟
    """
    prompt = f"""سؤال: {question.question}

شواهد ارائه‌شده به مدل:
{retrieved_context[:6000]}

پاسخ تولیدشده توسط سامانه:
{generated_answer[:4000]}

پاسخ مرجع (در صورت وجود):
{question.expected_answer or 'برای این سؤال پاسخ مرجع ثبت نشده است.'}

خروجی را دقیقاً با این ساختار JSON بده:
{{"faithfulness": <عدد 1 تا 5>, "answer_relevance": <عدد 1 تا 5>, "reason": "<توضیح کوتاه>"}}
"""
    try:
        raw = llm.complete(
            [
                {"role": "system", "content": JUDGE_SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            temperature=0.1,
            max_tokens=512,
        )
        match = re.search(r"\{[^{}]*\}", raw, re.DOTALL)
        if not match:
            return {"faithfulness": None, "answer_relevance": None, "reason": "خروجی داوری قابل تجزیه نیست"}
        data = json.loads(match.group(0))
        return {
            "faithfulness": data.get("faithfulness"),
            "answer_relevance": data.get("answer_relevance"),
            "reason": data.get("reason"),
        }
    except Exception as exc:
        logger.warning("داوری سؤال %s ناموفق بود: %s", question.id, exc)
        return {"faithfulness": None, "answer_relevance": None, "reason": str(exc)}


# ---------------------------------------------------------------------
# گزارش و مقایسه
# ---------------------------------------------------------------------

def save_report(report: dict, reports_dir: Path = REPORTS_DIR) -> Path:
    """ذخیره‌ی گزارش JSON با نام زمان‌دار و بازگرداندن مسیر فایل"""
    reports_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = reports_dir / f"eval_{ts}.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def load_report(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def compare_reports(current: dict, previous: dict) -> List[str]:
    """تولید خطوط تفاوت معیارهای سراسری برای Regression Gate (§20)"""
    lines = []
    cur = current.get("overall", {})
    prev = previous.get("overall", {})
    keys = sorted(set(cur.keys()) & set(prev.keys()))
    for key in keys:
        c, p = cur[key], prev[key]
        if not isinstance(c, (int, float)) or not isinstance(p, (int, float)):
            continue
        delta = c - p
        arrow = "▲" if delta > 0.0001 else ("▼" if delta < -0.0001 else "=")
        lines.append(f"  {key:<28} {p:>8.4f} → {c:>8.4f}  {arrow} {delta:+.4f}")
    return lines


def print_summary(report: dict) -> None:
    """نمایش خلاصه‌ی فارسی گزارش در کنسول"""
    meta = report["meta"]
    overall = report["overall"]

    print("\n" + "=" * 78)
    print("📊 خلاصه‌ی ارزیابی بازیابی RAG (بخش ۱۹ سند معماری)")
    print("=" * 78)
    print(f"  زمان اجرا: {meta['run_at']}")
    print(f"  حالت جست‌وجو: {meta['mode']} (α={meta['alpha']}) | kها: {meta['k_values']}")
    print(
        f"  سؤالات: {meta['total_questions']} کل | "
        f"{meta['scorable_questions']} قابل سنجش | {meta['unannotated_questions']} بدون برچسب طلایی"
    )
    print("-" * 78)
    print(f"  {'معیار':<28} {'مقدار':>10}")
    print("-" * 78)
    display_keys = ["recall@5", "recall@10", "precision@5", "mrr" if "mrr" in overall else "rr", "ndcg@10", "hit_rate@5", "hit_rate@10"]
    for key in display_keys:
        if key in overall:
            print(f"  {key:<28} {overall[key]:>10.4f}")

    if report.get("by_category"):
        print("-" * 78)
        print("  تفکیک بر اساس دسته‌ی سؤال:")
        print(f"  {'دسته':<18} {'تعداد':>6} {'Recall@5':>10} {'Recall@10':>10} {'MRR':>8}")
        for cat, agg in report["by_category"].items():
            print(
                f"  {cat:<18} {agg.get('question_count', 0):>6} "
                f"{agg.get('recall@5', 0):>10.4f} {agg.get('recall@10', 0):>10.4f} "
                f"{agg.get('rr', agg.get('mrr', 0)):>8.4f}"
            )

    if report.get("judge"):
        j = report["judge"]
        print("-" * 78)
        print(
            f"  داوری LLM: faithfulness میانگین {j.get('faithfulness_mean')} | "
            f"answer_relevance میانگین {j.get('answer_relevance_mean')} ({j.get('judged_count')} سؤال)"
        )

    print("=" * 78 + "\n")