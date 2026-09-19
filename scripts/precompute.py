#!/usr/bin/env python3
"""Initialize and precompute all demo pages and questions, fully offline by default."""
import asyncio
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.db import get_db, init_db
from app.demo import seed_demo


async def main():
    from app.analyze import analyze_page
    from app.quiz import ensure_questions
    init_db()
    seed_demo()
    with get_db() as conn:
        pages = conn.execute("SELECT p.doc_id,p.page_no FROM pages p JOIN documents d ON d.id=p.doc_id WHERE d.is_demo=1").fetchall()
    for page in pages:
        analysis = analyze_page(page["doc_id"], page["page_no"])
        questions = await ensure_questions(page["doc_id"], page["page_no"])
        print(f"Текст {page['doc_id']}, страница {page['page_no']}: {len(questions)} вопросов, неизвестных {analysis['stats']['unknown_rate']:.0%}")
    print(f"Готово: {len(pages)} страниц.")


if __name__ == "__main__":
    asyncio.run(main())
