#!/usr/bin/env python3
"""Mark texts with a genre and the 18+ rating from the command line; there is no web admin."""
import argparse
import json
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.account_schema import GENRES
from app.db import get_db, init_db

AUTO_SEED = ROOT / "data/seeds/simple-auto-approved.json"

RATINGS = ("unreviewed", "safe", "mature")


def auto_approve(parser, args) -> int:
    """Approve gloss-matched candidates whose two words also sit close in a multilingual embedding.

    A shared Russian gloss can be an artefact of machine translation; LaBSE proximity between the two
    Tatar lemmas is an independent signal. It is still not human review: these links stay
    mapping_source='auto-labse' and never claim level_reviewed.
    """
    from app.adapt import embedding_vectors
    from scripts.seed_simple_words import link

    with get_db() as conn:
        rows = conn.execute("""SELECT l.lemma AS hard, l.pos, l.level AS hard_level, l.translation_ru AS gloss,
                                      s.id AS simple_id, s.lemma AS simple, s.level AS simple_level
                               FROM lexicon l JOIN simple_words s ON s.id = l.simple_word_id
                               WHERE l.mapping_status='candidate' ORDER BY l.level DESC, l.lemma
                               LIMIT ?""", (args.limit,)).fetchall()
    if not rows:
        print("Кандидатов нет.")
        return 0
    words = [row["hard"] for row in rows] + [row["simple"] for row in rows]
    vectors = embedding_vectors(words)
    if vectors is None:
        parser.error("LaBSE недоступна: включите EMBEDDINGS_ENABLED=true и укажите EMBEDDING_MODEL.")
    half = len(rows)
    approved, rejected, preview = 0, [], []
    for index, row in enumerate(rows):
        similarity = sum(a * b for a, b in zip(vectors[index], vectors[half + index]))
        if similarity < args.min_similarity:
            rejected.append((row, similarity))
            continue
        preview.append({"hard": row["hard"], "pos": row["pos"], "hard_level": row["hard_level"],
                        "simple": row["simple"], "similarity": round(similarity, 3), "gloss": row["gloss"]})
        approved += 1
    if not args.dry_run:
        with get_db() as conn:
            for item in preview:
                row = next(r for r in rows if r["hard"] == item["hard"] and r["pos"] == item["pos"])
                link(conn, row["hard"], row["pos"], row["hard_level"], row["simple_id"], row["simple"],
                     row["simple_level"], status="approved", relation="synonym",
                     confidence=item["similarity"], mapping_source="auto-labse")
            conn.execute("INSERT INTO admin_events(actor_id,action,subject,created_at) VALUES(NULL,'cli_lexicon_auto_approve',?,?)",
                         (f"порог {args.min_similarity}: подтверждено {approved}", int(time.time())))
        existing = json.loads(AUTO_SEED.read_text(encoding="utf-8"))["links"] if AUTO_SEED.exists() else []
        merged = {(item["hard"], item["pos"]): item for item in existing}
        merged.update({(item["hard"], item["pos"]): item for item in preview})
        AUTO_SEED.write_text(json.dumps({"method": "LaBSE cosine between the two Tatar lemmas",
                                         "min_similarity": args.min_similarity,
                                         "links": sorted(merged.values(), key=lambda item: (item["hard"], item["pos"]))},
                                        ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    for item in preview[:args.show]:
        print(f"  {item['similarity']:.3f}  {item['hard']:<18}{item['pos']:<6}{item['hard_level']} → {item['simple']:<16}({item['gloss']})")
    print(f"подтверждено: {approved}; отклонено: {len(rejected)}; порог {args.min_similarity}"
          + (" (пробный запуск, БД не изменена)" if args.dry_run else f"; сид: {AUTO_SEED.name}"))
    return 0


def lexicon_command(parser, args) -> int:
    """Only `approved` links reach the model, so a reviewer has to walk this queue somewhere."""
    if args.action == "auto-approve":
        return auto_approve(parser, args)
    with get_db() as conn:
        if args.action == "candidates":
            rows = conn.execute("""SELECT l.lemma,l.pos,l.level,l.mapping_relation,s.lemma AS simple,s.level AS simple_level
                                   FROM lexicon l JOIN simple_words s ON s.id=l.simple_word_id
                                   WHERE l.mapping_status='candidate' ORDER BY l.level DESC,l.lemma LIMIT ?""", (args.limit,)).fetchall()
            for row in rows:
                print(f"{row['lemma']:<18}{row['pos']:<8}{row['level']} → {row['simple']:<14}{row['simple_level']}  ({row['mapping_relation']})")
            queued = conn.execute("SELECT COUNT(*) FROM lexicon WHERE mapping_status='candidate'").fetchone()[0]
            print(f"кандидатов в очереди: {queued}")
            return 0
        if not args.lemma or not args.pos:
            parser.error("Укажите лемму и часть речи: scripts/admin.py lexicon approve <лемма> <pos>")
        if args.action == "approve":
            changed = conn.execute("""UPDATE lexicon SET mapping_status='approved',level_reviewed=1,level_source='manual',mapping_source='cli',updated_at=?
                                      WHERE lemma=? AND pos=? AND simple_word_id IS NOT NULL""",
                                   (int(time.time()), args.lemma, args.pos)).rowcount
        else:
            changed = conn.execute("""UPDATE lexicon SET mapping_status='none',simple_word_id=NULL,updated_at=?
                                      WHERE lemma=? AND pos=?""", (int(time.time()), args.lemma, args.pos)).rowcount
            conn.execute("DELETE FROM simplify WHERE hard_lemma=? AND pos=? AND verified=0", (args.lemma, args.pos))
        if not changed:
            parser.error(f"Связь для {args.lemma}/{args.pos} не найдена.")
        conn.execute("INSERT INTO admin_events(actor_id,action,subject,created_at) VALUES(NULL,'cli_lexicon_mapping',?,?)",
                     (f"{args.lemma}/{args.pos}: {args.action}", int(time.time())))
    print(f"{args.lemma}/{args.pos}: {'подтверждена' if args.action == 'approve' else 'снята'}. Изменение действует сразу.")
    return 0


def document_command(parser, args) -> int:
    with get_db() as conn:
        if args.command == "list":
            for row in conn.execute("SELECT id,title,is_demo,genre,content_rating,page_count FROM documents ORDER BY id"):
                if row["is_demo"] and not args.all:
                    continue
                print(f"{row['id']:>4}  {row['content_rating']:<10} {row['genre']:<10} {row['page_count']:>3} стр.  {row['title']}")
            return 0
        if not conn.execute("SELECT 1 FROM documents WHERE id=?", (args.doc_id,)).fetchone():
            parser.error(f"Текст {args.doc_id} не найден.")
        if args.command == "mark":
            column, value, action = "content_rating", args.rating, "cli_document_moderation"
        else:
            column, value, action = "genre", args.genre, "cli_document_genre"
        conn.execute(f"UPDATE documents SET {column}=? WHERE id=?", (value, args.doc_id))
        conn.execute("INSERT INTO admin_events(actor_id,action,subject,created_at) VALUES(NULL,?,?,?)",
                     (action, f"{args.doc_id}: {value}", int(time.time())))
    print(f"Текст {args.doc_id}: {column}={value}. Изменение действует сразу.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Модерация KITAPBU: отметки текстов и связи «сложное → простое»")
    commands = parser.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("list", help="показать тексты, их жанр и отметку")
    listing.add_argument("--all", action="store_true", help="включая демо-истории")
    mark = commands.add_parser("mark", help="поставить возрастную отметку тексту")
    mark.add_argument("doc_id", type=int)
    mark.add_argument("--rating", choices=RATINGS, required=True,
                      help="unreviewed — не проверен; safe — общий доступ; mature — только 18+")
    genre = commands.add_parser("genre", help="назначить тексту жанр")
    genre.add_argument("doc_id", type=int)
    genre.add_argument("genre", choices=tuple(GENRES), help="жанр из списка GENRES")
    lexicon = commands.add_parser("lexicon", help="связи «сложное → простое»: очередь кандидатов и их подтверждение")
    lexicon.add_argument("action", choices=("candidates", "approve", "reject", "auto-approve"))
    lexicon.add_argument("lemma", nargs="?")
    lexicon.add_argument("pos", nargs="?")
    lexicon.add_argument("--limit", type=int, default=50)
    lexicon.add_argument("--min-similarity", type=float, default=0.78,
                         help="порог близости LaBSE для auto-approve")
    lexicon.add_argument("--dry-run", action="store_true", help="показать решение, не меняя БД")
    lexicon.add_argument("--show", type=int, default=20, help="сколько подтверждённых пар напечатать")
    args = parser.parse_args()
    init_db()
    if args.command == "lexicon":
        return lexicon_command(parser, args)
    return document_command(parser, args)


if __name__ == "__main__":
    raise SystemExit(main())
