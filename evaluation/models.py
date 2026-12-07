"""
مدل‌های داده‌ای مجموعه ارزیابی (سؤالات مرجع / Golden Questions)
مطابق با بخش ۱۹ سند regulatory_rag_design_roadmap.md

هر سؤال ارزیابی شامل:
  - متن سؤال و دسته‌ی آن (۱۰ دسته‌ی §19)
  - برچسب‌های طلایی (Gold Labels): شناسه چانک/سند/ماده‌ی مورد انتظار
  - پاسخ مرجع و ارجاعات طلایی (برای ارزیابی تولید پاسخ)
  - وضعیت بازبینی انسانی (draft → llm_generated → reviewed → approved/rejected)
"""

from typing import List, Optional
from pydantic import BaseModel, Field, field_validator
import uuid
from datetime import datetime


# دسته‌بندی سؤالات مطابق §19 سند معماری
CATEGORIES = {
    "document_search": "جست‌وجوی سند",
    "article": "سؤال ماده‌ای",
    "conceptual": "سؤال مفهومی",
    "relational": "رابطه‌ای",
    "attachment": "پیوست",
    "amendment": "اصلاحیه",
    "repeal": "نسخ",
    "temporal": "زمانی",
    "conflict": "تعارض",
    "insufficiency": "عدم کفایت",
}

# دسته‌هایی که ماژول تولید سوال می‌تواند به‌صورت خودکار پیش‌نویس بسازد.
# relational/conflict/insufficiency عملاً نیازمند نگارش انسانی یا لاگ واقعی هستند.
AUTO_GENERATABLE_CATEGORIES = {
    "document_search",
    "article",
    "conceptual",
    "attachment",
    "amendment",
    "repeal",
    "temporal",
}

# وضعیت‌های چرخه‌ی بازبینی
STATUSES = ("draft", "llm_generated", "reviewed", "approved", "rejected")

# منابع تولید سؤال
SOURCES = ("manual", "llm_generated", "feedback_log")

# وضعیت‌هایی که به‌طور پیش‌فرض در اجرای ارزیابی استفاده می‌شوند
EVALUABLE_STATUSES = ("approved",)


def normalize_question_text(text: str) -> str:
    """نرمال‌سازی متن سؤال جهت تشخیص تکراری (فشرده‌سازی فاصله و حذف نشانه‌های پایانی)"""
    import re
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    return cleaned.rstrip("؟?.").lower()


class EvalQuestion(BaseModel):
    """یک سؤال مرجع برای ارزیابی کیفیت بازیابی (و در صورت فعال‌سازی داوری، تولید پاسخ)"""

    id: str = Field(default_factory=lambda: f"eq_{uuid.uuid4().hex[:12]}")
    question: str
    category: str = "conceptual"

    # برچسب‌های طلایی بازیابی (حداقل یکی از این سه باید پر شود، جز سؤالات عدم کفایت)
    expected_chunk_ids: List[str] = Field(default_factory=list)
    expected_doc_ids: List[str] = Field(default_factory=list)
    expected_articles: List[str] = Field(default_factory=list)

    # برچسب‌های طلایی تولید پاسخ (اختیاری)
    expected_answer: Optional[str] = None
    expected_citations: List[str] = Field(default_factory=list)
    temporal_anchor: Optional[str] = None  # برای سؤالات زمانی: تاریخ مورد سؤال

    # متادیتای گردش کار
    source: str = "manual"          # manual | llm_generated | feedback_log
    status: str = "draft"           # draft | llm_generated | reviewed | approved | rejected
    reviewer: Optional[str] = None
    review_notes: Optional[str] = None
    notes: Optional[str] = None
    source_excerpt: Optional[str] = None  # گزیده‌ی متن چانک مرجع برای سهولت بازبینی

    created_at: str = Field(default_factory=lambda: datetime.now().isoformat())
    updated_at: str = Field(default_factory=lambda: datetime.now().isoformat())

    @field_validator("category")
    @classmethod
    def _validate_category(cls, v: str) -> str:
        if v not in CATEGORIES:
            raise ValueError(
                f"دسته‌ی سؤال '{v}' معتبر نیست. دسته‌های مجاز: {', '.join(CATEGORIES.keys())}"
            )
        return v

    @field_validator("status")
    @classmethod
    def _validate_status(cls, v: str) -> str:
        if v not in STATUSES:
            raise ValueError(f"وضعیت '{v}' معتبر نیست. وضعیت‌های مجاز: {', '.join(STATUSES)}")
        return v

    @field_validator("source")
    @classmethod
    def _validate_source(cls, v: str) -> str:
        if v not in SOURCES:
            raise ValueError(f"منبع '{v}' معتبر نیست. منابع مجاز: {', '.join(SOURCES)}")
        return v

    @property
    def category_label(self) -> str:
        return CATEGORIES.get(self.category, self.category)

    @property
    def has_gold_labels(self) -> bool:
        """آیا این سؤال برای سنجش بازیابی برچسب طلایی دارد؟"""
        if self.category == "insufficiency":
            # سؤالات عدم کفایت: معیار، نیافتن منبع است؛ نبودِ برچسب یعنی «پاسخ ندهد»
            return True
        return bool(self.expected_chunk_ids or self.expected_doc_ids or self.expected_articles)

    def to_dict(self) -> dict:
        return self.model_dump()

    @classmethod
    def from_dict(cls, data: dict) -> "EvalQuestion":
        return cls(**data)