import getpass
import hashlib
import json
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager


class DeviceLogouts:
    def __init__(self, path):
        self.path = path
        with self.connect() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS device_logouts (
                    device TEXT PRIMARY KEY,
                    expires INTEGER NOT NULL,
                    notify_peer INTEGER NOT NULL
                )
            """)

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            yield db

    def add(self, devices, expires, notify_peer):
        with self.connect() as db:
            db.executemany(
                """
                INSERT INTO device_logouts (device, expires, notify_peer) VALUES (?, ?, ?)
                ON CONFLICT (device) DO UPDATE SET
                    expires = MAX(excluded.expires, device_logouts.expires),
                    notify_peer = MAX(excluded.notify_peer, device_logouts.notify_peer)
            """,
                [(device, expires, notify_peer) for device in devices],
            )

    def contains(self, device):
        with self.connect() as db:
            row = db.execute(
                "SELECT 1 FROM device_logouts WHERE device = ? AND expires > ?",
                (device, int(time.time())),
            ).fetchone()
        return row is not None

    def pending(self, limit):
        with self.connect() as db:
            db.execute("DELETE FROM device_logouts WHERE expires <= ?", (int(time.time()),))
            return [
                device
                for (device,) in db.execute(
                    "SELECT device FROM device_logouts WHERE notify_peer ORDER BY device LIMIT ?",
                    (limit,),
                )
            ]

    def sent(self, devices):
        with self.connect() as db:
            db.executemany(
                "UPDATE device_logouts SET notify_peer = 0 WHERE device = ?",
                [(device,) for device in devices],
            )


def password_digest(password, salt):
    return hashlib.scrypt(
        password.encode(), salt=salt, n=32768, r=8, p=1, maxmem=64 * 1024 * 1024, dklen=32
    )


def make_auth(password):
    if not 1 <= len(password.encode()) <= 512:
        raise ValueError("Password must be from 1 to 512 UTF-8 bytes")
    salt = secrets.token_bytes(16)
    return {
        "salt": salt.hex(),
        "digest": password_digest(password, salt).hex(),
        "session_key": secrets.token_hex(32),
        "peer_token": secrets.token_hex(32),
    }


if __name__ == "__main__":
    password = getpass.getpass("Shared password: ")
    if password != getpass.getpass("Confirm shared password: "):
        raise SystemExit("Passwords differ")
    print(json.dumps(make_auth(password)))
