"""
Admin tool: create users, reset passwords, list or delete users.

Usage (inside the container):
    docker exec -it annotator python add_user.py ravi            # prompts for password
    docker exec -it annotator python add_user.py ravi --reset    # change an existing user's password
    docker exec annotator python add_user.py ravi -p 's3cret!'   # non-interactive (visible in shell history)
    docker exec annotator python add_user.py --list
    docker exec annotator python add_user.py ravi --delete       # removes login; keeps their save history

The database is $ANNOTATOR_DB (set to /app/data/annotator.db in the image),
or pass --db explicitly.
"""

import argparse
import getpass
import sqlite3
import sys

import server


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("username", nargs="?")
    p.add_argument("-p", "--password", help="Password (omit to be prompted)")
    p.add_argument("--reset", action="store_true", help="Change the password of an existing user")
    p.add_argument("--delete", action="store_true", help="Delete the user's login (history is kept)")
    p.add_argument("--list", action="store_true", help="List all users")
    p.add_argument("--db", help="Path to the SQLite DB (default: $ANNOTATOR_DB)")
    args = p.parse_args()

    if args.db:
        server.DB_PATH = server.Path(args.db).resolve()
    server.init_db()

    if args.list:
        with server.db() as conn:
            for r in conn.execute("SELECT username, created_at FROM users ORDER BY username"):
                print(f"{r['username']:<32} created {r['created_at']}")
        return

    if not args.username:
        p.error("username is required")
    username = args.username.strip()
    if not server.USERNAME_RE.match(username):
        sys.exit("Username must be 3-32 chars: letters, digits, _ . -")

    with server.db() as conn:
        row = conn.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()

        if args.delete:
            if not row:
                sys.exit(f"No such user: {username}")
            conn.execute("DELETE FROM sessions WHERE user_id = ?", (row["id"],))
            # keep annotation_events (FK) -- just disable the login
            conn.execute("UPDATE users SET password_hash = '!' WHERE id = ?", (row["id"],))
            print(f"Disabled login for {username} (their save history is kept).")
            return

        if row and not args.reset:
            sys.exit(f"User '{username}' already exists. Use --reset to change their password.")
        if not row and args.reset:
            sys.exit(f"No such user: {username}")

        password = args.password
        if password is None:
            password = getpass.getpass("Password: ")
            if password != getpass.getpass("Repeat password: "):
                sys.exit("Passwords do not match.")
        if len(password) < 6:
            sys.exit("Password must be at least 6 characters.")

        if row:
            conn.execute("UPDATE users SET password_hash = ? WHERE id = ?",
                         (server.hash_password(password), row["id"]))
            conn.execute("DELETE FROM sessions WHERE user_id = ?", (row["id"],))  # log out old sessions
            print(f"Password updated for {username}.")
        else:
            conn.execute(
                "INSERT INTO users (username, password_hash, created_at) VALUES (?, ?, ?)",
                (username, server.hash_password(password), server.now_iso()),
            )
            print(f"Created user {username}.")


if __name__ == "__main__":
    main()
