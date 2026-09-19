#!/usr/bin/env python3
"""Grant or revoke an existing registered user's administrator role locally."""
import argparse
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db import get_db, init_db


def main():
    parser = argparse.ArgumentParser(description="Назначить администратора KITAPBU существующему аккаунту")
    parser.add_argument("--login", required=True, help="Точный логин зарегистрированного пользователя")
    parser.add_argument("--revoke", action="store_true", help="Снять права администратора")
    args = parser.parse_args()
    init_db()
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        user = conn.execute("SELECT id,is_guest,is_admin FROM users WHERE login=?", (args.login,)).fetchone()
        if not user or user["is_guest"]:
            parser.error("Зарегистрированный пользователь с таким логином не найден.")
        if args.revoke and user["is_admin"] and conn.execute("SELECT COUNT(*) FROM users WHERE is_admin=1 AND is_guest=0").fetchone()[0] <= 1:
            parser.error("Нельзя снять права последнего администратора. Сначала назначьте другого.")
        conn.execute("UPDATE users SET is_admin=? WHERE id=?", (int(not args.revoke), user["id"]))
        conn.execute("INSERT INTO admin_events(actor_id,action,subject,created_at) VALUES(NULL,'cli_admin_role',?,?)",
                     (f"{user['id']}: {int(not args.revoke)}", int(time.time())))
    print(f"{args.login}: {'права сняты' if args.revoke else 'администратор'}. Изменение действует сразу.")


if __name__ == "__main__":
    main()
