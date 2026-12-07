"""
مخزن مجموعه سؤالات ارزیابی — ذخیره‌سازی JSONL با نوشتن اتمیک

فایل پیش‌فرض: data/evaluation/questions.jsonl (هر خط یک JSON)
JSONL انتخاب شده چون: diff‌پذیر است، ویرایش دستی ساده دارد، و
افزودن/حذف رکورد بدون بازنویسی کل فایل ممکن است.
"""

import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Dict, List, Optional

from .models import EvalQuestion, normalize_question_text, CATEGORIES, STATUSES

logger = logging.getLogger(__name__)

DEFAULT_DATASET_PATH = Path("data/evaluation/questions.jsonl")


class EvalDataset:
    """مخزن سؤالات ارزیابی با عملیات CRUD، فیلتر و آمار"""

    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path) if path else DEFAULT_DATASET_PATH
        self._questions: Dict[str, EvalQuestion] = {}
        self._text_index: Dict[str, str] = {}  # normalized_text -> id (برای حذف تکراری)
        self.load()

    # -------------------------------------------------------------
    # بارگذاری و ذخیره‌سازی
    # -------------------------------------------------------------
    def load(self) -> int:
        """بارگذاری سؤالات از فایل JSONL؛ تعداد رکوردهای خوانده‌شده را برمی‌گرداند"""
        self._questions.clear()
        self._text_index.clear()
        if not self.path.exists():
            return 0

        loaded = 0
        with open(self.path, "r", encoding="utf-8") as f:
            for line_no, line in enumerate(f, start=1):
                line = line.strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                    q = EvalQuestion.from_dict(data)
                    self._questions[q.id] = q
                    self._text_index.setdefault(normalize_question_text(q.question), q.id)
                    loaded += 1
                except Exception as exc:
                    logger.warning("خطا در خواندن خط %d از %s: %s", line_no, self.path, exc)
        return loaded

    def save(self) -> None:
        """ذخیره‌ی اتمیک کل مجموعه (نوشتن در فایل موقت + جایگزینی)"""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(
            dir=str(self.path.parent), prefix=".questions_", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                for q in self._questions.values():
                    f.write(json.dumps(q.to_dict(), ensure_ascii=False) + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, self.path)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    # -------------------------------------------------------------
    # عملیات CRUD
    # -------------------------------------------------------------
    def add(self, question: EvalQuestion, allow_duplicate: bool = False) -> bool:
        """افزودن سؤال؛ در صورت وجود سؤال هم‌متن، بدون allow_duplicate رد می‌شود"""
        text_key = normalize_question_text(question.question)
        if not allow_duplicate and text_key in self._text_index:
            logger.info("سؤال تکراری رد شد: %s", question.question[:60])
            return False
        if question.id in self._questions:
            # شناسه‌ی تصادفی تکراری (نادر) — شناسه‌ی جدید تولید کن
            import uuid
            question.id = f"eq_{uuid.uuid4().hex[:12]}"
        self._questions[question.id] = question
        self._text_index.setdefault(text_key, question.id)
        return True

    def add_many(self, questions: List[EvalQuestion], allow_duplicate: bool = False) -> int:
        """افزودن دسته‌ای؛ تعداد واقعاً افزوده‌شده را برمی‌گرداند"""
        added = 0
        for q in questions:
            if self.add(q, allow_duplicate=allow_duplicate):
                added += 1
        return added

    def get(self, question_id: str) -> Optional[EvalQuestion]:
        return self._questions.get(question_id)

    def update(self, question_id: str, **fields) -> Optional[EvalQuestion]:
        """به‌روزرسانی فیلدهای یک سؤال و ثبت updated_at"""
        q = self._questions.get(question_id)
        if q is None:
            return None
        data = q.to_dict()
        from datetime import datetime
        data["updated_at"] = datetime.now().isoformat()
        for key, value in fields.items():
            if value is not None and hasattr(q, key):
                data[key] = value
        updated = EvalQuestion.from_dict(data)
        self._questions[question_id] = updated
        return updated

    def remove(self, question_id: str) -> bool:
        q = self._questions.pop(question_id, None)
        if q is None:
            return False
        text_key = normalize_question_text(q.question)
        if self._text_index.get(text_key) == question_id:
            self._text_index.pop(text_key, None)
        return True

    # -------------------------------------------------------------
    # فیلتر و آمار
    # -------------------------------------------------------------
    def list_questions(
        self,
        status: Optional[str] = None,
        category: Optional[str] = None,
        source: Optional[str] = None,
        statuses: Optional[List[str]] = None,
    ) -> List[EvalQuestion]:
        """فهرست سؤالات با فیلترهای اختیاری"""
        results = []
        allowed_statuses = set(statuses) if statuses else ({status} if status else None)
        for q in self._questions.values():
            if allowed_statuses and q.status not in allowed_statuses:
                continue
            if category and q.category != category:
                continue
            if source and q.source != source:
                continue
            results.append(q)
        return results

    def stats(self) -> Dict[str, Dict[str, int]]:
        """آمار تفکیکی بر اساس وضعیت، دسته و منبع"""
        by_status: Dict[str, int] = {s: 0 for s in STATUSES}
        by_category: Dict[str, int] = {c: 0 for c in CATEGORIES}
        by_source: Dict[str, int] = {}
        with_gold = 0
        for q in self._questions.values():
            by_status[q.status] = by_status.get(q.status, 0) + 1
            by_category[q.category] = by_category.get(q.category, 0) + 1
            by_source[q.source] = by_source.get(q.source, 0) + 1
            if q.has_gold_labels:
                with_gold += 1
        return {
            "total": len(self._questions),
            "with_gold_labels": with_gold,
            "by_status": by_status,
            "by_category": by_category,
            "by_source": by_source,
        }