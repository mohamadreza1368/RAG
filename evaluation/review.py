"""
گردش کار بازبینی انسانی سؤالات پیش‌نویس
هیچ سؤالی بدون عبور از این مرحله وارد مجموعه طلایی (approved) نمی‌شود.

قواعد انتقال وضعیت:
  draft / llm_generated → reviewed → approved
                        → rejected
  approved/rejected → بازگشت به reviewed با --reopen (اصلاح بعدی)
"""

import logging
from typing import List, Optional

from datetime import datetime

from .dataset import EvalDataset
from .models import EvalQuestion

logger = logging.getLogger(__name__)

PENDING_STATUSES = ("draft", "llm_generated")


def list_pending(dataset: EvalDataset) -> List[EvalQuestion]:
    """سؤالاتی که منتظر بازبینی انسانی‌اند"""
    return dataset.list_questions(statuses=list(PENDING_STATUSES))


def approve(dataset: EvalDataset, question_id: str, reviewer: str, notes: Optional[str] = None) -> Optional[EvalQuestion]:
    """تأیید نهایی سؤال برای ورود به مجموعه طلایی"""
    q = dataset.get(question_id)
    if q is None:
        return None
    if not q.has_gold_labels:
        logger.warning("سؤال %s هنوز برچسب طلایی ندارد؛ ابتدا منابع مورد انتظار را مشخص کنید.", question_id)
    return dataset.update(
        question_id,
        status="approved",
        reviewer=reviewer,
        review_notes=notes or q.review_notes,
    )


def reject(dataset: EvalDataset, question_id: str, reviewer: str, notes: Optional[str] = None) -> Optional[EvalQuestion]:
    """رد سؤال پیش‌نویس"""
    q = dataset.get(question_id)
    if q is None:
        return None
    return dataset.update(
        question_id,
        status="rejected",
        reviewer=reviewer,
        review_notes=notes or q.notes,
    )


def mark_reviewed(dataset: EvalDataset, question_id: str, reviewer: str) -> Optional[EvalQuestion]:
    """علامت‌گذاری به‌عنوان بازبینی‌شده (بدون تأیید نهایی)"""
    return dataset.update(question_id, status="reviewed", reviewer=reviewer)


def edit_question(
    dataset: EvalDataset,
    question_id: str,
    question: Optional[str] = None,
    category: Optional[str] = None,
    expected_answer: Optional[str] = None,
    expected_doc_ids: Optional[List[str]] = None,
    expected_articles: Optional[List[str]] = None,
    expected_chunk_ids: Optional[List[str]] = None,
    expected_citations: Optional[List[str]] = None,
    review_notes: Optional[str] = None,
) -> Optional[EvalQuestion]:
    """ویرایش فیلدهای یک سؤال در جریان بازبینی"""
    fields = {
        "question": question,
        "category": category,
        "expected_answer": expected_answer,
        "expected_doc_ids": expected_doc_ids,
        "expected_articles": expected_articles,
        "expected_chunk_ids": expected_chunk_ids,
        "expected_citations": expected_citations,
        "review_notes": review_notes,
    }
    # فیلدهای None اعمال نمی‌شوند (semantics of partial update)
    return dataset.update(question_id, **{k: v for k, v in fields.items() if v is not None})


def format_question_for_review(q: EvalQuestion, index: Optional[int] = None) -> str:
    """قالب خوانای سؤال برای نمایش در CLI هنگام بازبینی"""
    prefix = f"[{index}] " if index is not None else ""
    lines = [
        f"{prefix}📝 {q.question}",
        f"   شناسه: {q.id} | دسته: {q.category_label} | وضعیت: {q.status} | منبع: {q.source}",
    ]
    if q.expected_doc_ids:
        lines.append(f"   سند(های) مرجع: {', '.join(q.expected_doc_ids)}")
    if q.expected_articles:
        lines.append(f"   ماده(های) مرجع: {', '.join(q.expected_articles)}")
    if q.expected_chunk_ids:
        lines.append(f"   چانک(های) مرجع: {', '.join(q.expected_chunk_ids)}")
    if q.expected_answer:
        lines.append(f"   پاسخ مرجع: {q.expected_answer[:200]}")
    if q.source_excerpt:
        excerpt = " ".join(q.source_excerpt.split())[:160]
        lines.append(f"   گزیده‌ی متن: {excerpt}…")
    return "\n".join(lines)