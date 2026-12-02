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

    아이디·IP별 5회, 아이디 하나에 IP를 바꿔 가며 20회 실패하면 10분 잠근다.
    - 아이디는 앞뒤 공백·대소문자를 정리한 뒤 센다 (' admin' 같은 변형으로 우회 불가)
    - 비밀번호 확인 중인 시도도 센다 (동시에 여러 요청을 보내 한도를 넘기지 못하게)
    - 실패 기록은 마지막 실패 뒤 10분이 지나면 사라진다 (예전 오타가 쌓여 잠기지 않게)
    사용: with limiter.attempt(아이디, ip) as att: if att.locked: 429 ... att.failed() / att.succeeded()
    """

    MAX_KEYS = 10000

    def __init__(self):
        self._fails: dict[str, tuple[int, float]] = {}
        self._pending: dict[str, int] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _keys(username: str, ip: str) -> list[tuple[str, int]]:
        u = normalize_username(username)[:64]
        return [(f"{u}|{ip}", MAX_FAILS), (f"acct:{u}", MAX_ACCOUNT_FAILS)]

    def _count(self, key: str, t: float) -> int:
        count, since = self._fails.get(key, (0, 0.0))
        if count and t - since >= LOCK_SECONDS:
            self._fails.pop(key, None)
            return 0
        return count

    def _prune(self, t: float, keep: set[str]) -> None:
        """이번에 쓸 키(keep)는 지우지 않고, 그것들을 넣은 뒤에도 상한을 넘지 않게 자리를 만든다."""
        room = sum(1 for k in keep if k not in self._fails)
        if len(self._fails) + room <= self.MAX_KEYS:
            return
        for k in [k for k, (_, since) in self._fails.items() if t - since >= LOCK_SECONDS and k not in keep]:
            del self._fails[k]
        while len(self._fails) + room > self.MAX_KEYS:  # 그래도 많으면 가장 오래된 것부터 (이번 키 제외)
            others = [k for k in self._fails if k not in keep]
            if not others:
                break
            del self._fails[min(others, key=lambda k: self._fails[k][1])]

    def attempt(self, username: str, ip: str) -> "_Attempt":
        keys = self._keys(username, ip)
        with self._lock:
            t = time.monotonic()
            locked = any(self._count(k, t) + self._pending.get(k, 0) >= n for k, n in keys)
            if not locked:
                for k, _ in keys:
                    self._pending[k] = self._pending.get(k, 0) + 1
        return _Attempt(self, keys, locked)

    def _finish(self, keys, failed: bool) -> None:
        with self._lock:
            t = time.monotonic()
            for k, _ in keys:
                left = self._pending.get(k, 0) - 1
                if left > 0:
                    self._pending[k] = left
                else:
                    self._pending.pop(k, None)
            if failed:
                self._prune(t, {k for k, _ in keys})
                for k, _ in keys:
                    self._fails[k] = (self._count(k, t) + 1, t)
            else:  # 로그인 성공: 이 IP의 연속 실패만 지운다 (아이디 전체 기록은 시간이 지나야 풀린다)
                self._fails.pop(keys[0][0], None)

    # 예전 방식 (테스트·도구용)
    def locked(self, username: str, ip: str) -> bool:
        with self._lock:
            t = time.monotonic()
            return any(self._count(k, t) >= n for k, n in self._keys(username, ip))


class _Attempt:
    def __init__(self, limiter: LoginLimiter, keys, locked: bool):
        self.limiter, self.keys, self.locked, self._done = limiter, keys, locked, locked

    def failed(self) -> None:
        if not self._done:
            self._done = True
            self.limiter._finish(self.keys, True)

    def succeeded(self) -> None:
        if not self._done:
            self._done = True
            self.limiter._finish(self.keys, False)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        if not self._done:  # 예외 등으로 결과 없이 끝나면 확인 중 표시만 풀고 실패로 세지 않는다
            self._done = True
            with self.limiter._lock:
                for k, _ in self.keys:
                    left = self.limiter._pending.get(k, 0) - 1
                    if left > 0:
                        self.limiter._pending[k] = left
                    else:
                        self.limiter._pending.pop(k, None)
        return False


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


def revoke_all(db: Database, user_id: int, *, pw_hash: str | None = None, active: int | None = None) -> None:
    """이 계정의 모든 로그인을 끊는다: 웹 세션, PC 알림 프로그램, AI 커넥터(MCP) 토큰과 아직 안 쓴 인가 코드.
    비밀번호 변경·비활성화와 한 트랜잭션으로 처리하고 로그인 세대(auth_epoch)를 올린다.
    그래서 이 순간 비밀번호 확인을 막 끝낸 요청도 새 세션·토큰을 만들지 못한다."""
    with db.tx() as c:
        if pw_hash is not None:
            c.execute("UPDATE users SET pw_hash=? WHERE id=?", (pw_hash, user_id))
        if active is not None:
            c.execute("UPDATE users SET active=? WHERE id=?", (1 if active else 0, user_id))
        c.execute("UPDATE users SET auth_epoch=auth_epoch+1 WHERE id=?", (user_id,))
        c.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
        c.execute("DELETE FROM devices WHERE user_id=?", (user_id,))
        c.execute("DELETE FROM oauth_tokens WHERE user_id=?", (user_id,))
        c.execute("DELETE FROM oauth_codes WHERE user_id=?", (user_id,))


def still_valid(c, user_id: int, epoch: int | None) -> bool:
    """트랜잭션 안에서: 계정이 살아 있고, 로그인을 시작한 뒤 재설정·비활성화가 없었는가."""
    row = c.execute("SELECT active, auth_epoch FROM users WHERE id=?", (user_id,)).fetchone()
    return bool(row and row["active"] and (epoch is None or row["auth_epoch"] == epoch))


def create_session(db: Database, user_id: int, epoch: int | None = None) -> str:
    """세션을 만든다. epoch 는 비밀번호를 확인한 순간의 로그인 세대 (그 사이 재설정됐으면 PermissionError)."""
    token = secrets.token_urlsafe(32)
    expires = (now() + timedelta(days=SESSION_DAYS)).isoformat(timespec="seconds")
    with db.tx() as c:
        if not still_valid(c, user_id, epoch):
            raise PermissionError("로그인 정보가 바뀌었습니다. 다시 로그인하세요.")
        c.execute("INSERT INTO sessions(token, user_id, expires_at) VALUES(?,?,?)", (token, user_id, expires))
        c.execute("DELETE FROM sessions WHERE expires_at < ?", (now_iso(),))
    return token


def session_user(db: Database, token: str | None) -> dict | None:
    if not token:
        return None
    return db.one(
        """SELECT u.id, u.username, u.display_name, u.role, u.auth_epoch FROM sessions s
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
    """초대 코드로 가입. 실패하면 ValueError(사용자에게 보여줄 문구).
    새 계정의 로그인 세대는 0 이다 (가입 직후 세션은 create_session(db, id, 0) 으로 만든다)."""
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
