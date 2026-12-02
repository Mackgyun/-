"""비밀번호 해시, 세션, 초대 코드, 로그인 실패 제한."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import threading
import time
from datetime import timedelta

from .db import Database, now, now_iso

SESSION_DAYS = 30
INVITE_DAYS = 7
MAX_FAILS = 5            # 같은 아이디·같은 IP
MAX_ACCOUNT_FAILS = 20   # 같은 아이디, IP 상관없이 (IP를 바꿔 가며 시도하는 경우)
LOCK_SECONDS = 600

_SCRYPT = {"n": 2**14, "r": 8, "p": 1, "dklen": 32}


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, **_SCRYPT)
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(digest).decode()


def verify_password(password: str, stored: str) -> bool:
    try:
        _, salt_b64, digest_b64 = stored.split("$")
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(digest_b64)
    except ValueError:
        return False
    actual = hashlib.scrypt(password.encode(), salt=salt, **_SCRYPT)
    return hmac.compare_digest(actual, expected)


def validate_password(password: str) -> str | None:
    if len(password) < 10:
        return "비밀번호는 10자 이상이어야 합니다."
    return None


def normalize_username(username: str) -> str:
    return (username or "").strip().lower()


class LoginLimiter:
    """로그인 실패 제한 (메모리 기준).

    아이디·IP별 연속 5회, 아이디 하나에 IP를 바꿔 가며 20회 실패하면 10분 잠근다.
    아이디는 앞뒤 공백·대소문자를 정리한 뒤 세므로 ' admin' 같은 변형으로 우회할 수 없다.
    """

    MAX_KEYS = 10000

    def __init__(self):
        self._fails: dict[str, tuple[int, float]] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _keys(username: str, ip: str) -> list[tuple[str, int]]:
        u = normalize_username(username)[:64]
        return [(f"{u}|{ip}", MAX_FAILS), (f"acct:{u}", MAX_ACCOUNT_FAILS)]

    def _locked_key(self, key: str, limit: int) -> bool:
        count, since = self._fails.get(key, (0, 0.0))
        if count >= limit and time.monotonic() - since < LOCK_SECONDS:
            return True
        if count >= limit:
            self._fails.pop(key, None)
        return False

    def locked(self, username: str, ip: str) -> bool:
        with self._lock:
            return any(self._locked_key(k, n) for k, n in self._keys(username, ip))

    def fail(self, username: str, ip: str) -> None:
        with self._lock:
            t = time.monotonic()
            if len(self._fails) >= self.MAX_KEYS:  # 오래된 기록 정리 (메모리가 끝없이 늘지 않게)
                for k in [k for k, (_, since) in self._fails.items() if t - since >= LOCK_SECONDS]:
                    del self._fails[k]
            for k, _ in self._keys(username, ip):
                count, _since = self._fails.get(k, (0, 0.0))
                self._fails[k] = (count + 1, t)

    def reset(self, username: str, ip: str) -> None:
        """로그인 성공: 이 IP의 연속 실패만 지운다 (아이디 전체 기록은 시간이 지나야 풀린다)."""
        with self._lock:
            self._fails.pop(self._keys(username, ip)[0][0], None)


def create_user(db: Database, username: str, display_name: str, password: str, role: str = "reporter") -> int:
    with db.tx() as c:
        cur = c.execute(
            "INSERT INTO users(username, display_name, pw_hash, role, created_at) VALUES(?,?,?,?,?)",
            (username.strip().lower(), display_name.strip(), hash_password(password), role, now_iso()),
        )
        return int(cur.lastrowid)


_DUMMY_HASH = hash_password("timing-equalizer")  # 없는 아이디 비교용 (한 번만 만든다)


def authenticate(db: Database, username: str, password: str) -> dict | None:
    user = db.one("SELECT * FROM users WHERE username=? AND active=1", (normalize_username(username),))
    if user and verify_password(password, user["pw_hash"]):
        return user
    # 존재하지 않는 아이디도 같은 시간이 걸리도록 해시 한 번 계산 (있는 아이디와 똑같이 1회)
    if not user:
        verify_password(password, _DUMMY_HASH)
    return None


def revoke_all(db: Database, user_id: int) -> None:
    """이 계정의 모든 로그인을 끊는다: 웹 세션, PC 알림 프로그램, AI 커넥터(MCP) 토큰.
    비밀번호를 바꾸거나 계정을 비활성화할 때 부른다."""
    with db.tx() as c:
        c.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
        c.execute("DELETE FROM devices WHERE user_id=?", (user_id,))
        c.execute("DELETE FROM oauth_tokens WHERE user_id=?", (user_id,))


def create_session(db: Database, user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    expires = (now() + timedelta(days=SESSION_DAYS)).isoformat(timespec="seconds")
    db.execute("INSERT INTO sessions(token, user_id, expires_at) VALUES(?,?,?)", (token, user_id, expires))
    db.execute("DELETE FROM sessions WHERE expires_at < ?", (now_iso(),))
    return token


def session_user(db: Database, token: str | None) -> dict | None:
    if not token:
        return None
    return db.one(
        """SELECT u.id, u.username, u.display_name, u.role FROM sessions s
           JOIN users u ON u.id = s.user_id
           WHERE s.token=? AND s.expires_at > ? AND u.active=1""",
        (token, now_iso()),
    )


def delete_session(db: Database, token: str) -> None:
    db.execute("DELETE FROM sessions WHERE token=?", (token,))


def create_invite(db: Database, created_by: int | None, role: str = "reporter") -> str:
    code = secrets.token_urlsafe(12)
    expires = (now() + timedelta(days=INVITE_DAYS)).isoformat(timespec="seconds")
    db.execute(
        "INSERT INTO invites(code, role, created_by, created_at, expires_at) VALUES(?,?,?,?,?)",
        (code, role, created_by, now_iso(), expires),
    )
    return code


def redeem_invite(db: Database, code: str, username: str, display_name: str, password: str) -> int:
    """초대 코드로 가입. 실패하면 ValueError(사용자에게 보여줄 문구)."""
    problem = validate_password(password)
    if problem:
        raise ValueError(problem)
    if not username.strip() or not display_name.strip():
        raise ValueError("아이디와 이름을 입력하세요.")
    with db.tx() as c:
        inv = c.execute(
            "SELECT * FROM invites WHERE code=? AND used_by IS NULL AND expires_at > ?", (code, now_iso())
        ).fetchone()
        if not inv:
            raise ValueError("초대 링크가 만료됐거나 이미 사용됐습니다.")
        if c.execute("SELECT 1 FROM users WHERE username=?", (username.strip().lower(),)).fetchone():
            raise ValueError("이미 있는 아이디입니다.")
        cur = c.execute(
            "INSERT INTO users(username, display_name, pw_hash, role, created_at) VALUES(?,?,?,?,?)",
            (username.strip().lower(), display_name.strip(), hash_password(password), inv["role"], now_iso()),
        )
        user_id = int(cur.lastrowid)
        c.execute("UPDATE invites SET used_by=?, used_at=? WHERE code=?", (user_id, now_iso(), code))
        return user_id
