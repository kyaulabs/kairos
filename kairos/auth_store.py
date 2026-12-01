"""Gateway identities, independent of the worker and all trading stores."""

import argparse
import getpass
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import sys
import warnings
from contextlib import closing
from pathlib import Path

from kairos.restart import Control


def password_hash(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, n=2**15, r=8, p=3, maxmem=64 << 20)


class Identities:
    def __init__(self, directory):
        path = Path(directory) / "auth.sqlite3"
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        directory_info = path.parent.stat()
        if directory_info.st_uid != os.getuid() or directory_info.st_mode & 0o022:
            raise PermissionError(
                "Authentication directory must be service-owned and not writable by others"
            )
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            Control.private(fd)
        finally:
            os.close(fd)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA foreign_keys=ON;
            CREATE TABLE IF NOT EXISTS users (
                id BLOB PRIMARY KEY, name TEXT UNIQUE NOT NULL, salt BLOB NOT NULL, hash BLOB NOT NULL);
            CREATE TABLE IF NOT EXISTS security_keys (
                id BLOB PRIMARY KEY, user BLOB NOT NULL REFERENCES users(id), name TEXT NOT NULL,
                credential BLOB NOT NULL, counter INTEGER NOT NULL);
            CREATE TRIGGER IF NOT EXISTS limit_keys BEFORE INSERT ON security_keys
                WHEN (SELECT count(*) FROM security_keys WHERE user=NEW.user) >= 5
                BEGIN SELECT RAISE(ABORT, 'Five security keys already registered'); END;
        """)

    def close(self):
        self.db.close()

    def create(self, name, password):
        if not re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", name):
            raise ValueError(
                "Use 1–64 letters, numbers, dots, underscores or hyphens for the username"
            )
        if not 12 <= len(password) <= 256:
            raise ValueError("Use a password of 12–256 characters")
        salt = secrets.token_bytes(16)
        with self.db:
            self.db.execute(
                "INSERT INTO users VALUES (?,?,?,?)",
                (
                    secrets.token_bytes(32),
                    name,
                    salt,
                    password_hash(password, salt),
                ),
            )

    def user(self, name):
        return self.db.execute("SELECT * FROM users WHERE name=?", (name,)).fetchone()

    @staticmethod
    def password_matches(row, password):
        # Missing users incur the same KDF cost and return the same login response.
        value = password_hash(password, row["salt"] if row else bytes(16))
        return (
            hmac.compare_digest(value, row["hash"] if row else bytes(len(value)))
            and row is not None
        )

    def keys(self, user):
        return self.db.execute(
            "SELECT * FROM security_keys WHERE user=? ORDER BY rowid", (user,)
        ).fetchall()


def main():
    parser = argparse.ArgumentParser(description="Create a password-only KAIROS dashboard user")
    parser.add_argument("action", choices=["create-user"])
    parser.add_argument("username")
    parser.add_argument(
        "--data-dir", default=os.environ.get("DATA_DIR", "data"), help="Gateway's DATA_DIR"
    )
    args = parser.parse_args()
    if not sys.stdin.isatty():
        parser.exit(
            1,
            "Run this command interactively; passwords are not accepted from stdin or arguments.\n",
        )
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            password = getpass.getpass("New password: ")
            confirmation = getpass.getpass("Confirm password: ")
        except getpass.GetPassWarning:
            parser.exit(1, "Cannot safely hide the password on this terminal.\n")
    if password != confirmation:
        parser.exit(1, "Passwords do not match.\n")
    os.umask(0o077)
    try:
        with closing(Identities(args.data_dir)) as store:
            store.create(args.username, password)
    except sqlite3.IntegrityError:
        parser.exit(1, "User already exists; no credentials changed.\n")
    except ValueError as exc:
        parser.exit(1, f"{exc}\n")
    print(f"Created password-only user {args.username}.")
