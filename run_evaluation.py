"""
اسکریپت خط فرمان ماژول ارزیابی RAG — تولید سوال، بازبینی و سنجش کیفیت بازیابی
مطابق فاز ۶ و بخش ۱۹/۲۰ سند regulatory_rag_design_roadmap.md

نمونه‌های کاربرد:
  1. تولید پیش‌نویس سؤال از اسناد (نیازمند سرویس LLM):
     python run_evaluation.py generate --max-docs 20 --per-doc 3

  2. تولید سؤال برای سند مشخص با دسته‌های انتخابی:
     python run_evaluation.py generate --rule-id 91 119 --categories article,conceptual

  3. ورود سؤالات واقعی کاربران از لاگ بازخورد:
     python run_evaluation.py import-feedback --db web/chatbot.db --limit 50

  4. بازبینی انسانی:
     python run_evaluation.py review --pending
     python run_evaluation.py review --approve --id eq_xxxx --reviewer ali
     python run_evaluation.py review --reject --id eq_xxxx --reviewer ali --notes "سؤال مبهم"

  5. افزودن سؤال دستی (کارشناسی):
     python run_evaluation.py add --question "ماده ۴ چه شرایطی دارد؟" --category article --doc-ids 91 --articles 4

  6. اجرای ارزیابی روی مجموعه‌ی طلایی:
     python run_evaluation.py run --mode hybrid_weighted --compare-to data/evaluation/reports/eval_xxx.json

  7. آمار مجموعه و خروجی گرفتن:
     python run_evaluation.py stats
     python run_evaluation.py export --format csv --out data/evaluation/review_sheet.csv
"""

import argparse
import csv
import json
import logging
import sys
from pathlib import Path

# محافظت از خروجی فارسی در کنسول‌های با کدپیش‌فرض غیر از UTF-8 (ویندوز)
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

from evaluation.dataset import EvalDataset, DEFAULT_DATASET_PATH
from evaluation.models import EvalQuestion, CATEGORIES, AUTO_GENERATABLE_CATEGORIES
from evaluation import review as review_ops

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("RunEvaluation")


# ---------------------------------------------------------------------
# generate
# ---------------------------------------------------------------------

def cmd_generate(args):
    from evaluation.llm_client import EvalLLMClient, LLMError
    from evaluation.question_generator import QuestionGenerator, load_corpus

    categories = None
    if args.categories:
        categories = [c.strip() for c in args.categories.split(",") if c.strip()]
        invalid = [c for c in categories if c not in CATEGORIES]
        if invalid:
            print(f"❌ دسته‌های نامعتبر: {', '.join(invalid)}")
            print(f"   دسته‌های مجاز: {', '.join(CATEGORIES)}")
            return 1
        unsupported = [c for c in categories if c not in AUTO_GENERATABLE_CATEGORIES]
        if unsupported:
            print(f"⚠️ دسته‌های {', '.join(unsupported)} به‌صورت خودکار تولید نمی‌شوند و نادیده گرفته می‌شوند.")
            categories = [c for c in categories if c in AUTO_GENERATABLE_CATEGORIES]

    corpus = load_corpus()
    if not corpus.doc_ids:
        print("❌ پیکره‌ای یافت نشد. ابتدا run_preprocessor.py یا run_crawler.py را اجرا کنید.")
        return 1
    print(f"📚 پیکره بارگذاری شد: {len(corpus.doc_ids)} سند")

    llm = EvalLLMClient(provider=args.provider, base_url=args.llm_url, model=args.model)
    if not args.dry_run and not llm.health_check():
        print(f"❌ سرویس LLM در {llm.base_url} در دسترس نیست. generate بدون LLM ممکن نیست؛ --dry_run را بررسی کنید.")
        return 1

    generator = QuestionGenerator(llm=llm, corpus=corpus, seed=args.seed)
    rule_ids = args.rule_id if args.rule_id else None
    doc_ids = generator.select_documents(rule_ids=rule_ids, max_docs=args.max_docs)
    print(f"🎯 اسناد انتخاب‌شده برای تولید: {len(doc_ids)} مورد")
    if args.dry_run:
        for d in doc_ids:
            meta = corpus.docs[d]
            n_chunks = len(generator.select_chunks(d, args.per_doc))
            cats = generator.applicable_categories(meta, generator.select_chunks(d, args.per_doc))
            print(f"  - سند {d}: {meta.get('title')} | چانک‌های منتخب: {n_chunks} | دسته‌ها: {', '.join(cats)}")
        return 0

    questions = generator.generate(
        rule_ids=rule_ids,
        max_docs=args.max_docs,
        per_doc=args.per_doc,
        categories=categories,
    )
    if not questions:
        print("⚠️ هیچ سؤالی تولید نشد.")
        return 1

    dataset = EvalDataset(args.out)
    added = dataset.add_many(questions)
    dataset.save()
    print(f"✅ {added} سؤال پیش‌نویس (از {len(questions)} تولیدشده) در {dataset.path} ذخیره شد.")
    print(f"   برای بازبینی: python run_evaluation.py review --pending --dataset {dataset.path}")
    return 0


# ---------------------------------------------------------------------
# import-feedback
# ---------------------------------------------------------------------

def cmd_import_feedback(args):
    from evaluation.question_generator import import_feedback_queries

    db_path = Path(args.db) if args.db else None
    if db_path is None:
        for candidate in (Path("web/chatbot.db"), Path("chatbot.db"), Path("web/app/chatbot.db")):
            if candidate.exists():
                db_path = candidate
                break
    if db_path is None or not db_path.exists():
        print("❌ فایل پایگاه داده وب‌اپ یافت نشد. با --db مسیر را مشخص کنید.")
        return 1

    questions = import_feedback_queries(
        db_path=db_path,
        limit=args.limit,
        min_length=args.min_length,
        feedback_filter=args.feedback,
    )
    if not questions:
        print("⚠️ سؤال قابل ورودی در لاگ بازخورد یافت نشد.")
        return 0

    dataset = EvalDataset(args.out)
    added = dataset.add_many(questions)
    dataset.save()
    print(f"✅ {added} سؤال واقعی (از {len(questions)} استخراج‌شده) با وضعیت draft ذخیره شد.")
    print("   این سؤالات برچسب طلایی ندارند؛ هنگام بازبینی منابع مورد انتظار را مشخص کنید.")
    return 0


# ---------------------------------------------------------------------
# add (دستی)
# ---------------------------------------------------------------------

def cmd_add(args):
    if args.category not in CATEGORIES:
        print(f"❌ دسته نامعتبر: {args.category}. مجاز: {', '.join(CATEGORIES)}")
        return 1

    question = EvalQuestion(
        question=args.question,
        category=args.category,
        expected_chunk_ids=[c for c in (args.chunk_ids or []) if c],
        expected_doc_ids=[d for d in (args.doc_ids or []) if d],
        expected_articles=[a for a in (args.articles or []) if a],
        expected_answer=args.answer,
        expected_citations=[c for c in (args.citations or []) if c],
        temporal_anchor=args.temporal_anchor,
        source="manual",
        status=args.status,
        reviewer=args.reviewer,
    )
    dataset = EvalDataset(args.out)
    if not dataset.add(question):
        print("❌ سؤالی با همین متن قبلاً ثبت شده است.")
        return 1
    dataset.save()
    print(f"✅ سؤال ثبت شد: {question.id} (وضعیت: {question.status})")
    return 0


# ---------------------------------------------------------------------
# review
# ---------------------------------------------------------------------

def cmd_review(args):
    dataset = EvalDataset(args.out)

    if args.list:
        statuses = [s.strip() for s in args.list.split(",")]
        questions = dataset.list_questions(statuses=statuses)
        if not questions:
            print(f"   سؤالی با وضعیت {args.list} یافت نشد.")
            return 0
        for i, q in enumerate(questions, start=1):
            print(review_ops.format_question_for_review(q, index=i))
            print()
        print(f"مجموع: {len(questions)} سؤال")
        return 0

    if not args.id:
        pending = review_ops.list_pending(dataset)
        if not pending:
            print("✅ هیچ سؤالی منتظر بازبینی نیست.")
            return 0
        print(f"⏳ {len(pending)} سؤال منتظر بازبینی:\n")
        for i, q in enumerate(pending, start=1):
            print(review_ops.format_question_for_review(q, index=i))
            print()
        print("برای تأیید:  python run_evaluation.py review --approve --id <شناسه> --reviewer <نام>")
        print("برای رد:     python run_evaluation.py review --reject --id <شناسه> --reviewer <نام> --notes <توضیح>")
        return 0

    q = dataset.get(args.id)
    if q is None:
        print(f"❌ سؤالی با شناسه‌ی {args.id} یافت نشد.")
        return 1

    reviewer = args.reviewer or "unknown"
    if args.approve:
        updated = review_ops.approve(dataset, args.id, reviewer, args.notes)
        if not q.has_gold_labels:
            print("⚠️ این سؤال برچسب طلایی ندارد؛ با review --edit منابع را مشخص کنید.")
        print(f"✅ سؤال {args.id} تأیید شد و وارد مجموعه طلایی شد.")
    elif args.reject:
        review_ops.reject(dataset, args.id, reviewer, args.notes)
        print(f"✅ سؤال {args.id} رد شد.")
    elif args.mark_reviewed:
        review_ops.mark_reviewed(dataset, args.id, reviewer)
        print(f"✅ سؤال {args.id} به وضعیت reviewed تغییر کرد.")
    elif args.edit:
        updated = review_ops.edit_question(
            dataset, args.id,
            question=args.new_question,
            category=args.new_category,
            expected_answer=args.new_answer,
            expected_doc_ids=[d for d in (args.doc_ids or []) if d] or None,
            expected_articles=[a for a in (args.articles or []) if a] or None,
            expected_chunk_ids=[c for c in (args.chunk_ids or []) if c] or None,
            expected_citations=[c for c in (args.citations or []) if c] or None,
            review_notes=args.notes,
        )
        if updated is None:
            print(f"❌ سؤالی با شناسه‌ی {args.id} یافت نشد.")
            return 1
        print(f"✅ سؤال {args.id} ویرایش شد.")
    else:
        print("❌ یکی از اکشن‌ها را مشخص کنید: --approve | --reject | --mark-reviewed | --edit")
        return 1

    dataset.save()
    return 0


# ---------------------------------------------------------------------
# run (ارزیابی)
# ---------------------------------------------------------------------

def cmd_run(args):
    from evaluation.runner import (
        EvaluationRunner, build_retriever, save_report, load_report,
        compare_reports, print_summary,
    )

    dataset = EvalDataset(args.out)
    statuses = ["approved"]
    if args.include_reviewed:
        statuses.append("reviewed")
    if args.include_draft:
        statuses += ["draft", "llm_generated"]

    questions = dataset.list_questions(statuses=statuses)
    if args.category:
        questions = [q for q in questions if q.category in args.category]
    if not questions:
        print(f"❌ سؤالی با وضعیت‌های {statuses} یافت نشد. ابتدا generate و سپس review را اجرا کنید.")
        return 1

    print(f"🧪 اجرای ارزیابی روی {len(questions)} سؤال...")
    try:
        retriever = build_retriever(
            qdrant_path=Path(args.qdrant_path),
            bm25_path=Path(args.bm25_path),
            graph_path=Path(args.graph_path),
            model_name=args.model,
            dim=args.dim,
            use_graph=not args.no_graph,
        )
    except FileNotFoundError as exc:
        print(f"❌ {exc}")
        return 1

    runner = EvaluationRunner(
        retriever=retriever,
        mode=args.mode,
        alpha=args.alpha,
        k_values=tuple(int(k) for k in args.k_list.split(",") if k.strip()),
    )
    report = runner.run(questions, limit=args.limit)

    # داوری LLM اختیاری (نیازمند expected_answer و سرویس LLM)
    if args.judge:
        from evaluation.llm_client import EvalLLMClient
        llm = EvalLLMClient(provider=args.provider, base_url=args.llm_url, model=args.judge_model)
        if not llm.health_check():
            print(f"⚠️ سرویس LLM در دسترس نیست؛ داوری رد شد.")
        else:
            judged = []
            for q in questions:
                if not q.expected_answer:
                    continue
                try:
                    chunks = runner._retrieve(q.question, max(runner.k_values))
                    context = "\n\n".join(
                        f"[{i+1}] {c.get('document_title', '')} | ماده {c.get('article_number', '-')}\n{c.get('content', '')[:1200]}"
                        for i, c in enumerate(chunks[:5])
                    )
                    from evaluation.llm_client import LLMError
                    answer = llm.complete(
                        [
                            {"role": "system", "content": "شما دستیار پاسخ‌گویی مستند به مقررات هستید. فقط بر اساس شواهد پاسخ دهید."},
                            {"role": "user", "content": f"شواهد:\n{context}\n\nسؤال: {q.question}"},
                        ],
                        temperature=0.2,
                        max_tokens=1024,
                    )
                    from evaluation.runner import judge_answer
                    verdict = judge_answer(llm, q, context, answer)
                    verdict["question_id"] = q.id
                    judged.append(verdict)
                except LLMError as exc:
                    logger.warning("داوری %s ناموفق: %s", q.id, exc)

            if judged:
                f_vals = [v["faithfulness"] for v in judged if isinstance(v.get("faithfulness"), (int, float))]
                r_vals = [v["answer_relevance"] for v in judged if isinstance(v.get("answer_relevance"), (int, float))]
                report["judge"] = {
                    "judged_count": len(judged),
                    "faithfulness_mean": round(sum(f_vals) / len(f_vals), 2) if f_vals else None,
                    "answer_relevance_mean": round(sum(r_vals) / len(r_vals), 2) if r_vals else None,
                    "details": judged,
                }

    report_path = save_report(report)
    print_summary(report)
    print(f"💾 گزارش کامل ذخیره شد: {report_path}")

    if args.compare_to:
        prev_path = Path(args.compare_to)
        if not prev_path.exists():
            print(f"❌ گزارش مرجع یافت نشد: {prev_path}")
            return 1
        previous = load_report(prev_path)
        print("\n📈 مقایسه با گزارش مرجع " + "-" * 40)
        lines = compare_reports(report, previous)
        print("\n".join(lines) if lines else "  (معیار مشترکی برای مقایسه یافت نشد)")
        regressions = [l for l in lines if "▼" in l]
        if regressions:
            print(f"\n⚠️ {len(regressions)} افت معیار نسبت به گزارش مرجع ثبت شد (Regression Gate §20).")

    return 0


# ---------------------------------------------------------------------
# stats / export
# ---------------------------------------------------------------------

def cmd_stats(args):
    dataset = EvalDataset(args.out)
    stats = dataset.stats()
    print("=" * 60)
    print("📊 آمار مجموعه سؤالات ارزیابی")
    print("=" * 60)
    print(f"  مسیر فایل: {dataset.path}")
    print(f"  کل سؤالات: {stats['total']} (دارای برچسب طلایی: {stats['with_gold_labels']})")
    print("-" * 60)
    print("  به تفکیک وضعیت:")
    for status, count in stats["by_status"].items():
        if count:
            print(f"    {status:<16} {count}")
    print("  به تفکیک دسته:")
    for cat, count in stats["by_category"].items():
        if count:
            print(f"    {CATEGORIES[cat]:<16} ({cat}) {count}")
    print("  به تفکیک منبع:")
    for source, count in stats["by_source"].items():
        print(f"    {source:<16} {count}")
    print("=" * 60)
    return 0


def cmd_export(args):
    dataset = EvalDataset(args.out)
    questions = dataset.list_questions()
    if not questions:
        print("❌ مجموعه خالی است.")
        return 1

    out_path = Path(args.out_file) if args.out_file else Path("data/evaluation") / f"export_{args.format}"
    out_path.parent.mkdir(parents=True, exist_ok=True)

    if args.format == "jsonl":
        with open(out_path, "w", encoding="utf-8") as f:
            for q in questions:
                f.write(json.dumps(q.to_dict(), ensure_ascii=False) + "\n")
    elif args.format == "json":
        out_path.write_text(
            json.dumps([q.to_dict() for q in questions], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    elif args.format == "csv":
        with open(out_path, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow([
                "id", "question", "category", "status", "source",
                "expected_doc_ids", "expected_articles", "expected_chunk_ids",
                "expected_answer", "expected_citations", "reviewer", "notes",
            ])
            for q in questions:
                writer.writerow([
                    q.id, q.question, q.category, q.status, q.source,
                    ";".join(q.expected_doc_ids), ";".join(q.expected_articles), ";".join(q.expected_chunk_ids),
                    q.expected_answer or "", ";".join(q.expected_citations), q.reviewer or "", q.notes or "",
                ])
    else:
        print(f"❌ قالب نامعتبر: {args.format}")
        return 1

    print(f"✅ {len(questions)} سؤال با قالب {args.format} خروجی گرفته شد: {out_path}")
    return 0


# ---------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="ماژول ارزیابی RAG: تولید سوال مرجع، بازبینی انسانی و سنجش بازیابی (بخش ۱۹ سند معماری)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # generate
    p_gen = sub.add_parser("generate", help="تولید پیش‌نویس سؤال از اسناد با کمک LLM")
    p_gen.add_argument("--rule-id", type=int, nargs="+", default=None, help="شناسه‌ی اسناد مشخص")
    p_gen.add_argument("--max-docs", type=int, default=20, help="حداکثر تعداد اسناد برای تولید (پیش‌فرض ۲۰)")
    p_gen.add_argument("--per-doc", type=int, default=3, help="تعداد چانک منتخب از هر سند (پیش‌فرض ۳)")
    p_gen.add_argument("--categories", type=str, default=None, help=f"دسته‌های هدف (جداشده با کاما): {','.join(AUTO_GENERATABLE_CATEGORIES)}")
    p_gen.add_argument("--seed", type=int, default=42, help="seed نمونه‌گیری اسناد")
    p_gen.add_argument("--provider", type=str, default=None, help="vllm یا ollama")
    p_gen.add_argument("--llm-url", type=str, default=None, help="آدرس سرویس LLM")
    p_gen.add_argument("--model", type=str, default=None, help="نام مدل")
    p_gen.add_argument("--dry-run", action="store_true", help="فقط نمایش اسناد و دسته‌های انتخابی، بدون تماس با LLM")
    p_gen.add_argument("--out", type=Path, default=DEFAULT_DATASET_PATH, help="مسیر فایل دیتاست")
    p_gen.set_defaults(func=cmd_generate)

    # import-feedback
    p_fb = sub.add_parser("import-feedback", help="ورود سؤالات واقعی از لاگ بازخورد کاربران")
    p_fb.add_argument("--db", type=str, default=None, help="مسیر پایگاه داده SQLite وب‌اپ")
    p_fb.add_argument("--limit", type=int, default=100, help="حداکثر تعداد سؤال")
    p_fb.add_argument("--min-length", type=int, default=10, help="حداقل طول سؤال")
    p_fb.add_argument("--feedback", type=str, default=None, choices=["like", "dislike"], help="فیلتر بر اساس بازخورد")
    p_fb.add_argument("--out", type=Path, default=DEFAULT_DATASET_PATH, help="مسیر فایل دیتاست")
    p_fb.set_defaults(func=cmd_import_feedback)

    # add
    p_add = sub.add_parser("add", help="افزودن دستی سؤال (کارشناسی)")
    p_add.add_argument("--question", required=True, help="متن سؤال")
    p_add.add_argument("--category", required=True, help="دسته‌ی سؤال")
    p_add.add_argument("--doc-ids", nargs="*", default=None, help="شناسه‌ی اسناد مرجع")
    p_add.add_argument("--articles", nargs="*", default=None, help="شماره‌ی مواد مرجع")
    p_add.add_argument("--chunk-ids", nargs="*", default=None, help="شناسه‌ی چانک‌های مرجع")
    p_add.add_argument("--answer", type=str, default=None, help="پاسخ مرجع")
    p_add.add_argument("--citations", nargs="*", default=None, help="ارجاعات طلایی")
    p_add.add_argument("--temporal-anchor", type=str, default=None, help="تاریخ لنگر (سؤالات زمانی)")
    p_add.add_argument("--status", type=str, default="reviewed", choices=["draft", "reviewed", "approved"], help="وضعیت اولیه (پیش‌فرض reviewed)")
    p_add.add_argument("--reviewer", type=str, default=None, help="نام افزودن‌کننده")
    p_add.add_argument("--out", type=Path, default=DEFAULT_DATASET_PATH, help="مسیر فایل دیتاست")
    p_add.set_defaults(func=cmd_add)

    # review
    p_rev = sub.add_parser("review", help="بازبینی انسانی سؤالات پیش‌نویس")
    p_rev.add_argument("--id", type=str, default=None, help="شناسه‌ی سؤال")
    p_rev.add_argument("--approve", action="store_true", help="تأیید نهایی برای مجموعه طلایی")
    p_rev.add_argument("--reject", action="store_true", help="رد سؤال")
    p_rev.add_argument("--mark-reviewed", action="store_true", help="علامت‌گذاری به‌عنوان بازبینی‌شده")
    p_rev.add_argument("--edit", action="store_true", help="ویرایش فیلدها")
    p_rev.add_argument("--new-question", type=str, default=None, help="متن جدید سؤال")
    p_rev.add_argument("--new-category", type=str, default=None, help="دسته‌ی جدید")
    p_rev.add_argument("--new-answer", type=str, default=None, help="پاسخ مرجع جدید")
    p_rev.add_argument("--doc-ids", nargs="*", default=None, help="شناسه‌ی اسناد مرجع (برای edit)")
    p_rev.add_argument("--articles", nargs="*", default=None, help="شماره‌ی مواد مرجع (برای edit)")
    p_rev.add_argument("--chunk-ids", nargs="*", default=None, help="شناسه‌ی چانک‌های مرجع (برای edit)")
    p_rev.add_argument("--citations", nargs="*", default=None, help="ارجاعات طلایی (برای edit)")
    p_rev.add_argument("--notes", type=str, default=None, help="یادداشت بازبینی")
    p_rev.add_argument("--reviewer", type=str, default=None, help="نام بازبین")
    p_rev.add_argument("--list", type=str, default=None, help="فهرست سؤالات با وضعیت‌های داده‌شده (مثلاً approved یا llm_generated,draft)")
    p_rev.add_argument("--out", type=Path, default=DEFAULT_DATASET_PATH, help="مسیر فایل دیتاست")
    p_rev.set_defaults(func=cmd_review)

    # run
    p_run = sub.add_parser("run", help="اجرای ارزیابی روی مجموعه سؤالات")
    p_run.add_argument("--mode", type=str, default="hybrid_weighted", choices=["hybrid_weighted", "hybrid_rrf", "cosine", "dense", "bm25", "lexical"], help="معیار مشابهت")
    p_run.add_argument("--alpha", type=float, default=0.7, help="ضریب وزن معنایی در حالت weighted")
    p_run.add_argument("--k-list", type=str, default="5,10", help="مقادیر k برای متریک‌ها")
    p_run.add_argument("--limit", type=int, default=None, help="محدودیت تعداد سؤالات")
    p_run.add_argument("--category", nargs="*", default=None, help="فیلتر دسته‌ها")
    p_run.add_argument("--include-reviewed", action="store_true", help="شامل‌شدن سؤالات reviewed")
    p_run.add_argument("--include-draft", action="store_true", help="شامل‌شدن سؤالات draft/llm_generated (فقط برای آزمون)")
    p_run.add_argument("--judge", action="store_true", help="داوری LLM برای سؤالات دارای پاسخ مرجع")
    p_run.add_argument("--judge-model", type=str, default=None, help="مدل داوری")
    p_run.add_argument("--provider", type=str, default=None, help="vllm یا ollama")
    p_run.add_argument("--llm-url", type=str, default=None, help="آدرس سرویس LLM")
    p_run.add_argument("--compare-to", type=str, default=None, help="مقایسه با گزارش JSON قبلی")
    p_run.add_argument("--model", type=str, default="google/embeddinggemma-2", help="مدل embedding")
    p_run.add_argument("--dim", type=int, default=768, help="ابعاد بردار")
    p_run.add_argument("--no-graph", action="store_true", help="غیرفعال‌سازی گراف دانش")
    p_run.add_argument("--qdrant-path", type=str, default="data/qdrant_db")
    p_run.add_argument("--bm25-path", type=str, default="data/search/bm25.pkl")
    p_run.add_argument("--graph-path", type=str, default="data/graph/graph.json")
    p_run.add_argument("--out", type=Path, default=DEFAULT_DATASET_PATH, help="مسیر فایل دیتاست")
    p_run.set_defaults(func=cmd_run)

    # stats
    p_stats = sub.add_parser("stats", help="آمار مجموعه سؤالات")
    p_stats.add_argument("--out", type=Path, default=DEFAULT_DATASET_PATH, help="مسیر فایل دیتاست")
    p_stats.set_defaults(func=cmd_stats)

    # export
    p_exp = sub.add_parser("export", help="خروجی گرفتن از مجموعه (jsonl/json/csv)")
    p_exp.add_argument("--format", type=str, default="csv", choices=["jsonl", "json", "csv"])
    p_exp.add_argument("--out-file", type=str, default=None, help="مسیر فایل خروجی")
    p_exp.add_argument("--out", type=Path, default=DEFAULT_DATASET_PATH, help="مسیر فایل دیتاست")
    p_exp.set_defaults(func=cmd_export)

    args = parser.parse_args()
    try:
        sys.exit(args.func(args) or 0)
    except KeyboardInterrupt:
        print("\n❌ اجرا توسط کاربر متوقف شد.")
        sys.exit(130)


if __name__ == "__main__":
    main()