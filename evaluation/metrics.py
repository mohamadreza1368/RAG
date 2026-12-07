"""
متریک‌های ارزیابی بازیابی — پیاده‌سازی مستقل و بدون وابستگی
مطابق معیارهای بخش ۱۹ سند معماری:
  Recall@5 / Recall@10، MRR، nDCG و دقت در k

همه متریک‌ها بر مبنای «رتبه» کار می‌کنند: فهرست شناسه‌های بازیابی‌شده
به ترتیب رتبه به همراه مجموعه برچسب‌های طلایی.
"""

import math
from typing import List, Sequence


def _as_set(ids: Sequence[str]) -> set:
    return {str(i) for i in ids if i is not None}


def recall_at_k(retrieved: Sequence[str], gold: Sequence[str], k: int) -> float:
    """سهم از منابع طلایی که در k نتیجه‌ی اول بازیابی شده‌اند"""
    gold_set = _as_set(gold)
    if not gold_set:
        return 0.0
    top_k = _as_set(retrieved[:k])
    return len(top_k & gold_set) / len(gold_set)


def precision_at_k(retrieved: Sequence[str], gold: Sequence[str], k: int) -> float:
    """سهم نتایج k اولیه که طلایی هستند"""
    if k <= 0:
        return 0.0
    gold_set = _as_set(gold)
    if not gold_set:
        return 0.0
    top_k = retrieved[:k]
    hits = sum(1 for r in top_k if str(r) in gold_set)
    return hits / k


def hit_at_k(retrieved: Sequence[str], gold: Sequence[str], k: int) -> bool:
    """آیا حداقل یک منبع طلایی در k نتیجه‌ی اول هست؟"""
    return bool(_as_set(retrieved[:k]) & _as_set(gold))


def reciprocal_rank(retrieved: Sequence[str], gold: Sequence[str]) -> float:
    """1/rank اولین نتیجه‌ی طلایی (0 اگر یافت نشود)"""
    gold_set = _as_set(gold)
    for rank, item in enumerate(retrieved, start=1):
        if str(item) in gold_set:
            return 1.0 / rank
    return 0.0


def ndcg_at_k(retrieved: Sequence[str], gold: Sequence[str], k: int) -> float:
    """nDCG با relevance دودویی (DCG/IDCG بر مبنای log2 رتبه)"""
    gold_set = _as_set(gold)
    if not gold_set:
        return 0.0

    def dcg(items):
        score = 0.0
        for rank, item in enumerate(items, start=1):
            if str(item) in gold_set:
                score += 1.0 / math.log2(rank + 1)
        return score

    actual = dcg(retrieved[:k])
    ideal_items = list(gold_set)[:k]
    ideal = dcg(ideal_items)
    if ideal == 0:
        return 0.0
    return actual / ideal


def mean_values(per_query: List[float]) -> float:
    """میانگین حسابی؛ برای فهرست خالی 0.0"""
    if not per_query:
        return 0.0
    return sum(per_query) / len(per_query)


def aggregate_metrics(results: List[dict], k_values: Sequence[int] = (5, 10)) -> dict:
    """
    تجمیع نتایج سطح سؤال در معیارهای سراسری.
    ورودی: فهرستی از dict های {question_id, retrieved_ids, gold_ids, ...}
    خروجی: میانگین متریک‌ها به تفکیک k + میانگین MRR
    """
    agg = {"question_count": len(results)}
    rr_values = []
    for q in results:
        rr_values.append(reciprocal_rank(q["retrieved_ids"], q["gold_ids"]))
    agg["mrr"] = round(mean_values(rr_values), 4)

    for k in k_values:
        recalls = [recall_at_k(q["retrieved_ids"], q["gold_ids"], k) for q in results]
        precisions = [precision_at_k(q["retrieved_ids"], q["gold_ids"], k) for q in results]
        ndcgs = [ndcg_at_k(q["retrieved_ids"], q["gold_ids"], k) for q in results]
        hits = [1.0 if hit_at_k(q["retrieved_ids"], q["gold_ids"], k) else 0.0 for q in results]
        agg[f"recall@{k}"] = round(mean_values(recalls), 4)
        agg[f"precision@{k}"] = round(mean_values(precisions), 4)
        agg[f"ndcg@{k}"] = round(mean_values(ndcgs), 4)
        agg[f"hit_rate@{k}"] = round(mean_values(hits), 4)
    return agg