from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import sqlite3
import stat
import time
from contextlib import contextmanager
from pathlib import Path
from threading import BoundedSemaphore

_HASH_SLOTS = BoundedSemaphore(2)
_DUMMY_SALT = b"\0" * 16
_DUMMY_VERIFIER = b"\0" * 32

_SCHEMA = """
CREATE TABLE IF NOT EXISTS profiles (
    user_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL DEFAULT '',
    location TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    salt BLOB,
    verifier BLOB,
    scheme INTEGER,
    auth_version INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS login_attempts (
    bucket TEXT PRIMARY KEY,
    window INTEGER NOT NULL,
    attempts INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS revoked_sessions (
    digest BLOB PRIMARY KEY,
    expires_at REAL NOT NULL
);
"""


def _scrypt(password: str, salt: bytes) -> bytes:
    with _HASH_SLOTS:
        return hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=32768,
            r=8,
            p=3,
            maxmem=64 * 1024 * 1024,
            dklen=32,
        )


def valid_password(password: str, *, new: bool = False) -> bool:
    if not isinstance(password, str) or not password or "\0" in password:
        return False
    try:
        return len(password.encode("utf-8")) <= 256 and (not new or len(password) >= 15)
    except UnicodeEncodeError:
        return False


class WebProfiles:
    def __init__(self, storage: Path) -> None:
        self._directory = storage / "web-profiles"
        self._path = self._directory / "profiles.sqlite3"

    @staticmethod
    def _require_private(path: Path, is_type) -> None:
        info = path.lstat()
        if (
            not is_type(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise PermissionError("Unsafe profile storage permissions")

    @contextmanager
    def _connect(self, *, write: bool = False):
        if write:
            self._directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._require_private(self._directory, stat.S_ISDIR)
        if write:
            try:
                fd = os.open(
                    self._path,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                )
            except FileExistsError:
                pass
            else:
                os.close(fd)
        self._require_private(self._path, stat.S_ISREG)
        mode = "rw" if write else "ro"
        conn = sqlite3.connect(f"{self._path.resolve().as_uri()}?mode={mode}", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            if write:
                conn.executescript(_SCHEMA)
                conn.execute("BEGIN IMMEDIATE")
            with conn:
                yield conn
        finally:
            conn.close()

    def read(self, user_id: str):
        try:
            with self._connect() as conn:
                return conn.execute(
                    "SELECT * FROM profiles WHERE user_id = ?", (user_id,)
                ).fetchone()
        except FileNotFoundError:
            return None

    def reserve_login(self, username: str) -> bool:
        window = int(time.time()) // 60
        account = hashlib.sha256(username.encode("utf-8")).hexdigest()
        with self._connect(write=True) as conn:
            conn.execute("DELETE FROM login_attempts WHERE window < ?", (window,))
            limits = (("*", 40), (account, 8))
            for key, limit in limits:
                row = conn.execute(
                    "SELECT attempts FROM login_attempts WHERE bucket = ?", (key,)
                ).fetchone()
                if row and row["attempts"] >= limit:
                    return False
            for key, _ in limits:
                conn.execute(
                    "INSERT INTO login_attempts VALUES (?, ?, 1) "
                    "ON CONFLICT(bucket) DO UPDATE SET attempts = attempts + 1",
                    (key, window),
                )
        return True

    def has_storage(self) -> bool:
        try:
            self._require_private(self._directory, stat.S_ISDIR)
            self._require_private(self._path, stat.S_ISREG)
        except FileNotFoundError:
            return False
        return True

    @staticmethod
    def check_password(row, password: str) -> bool:
        if not valid_password(password):
            return False
        configured = row is not None and row["scheme"] == 1
        salt = row["salt"] if row is not None and configured else _DUMMY_SALT
        verifier = (
            row["verifier"] if row is not None and configured else _DUMMY_VERIFIER
        )
        return hmac.compare_digest(_scrypt(password, salt), verifier) and configured

    @staticmethod
    def _check_version(conn, user_id: str, version: int) -> None:
        conn.execute(
            "INSERT OR IGNORE INTO profiles (user_id, created_at) VALUES (?, ?)",
            (user_id, int(time.time())),
        )
        row = conn.execute(
            "SELECT auth_version FROM profiles WHERE user_id = ?", (user_id,)
        ).fetchone()
        if row["auth_version"] != version:
            raise PermissionError("Session has been revoked")

    def update(self, user_id: str, version: int, name: str, location: str) -> None:
        with self._connect(write=True) as conn:
            self._check_version(conn, user_id, version)
            conn.execute(
                "UPDATE profiles SET display_name = ?, location = ? WHERE user_id = ?",
                (name, location, user_id),
            )

    def change_password(
        self, user_id: str, username: str, version: int, current: str, new: str
    ) -> bool:
        if not valid_password(new, new=True):
            return False
        row = self.read(user_id)
        if row and row["scheme"] is not None:
            if not self.reserve_login(username) or not self.check_password(
                row, current
            ):
                return False
        elif current:
            return False
        salt = secrets.token_bytes(16)
        verifier = _scrypt(new, salt)
        with self._connect(write=True) as conn:
            self._check_version(conn, user_id, version)
            conn.execute(
                "UPDATE profiles SET salt = ?, verifier = ?, scheme = 1, "
                "auth_version = auth_version + 1 WHERE user_id = ?",
                (salt, verifier, user_id),
            )
        return True

    def revoke_session(self, nonce: str, expires_at: float) -> None:
        digest = hashlib.sha256(nonce.encode("ascii")).digest()
        with self._connect(write=True) as conn:
            conn.execute(
                "DELETE FROM revoked_sessions WHERE expires_at <= ?", (time.time(),)
            )
            conn.execute(
                "INSERT OR REPLACE INTO revoked_sessions VALUES (?, ?)",
                (digest, expires_at),
            )

    def is_revoked(self, nonce: str) -> bool:
        try:
            with self._connect() as conn:
                digest = hashlib.sha256(nonce.encode("ascii")).digest()
                return (
                    conn.execute(
                        "SELECT 1 FROM revoked_sessions WHERE digest = ? AND expires_at > ?",
                        (digest, time.time()),
                    ).fetchone()
                    is not None
                )
        except FileNotFoundError:
            return False
