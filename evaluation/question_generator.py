"""
تولید سوال برای تست RAG — پیش‌نویس خودکار سؤالات مرجع از متن مقررات
مطابق بخش ۱۹ سند regulatory_rag_design_roadmap.md

جریان کار:
  1. چانک‌های پردازش‌شده (data/processed/chunks) یا اسناد خام (data/raw/rules) خوانده می‌شوند.
  2. برای هر سند، یک درخواست LLM با پرامپت دسته‌محور ارسال می‌شود.
  3. سؤالات تولیدشده با برچسب طلایی چانک/سند/ماده و وضعیت llm_generated ذخیره می‌شوند.
  4. تأیید نهایی فقط با بازبینی انسانی (ماژول review) انجام می‌شود — هیچ سؤالی
     بدون بازبینی وارد مجموعه طلایی نمی‌شود.

دسته‌های قابل تولید خودکار: document_search، article، conceptual، attachment،
amendment، repeal، temporal. دسته‌های relational، conflict و insufficiency
عمدتاً نگارش انسانی یا استخراج از لاگ سؤالات واقعی کاربران را می‌طلبند.
"""

import json
import logging
import random
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .models import EvalQuestion, CATEGORIES, AUTO_GENERATABLE_CATEGORIES
from .llm_client import EvalLLMClient, LLMError

logger = logging.getLogger(__name__)

# سقف متن هر چانک در پرامپت (برای کنترل طول ورودی مدل)
MAX_CHUNK_CHARS_IN_PROMPT = 1500
MIN_CHUNK_CONTENT_CHARS = 80

# برچسب‌های کوتاه چانک در پرامپت
CHUNK_REF_PREFIX = "C"


# ---------------------------------------------------------------------
# بارگذاری پیکره‌ی چانک‌ها
# ---------------------------------------------------------------------

class DocumentCorpus:
    """پیکره‌ی اسناد و چانک‌های آماده‌ی تولید سوال"""

    def __init__(self):
        # doc_id (شناسه‌ی سند به‌صورت رشته) → متادیتا
        self.docs: Dict[str, dict] = {}
        # doc_id → فهرست چانک‌ها (dict)
        self.chunks_by_doc: Dict[str, List[dict]] = {}

    @property
    def doc_ids(self) -> List[str]:
        return sorted(self.docs.keys(), key=lambda x: (len(x), x))

    def usable_chunks(self, doc_id: str) -> List[dict]:
        """چانک‌های قابل استفاده برای تولید سوال (بدون فهرست مطالب و متن خالی)"""
        result = []
        for c in self.chunks_by_doc.get(doc_id, []):
            if c.get("is_toc"):
                continue
            content = (c.get("content") or c.get("contextual_content") or "").strip()
            if len(content) < MIN_CHUNK_CONTENT_CHARS:
                continue
            result.append(c)
        return result


def _chunk_article_ref(chunk: dict) -> Optional[str]:
    """
    مرجع ماده‌ی یک چانک: فیلد article_number یا در غیاب آن،
    آخرین بخش ماده‌نما از مسیر سلسله‌مراتبی (برای چانک‌های ساخته‌شده پیش از
    پشتیبانی نرمال‌ساز از ارقام حروفی).
    """
    art = chunk.get("article_number")
    if art:
        return str(art)
    path = chunk.get("section_path") or []
    if isinstance(path, list):
        for seg in reversed(path):
            seg = str(seg or "").strip()
            if seg.startswith(("ماده", "بند", "تبصره")):
                return seg
    return None


def _extract_doc_metadata(raw_doc: dict) -> dict:
    """استخراج متادیتای سندی از JSON خام سند سایت سازمان بورس"""
    rule_info = raw_doc.get("rule_info") or {}
    active = raw_doc.get("active_version") or {}

    title = active.get("title") or rule_info.get("title") or f"سند {raw_doc.get('rule_id')}"

    doc_type = None
    if isinstance(rule_info.get("ruleType"), dict):
        doc_type = rule_info["ruleType"].get("title")

    status = active.get("tanghihStatus")
    if isinstance(status, dict):
        status = status.get("title")

    files = active.get("files") or []
    return {
        "doc_id": str(raw_doc.get("rule_id")),
        "title": title,
        "document_type": doc_type,
        "status": status,
        "approval_date": active.get("approvalDate"),
        "has_attachments": bool(files),
        "attachments_count": len(files),
        "source_url": raw_doc.get("source_url"),
    }


def load_corpus(
    processed_chunks_dir: Path = Path("data/processed/chunks"),
    processed_docs_dir: Path = Path("data/processed/documents"),
    raw_rules_dir: Path = Path("data/raw/rules"),
) -> DocumentCorpus:
    """
    بارگذاری پیکره:
      1. اگر خروجی پیش‌پردازش موجود باشد، از همان استفاده می‌شود (منبع اصلی).
      2. در غیر این صورت چانک‌ها مستقیماً از اسناد خام ساخته می‌شوند (فقط‌خوانی).
    """
    corpus = DocumentCorpus()

    chunk_files = sorted(processed_chunks_dir.glob("*_chunks.json")) if processed_chunks_dir.exists() else []

    if chunk_files:
        logger.info("بارگذاری پیکره از خروجی پیش‌پردازش: %d فایل چانک", len(chunk_files))
        for cf in chunk_files:
            try:
                chunks = json.loads(cf.read_text(encoding="utf-8"))
            except Exception as exc:
                logger.warning("خطا در خواندن %s: %s", cf.name, exc)
                continue
            if not chunks:
                continue
            first = chunks[0]
            doc_id = str(first.get("document_source_id") or cf.stem.replace("_chunks", ""))
            corpus.chunks_by_doc[doc_id] = chunks
            corpus.docs[doc_id] = _metadata_from_chunk(first, chunks)
            # غنی‌سازی از فایل سند پردازش‌شده در صورت وجود
            doc_file = processed_docs_dir / f"{doc_id}.json"
            if doc_file.exists():
                try:
                    pd = json.loads(doc_file.read_text(encoding="utf-8"))
                    corpus.docs[doc_id].update({
                        "approval_date": pd.get("approval_date"),
                        "status": pd.get("tanghih_status") or corpus.docs[doc_id].get("status"),
                        "document_type": pd.get("document_type") or corpus.docs[doc_id].get("document_type"),
                    })
                except Exception:
                    pass
        return corpus

    # مسیر جایگزین: ساخت چانک از اسناد خام (بدون نوشتن روی دیسک)
    if not raw_rules_dir.exists():
        logger.error("نه خروجی پیش‌پردازش یافت شد و نه پوشه‌ی اسناد خام: %s", raw_rules_dir)
        return corpus

    logger.info("ساخت پیکره از اسناد خام (مسیر جایگزین، بدون نوشتن روی دیسک)")
    try:
        from preprocessor.parser import LegalTreeParser
        from preprocessor.chunker import LegalChunker
        from preprocessor.normalizer import normalize_persian_text
    except ImportError as exc:
        logger.error("ماژول‌های پیش‌پردازش در دسترس نیستند: %s", exc)
        return corpus

    tree_parser = LegalTreeParser()
    chunker = LegalChunker()

    for rf in sorted(raw_rules_dir.glob("*.json")):
        try:
            raw_doc = json.loads(rf.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("خطا در خواندن %s: %s", rf.name, exc)
            continue

        meta = _extract_doc_metadata(raw_doc)
        doc_id = meta["doc_id"]

        try:
            sections = tree_parser.parse_parts(raw_doc.get("parts") or [])
            chunks = chunker.create_chunks(
                document_id=raw_doc.get("rule_id"),
                document_title=normalize_persian_text(meta["title"]),
                document_type=meta["document_type"],
                source_url=meta["source_url"] or f"https://cmr.seo.ir/ShowRules?Id={doc_id}",
                version_id=str((raw_doc.get("active_version") or {}).get("id") or ""),
                authority=None,
                status=meta["status"],
                sections=sections,
            )
        except Exception as exc:
            logger.warning("چانکینگ سند %s ناموفق بود: %s", doc_id, exc)
            continue

        if not chunks:
            continue

        corpus.docs[doc_id] = meta
        corpus.chunks_by_doc[doc_id] = [c.model_dump() if hasattr(c, "model_dump") else dict(c) for c in chunks]

    return corpus


def _metadata_from_chunk(first_chunk: dict, all_chunks: List[dict]) -> dict:
    """ساخت متادیتای سند از خود چانک‌ها (وقتی فایل سند در دسترس نیست)"""
    status = first_chunk.get("status") or ""
    return {
        "doc_id": str(first_chunk.get("document_source_id") or ""),
        "title": first_chunk.get("document_title") or "",
        "document_type": first_chunk.get("document_type"),
        "status": status,
        "approval_date": None,
        "has_attachments": any(
            "پیوست" in " > ".join(c.get("section_path") or []) or (c.get("chunk_type") == "attachment")
            for c in all_chunks
        ),
        "attachments_count": 0,
        "source_url": first_chunk.get("source_url"),
    }


# ---------------------------------------------------------------------
# پرامپت‌های دسته‌محور
# ---------------------------------------------------------------------

CATEGORY_INSTRUCTIONS = {
    "document_search": (
        "یک سؤال «جست‌وجوی سند» بساز: کاربر به دنبال یافتن همین سند است. "
        "سؤال باید با توصیف موضوعی/عنوان سند پرسیده شود، نه با ذکر شناسه‌ی سند."
    ),
    "article": (
        "سؤال‌های «ماده‌ای» بساز: هر سؤال درباره‌ی حکم، شرایط، مهلت یا تکلیف مشخصِ "
        "همان ماده باشد و شماره ماده در سؤال ذکر شود."
    ),
    "conceptual": (
        "سؤال «مفهومی» بساز: درباره‌ی منطق، هدف یا شرایط کلی حاکم بر متن بپرس، "
        "به‌گونه‌ای که پاسخ آن از جمع‌بندی متن قابل استخراج باشد."
    ),
    "attachment": (
        "یک سؤال درباره‌ی «پیوست‌های» سند بساز (فقط اگر سند پیوست رسمی دارد)."
    ),
    "amendment": (
        "یک سؤال درباره‌ی «اصلاحیه»های سند بساز (فقط اگر وضعیت سند اصلاحی است)، "
        "مثلاً درباره‌ی سیر اصلاحات ذکرشده در متن."
    ),
    "repeal": (
        "یک سؤال درباره‌ی «نسخ» یا وضعیت اعتبار سند بساز (فقط اگر سند منسوخ است)."
    ),
    "temporal": (
        "یک سؤال «زمانی» بساز که به تاریخ تصویب/ابلاغ سند یا مهلت‌های زمانی آن اشاره داشته باشد."
    ),
}

SYSTEM_PROMPT = (
    "تو یک کارشناس حقوقی-داده‌ای هستی که سؤالات ارزیابی برای سامانه‌ی بازیابی اسناد "
    "حقوقی سازمان بورس و اوراق بهادار تولید می‌کند. خروجی را فقط و فقط به شکل JSON "
    "اعتبار ارائه می‌دهی و هیچ متن دیگری نمی‌نویسی."
)


def _build_document_prompt(doc_meta: dict, labeled_chunks: List[Tuple[str, dict]], categories: List[str], per_chunk: int) -> str:
    """ساخت پرامپت تولید سوال برای یک سند"""
    lines = [
        "اطلاعات سند:",
        f"- عنوان سند: {doc_meta.get('title') or 'نامشخص'}",
        f"- نوع سند: {doc_meta.get('document_type') or 'نامشخص'}",
        f"- وضعیت تنقیحی: {doc_meta.get('status') or 'نامشخص'}",
    ]
    if doc_meta.get("approval_date"):
        lines.append(f"- تاریخ تصویب: {doc_meta['approval_date']}")
    if doc_meta.get("has_attachments"):
        lines.append("- این سند پیوست رسمی دارد.")

    lines.append("")
    lines.append(f"متن چانک‌های انتخاب‌شده ({len(labeled_chunks)} مورد):")
    for ref, chunk in labeled_chunks:
        content = (chunk.get("content") or chunk.get("contextual_content") or "").strip()
        if len(content) > MAX_CHUNK_CHARS_IN_PROMPT:
            content = content[:MAX_CHUNK_CHARS_IN_PROMPT] + "…"
        art = _chunk_article_ref(chunk)
        if art:
            art_str = f" | {art if art.startswith(('ماده', 'بند', 'تبصره')) else 'ماده ' + art}"
        else:
            art_str = ""
        lines.append(f"[{ref}]{art_str}\n{content}\n")

    lines.append("دستورکار:")
    for cat in categories:
        count = per_chunk if cat in ("article", "conceptual") else 1
        lines.append(f"- دسته «{CATEGORIES[cat]}» ({cat}): {CATEGORY_INSTRUCTIONS[cat]} تعداد مورد انتظار برای این دسته: {count} به‌ازای هر چانک (برای دسته‌های سطح‌سند: یک سؤال در کل سند).")

    lines.append("""
قواعد خروجی:
1. خروجی فقط یک JSON معتبر باشد، بدون هیچ متن یا توضیح اضافه.
2. ساختار: {"questions": [{"category": "...", "chunk_ref": "C1 یا null", "question": "...", "expected_answer": "...", "citation": "..."}]}
3. chunk_ref دقیقاً یکی از برچسب‌های بالا باشد؛ برای سؤالات سطح‌سند (جست‌وجوی سند/پیوست/اصلاحیه/نسخ/زمانی) مقدار null بگذار.
4. سؤال باید صرفاً با تکیه بر متن ارائه‌شده قابل پاسخ باشد؛ از دانش بیرون متن استفاده نکن.
5. پاسخ را در خود سؤال نپرسان؛ expected_answer پاسخ کوتاه و مستند به متن باشد.
6. citation شامل عنوان سند و در صورت امکان شماره ماده باشد.
7. سؤالات طبیعی، تخصصی و به‌فارسی روان باشند؛ عین عبارت متن را کپی نکن.
""")
    return "\n".join(lines)


def _parse_llm_questions(raw_text: str, doc_id: str, ref_map: Dict[str, dict], categories: List[str]) -> List[dict]:
    """تجزیه‌ی خروجی JSON مدل با تحمل خطاهای رایج (کد فیوس، متن اضافه)"""
    text = (raw_text or "").strip()

    # حذف کد فیوس احتمالی
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
    if fence:
        text = fence.group(1).strip()

    # یافتن بزرگ‌ترین بلوک {} متوازن
    start = text.find("{")
    if start == -1:
        return []
    depth = 0
    end = -1
    for i in range(start, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                end = i
                break
    if end == -1:
        return []

    try:
        data = json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        logger.warning("خروجی مدل برای سند %s JSON معتبر نیست", doc_id)
        return []

    questions = data.get("questions")
    if not isinstance(questions, list):
        return []

    parsed = []
    for item in questions:
        if not isinstance(item, dict):
            continue
        q_text = (item.get("question") or "").strip()
        cat = (item.get("category") or "").strip()
        if not q_text or cat not in categories:
            continue
        ref = item.get("chunk_ref")
        chunk = ref_map.get(str(ref)) if ref else None
        parsed.append({
            "question": q_text,
            "category": cat,
            "expected_answer": (item.get("expected_answer") or "").strip() or None,
            "citation": (item.get("citation") or "").strip() or None,
            "chunk": chunk,
        })
    return parsed


# ---------------------------------------------------------------------
# تولیدکننده
# ---------------------------------------------------------------------

class QuestionGenerator:
    """تولید پیش‌نویس سؤالات ارزیابی از پیکره‌ی مقررات با کمک LLM"""

    def __init__(self, llm: EvalLLMClient, corpus: DocumentCorpus, seed: int = 42):
        self.llm = llm
        self.corpus = corpus
        self.rng = random.Random(seed)

    def select_documents(self, rule_ids: Optional[List[int]] = None, max_docs: Optional[int] = None) -> List[str]:
        """انتخاب اسناد هدف: فهرست صریح، یا نمونه‌ی seeded از کل پیکره"""
        doc_ids = list(self.corpus.doc_ids)
        if rule_ids:
            wanted = {str(r) for r in rule_ids}
            selected = [d for d in doc_ids if d in wanted]
            missing = wanted - set(selected)
            if missing:
                logger.warning("اسناد درخواستی یافت نشدند: %s", ", ".join(sorted(missing)))
            return selected

        if max_docs and max_docs < len(doc_ids):
            return self.rng.sample(doc_ids, max_docs)
        return doc_ids

    def select_chunks(self, doc_id: str, per_doc: int) -> List[dict]:
        """انتخاب گام‌به‌گام (stride) چانک‌ها برای پوشش یکنواخت سند"""
        chunks = self.corpus.usable_chunks(doc_id)
        # اولویت با چانک‌های دارای شماره ماده
        with_article = [c for c in chunks if _chunk_article_ref(c)]
        pool = with_article if len(with_article) >= per_doc else chunks
        if len(pool) <= per_doc:
            return pool
        stride = len(pool) / per_doc
        return [pool[int(i * stride)] for i in range(per_doc)]

    def applicable_categories(self, doc_meta: dict, chunks: List[dict]) -> List[str]:
        """تعیین دسته‌های ممکن برای این سند بر اساس متادیتا و چانک‌ها"""
        cats = ["document_search"]
        if any(_chunk_article_ref(c) for c in chunks):
            cats.append("article")
        cats.append("conceptual")
        if doc_meta.get("has_attachments") and "attachment" in AUTO_GENERATABLE_CATEGORIES:
            cats.append("attachment")
        status = doc_meta.get("status") or ""
        if "اصلاح" in status:
            cats.append("amendment")
        if "منسوخ" in status or "نسخ" in status:
            cats.append("repeal")
        if doc_meta.get("approval_date"):
            cats.append("temporal")
        return [c for c in cats if c in AUTO_GENERATABLE_CATEGORIES]

    def generate_for_document(self, doc_id: str, categories: Optional[List[str]] = None, per_doc: int = 3) -> List[EvalQuestion]:
        """تولید سؤالات پیش‌نویس برای یک سند با یک درخواست LLM"""
        doc_meta = self.corpus.docs[doc_id]
        chunks = self.select_chunks(doc_id, per_doc)
        if not chunks:
            logger.info("سند %s چانک قابل استفاده‌ای ندارد؛ رد شد.", doc_id)
            return []

        active_categories = categories or self.applicable_categories(doc_meta, chunks)
        active_categories = [c for c in active_categories if c in CATEGORY_INSTRUCTIONS]
        if not active_categories:
            return []

        # برچسب‌گذاری چانک‌ها برای پرامپت
        labeled: List[Tuple[str, dict]] = []
        ref_map: Dict[str, dict] = {}
        for idx, chunk in enumerate(chunks, start=1):
            ref = f"{CHUNK_REF_PREFIX}{idx}"
            labeled.append((ref, chunk))
            ref_map[ref] = chunk

        prompt = _build_document_prompt(doc_meta, labeled, active_categories, per_chunk=2)
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ]

        try:
            raw = self.llm.complete(messages, temperature=0.5, max_tokens=3072)
        except LLMError as exc:
            logger.error("تولید سوال برای سند %s ناموفق بود: %s", doc_id, exc)
            return []

        parsed = _parse_llm_questions(raw, doc_id, ref_map, active_categories)
        logger.info("سند %s: %d سؤال پیش‌نویس تولید شد.", doc_id, len(parsed))

        questions = []
        for item in parsed:
            chunk = item["chunk"]
            art_ref = _chunk_article_ref(chunk) if chunk else None
            q = EvalQuestion(
                question=item["question"],
                category=item["category"],
                expected_chunk_ids=[str(chunk["chunk_id"])] if chunk and chunk.get("chunk_id") else [],
                expected_doc_ids=[doc_id],
                expected_articles=[art_ref] if art_ref else [],
                expected_answer=item["expected_answer"],
                expected_citations=[item["citation"]] if item["citation"] else [],
                source="llm_generated",
                status="llm_generated",
                notes=f"پیش‌نویس خودکار از سند «{doc_meta.get('title')}» — نیازمند بازبینی انسانی",
                source_excerpt=((chunk or {}).get("content") or "")[:500] if chunk else None,
            )
            questions.append(q)
        return questions

    def generate(
        self,
        rule_ids: Optional[List[int]] = None,
        max_docs: Optional[int] = None,
        per_doc: int = 3,
        categories: Optional[List[str]] = None,
    ) -> List[EvalQuestion]:
        """تولید سؤالات پیش‌نویس برای اسناد انتخاب‌شده"""
        doc_ids = self.select_documents(rule_ids=rule_ids, max_docs=max_docs)
        if not doc_ids:
            logger.warning("هیچ سندی برای تولید سوال انتخاب نشد.")
            return []

        all_questions: List[EvalQuestion] = []
        for i, doc_id in enumerate(doc_ids, start=1):
            logger.info("[%d/%d] تولید سوال برای سند %s...", i, len(doc_ids), doc_id)
            all_questions.extend(self.generate_for_document(doc_id, categories=categories, per_doc=per_doc))
        return all_questions


# ---------------------------------------------------------------------
# ورودی از لاگ سؤالات واقعی کاربران
# ---------------------------------------------------------------------

def import_feedback_queries(
    db_path: Path,
    limit: int = 100,
    min_length: int = 10,
    feedback_filter: Optional[str] = None,
) -> List[EvalQuestion]:
    """
    استخراج سؤالات واقعی از جدول rag_query_feedback_logs (اپ وب).
    این سؤالات با وضعیت draft و بدون برچسب طلایی وارد می‌شوند؛
    کارشناس باید هنگام بازبینی، منابع مورد انتظار را مشخص کند.
    """
    import sqlite3

    if not Path(db_path).exists():
        logger.error("فایل پایگاه داده یافت نشد: %s", db_path)
        return []

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        query = "SELECT query_text, feedback, created_at FROM rag_query_feedback_logs"
        params: list = []
        if feedback_filter in ("like", "dislike"):
            query += " WHERE feedback = ?"
            params.append(feedback_filter)
        query += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit * 3)  # بیش‌می‌گیریم چون پس از فیلتر طول ممکن است کم شوند

        rows = conn.execute(query, params).fetchall()
    finally:
        conn.close()

    seen = set()
    questions: List[EvalQuestion] = []
    for row in rows:
        text = (row["query_text"] or "").strip()
        if len(text) < min_length:
            continue
        key = re.sub(r"\s+", " ", text).lower()
        if key in seen:
            continue
        seen.add(key)
        if len(questions) >= limit:
            break
        questions.append(EvalQuestion(
            question=text,
            category="conceptual",  # دسته با بازبینی انسانی تعیین می‌شود
            source="feedback_log",
            status="draft",
            notes=f"واردشده از لاگ بازخورد کاربران (feedback={row['feedback']})",
        ))

    logger.info("%d سؤال واقعی از لاگ بازخورد استخراج شد.", len(questions))
    return questions