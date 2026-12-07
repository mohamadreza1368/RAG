"""
ماژول ارزیابی RAG — تولید سوال مرجع، بازبینی انسانی و سنجش کیفیت بازیابی
مطابق فاز ۶ و بخش ۱۹ سند regulatory_rag_design_roadmap.md
"""

from .models import EvalQuestion, CATEGORIES, STATUSES, SOURCES, AUTO_GENERATABLE_CATEGORIES
from .dataset import EvalDataset
from .metrics import (
    recall_at_k,
    precision_at_k,
    hit_at_k,
    reciprocal_rank,
    ndcg_at_k,
    aggregate_metrics,
)

__all__ = [
    "EvalQuestion",
    "CATEGORIES",
    "STATUSES",
    "SOURCES",
    "AUTO_GENERATABLE_CATEGORIES",
    "EvalDataset",
    "recall_at_k",
    "precision_at_k",
    "hit_at_k",
    "reciprocal_rank",
    "ndcg_at_k",
    "aggregate_metrics",
]