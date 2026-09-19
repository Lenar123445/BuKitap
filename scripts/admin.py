#!/usr/bin/env python3
"""Mark texts with a reader group and the 18+ rating from the command line; there is no web admin."""
import argparse
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.account_schema import AUDIENCES
from app.db import get_db, init_db

RATINGS = ("unreviewed", "safe", "mature")


def main() -> int:
    parser = argparse.ArgumentParser(description="Модерация текстов KITAPBU: читательская группа и отметка 18+")
    commands = parser.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("list", help="показать тексты и их отметки")
    listing.add_argument("--all", action="store_true", help="включая демо-истории")
    mark = commands.add_parser("mark", help="поставить отметку тексту")
    mark.add_argument("doc_id", type=int)
    mark.add_argument("--rating", choices=RATINGS, required=True,
                      help="unreviewed — не проверен; safe — можно детям; mature — только 18+")
    mark.add_argument("--audience", choices=(*AUDIENCES, "all"), help="читательская группа; по умолчанию не меняется")
    args = parser.parse_args()
    init_db()
    with get_db() as conn:
        if args.command == "list":
            for row in conn.execute("SELECT id,title,is_demo,audience,content_rating,page_count FROM documents ORDER BY id"):
                if row["is_demo"] and not args.all:
                    continue
                print(f"{row['id']:>4}  {row['content_rating']:<10} {row['audience']:<9} {row['page_count']:>3} стр.  {row['title']}")
            return 0
        if args.audience == "children" and args.rating == "mature":
            parser.error("Текст 18+ нельзя отнести к детской группе.")
        row = conn.execute("SELECT id,audience FROM documents WHERE id=?", (args.doc_id,)).fetchone()
        if not row:
            parser.error(f"Текст {args.doc_id} не найден.")
        audience = args.audience or row["audience"]
        conn.execute("UPDATE documents SET content_rating=?,audience=? WHERE id=?", (args.rating, audience, args.doc_id))
        conn.execute("INSERT INTO admin_events(actor_id,action,subject,created_at) VALUES(NULL,'cli_document_moderation',?,?)",
                     (f"{args.doc_id}: {audience}/{args.rating}", int(time.time())))
    print(f"Текст {args.doc_id}: {audience}/{args.rating}. Изменение действует сразу.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
