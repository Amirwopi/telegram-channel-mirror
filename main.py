#!/usr/bin/env python3
"""Entrypoint for the zero-.env Telegram Channel Mirror web management panel and 24/7 engine."""

from __future__ import annotations

import argparse
import getpass
import sys

import uvicorn

from app.config import load_config
from app.database import Database
from app.security import SecretBox, hash_password
from app.web import build_container, create_app


def _handle_reset_admin(args: argparse.Namespace) -> int:
    """Create or reset the web panel admin credentials from CLI."""
    config = load_config(data_dir_override=args.data_dir)
    db = Database(config.db_path, SecretBox(config.secret_key))
    try:
        username = (args.username or "admin").strip()
        password = args.password
        if not password:
            password = getpass.getpass(f"New password for '{username}' (min 8 chars): ")
            confirm = getpass.getpass("Confirm new password: ")
            if password != confirm:
                print("Error: passwords do not match.", file=sys.stderr)
                return 1

        if len(password) < 8:
            print("Error: password must be at least 8 characters.", file=sys.stderr)
            return 1

        if not db.has_users():
            user = db.create_user(username, password)
            print(f"Admin user '{user['username']}' created successfully.")
            return 0

        pw_hash = hash_password(password)
        with db._lock, db._conn:  # noqa: SLF001 - intentional CLI recovery command
            row = db._conn.execute(  # noqa: SLF001
                "SELECT id, username FROM users WHERE username = ? OR id = 1 ORDER BY id ASC LIMIT 1",
                (username,),
            ).fetchone()
            if not row:
                db.create_user(username, password)
                print(f"Admin user '{username}' created successfully.")
                return 0
            user_id = int(row["id"])
            db._conn.execute(  # noqa: SLF001
                "UPDATE users SET username = ?, password_hash = ?, updated_at = strftime('%s','now') WHERE id = ?",
                (username, pw_hash, user_id),
            )
            db._conn.execute("DELETE FROM web_sessions WHERE user_id = ?", (user_id,))  # noqa: SLF001
        print(f"Admin credentials reset for '{username}'. All previous web sessions were revoked.")
        return 0
    finally:
        db.close()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Self-hosted Telegram Channel Mirror with Web Management Panel (no .env required)"
    )
    parser.add_argument("--host", default=None, help="Bind host (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=None, help="Bind port (default: 8080)")
    parser.add_argument("--data-dir", default=None, help="Persistent data folder (default: ./data)")
    parser.add_argument(
        "--reset-admin",
        action="store_true",
        help="Reset or create the web panel admin username/password and exit",
    )
    parser.add_argument("--username", default=None, help="Admin username (used with --reset-admin)")
    parser.add_argument("--password", default=None, help="Admin password (used with --reset-admin)")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    if args.reset_admin:
        raise SystemExit(_handle_reset_admin(args))

    config = load_config(
        data_dir_override=args.data_dir,
        host_override=args.host,
        port_override=args.port,
    )

    container = build_container(config=config)
    app = create_app(container=container)

    uvicorn.run(
        app,
        host=config.web_host,
        port=config.web_port,
        log_level="warning",
        access_log=False,
    )


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped.")
