"""공개 서버 배포 전 보안 점검에서 나온 문제의 회귀 테스트.

- 로그인 잠금: 위조 헤더·아이디 공백 변형·IP 바꾸기로 우회되지 않음
- CSRF: 다른 사이트(같은 sslip.io 의 남의 주소 포함)에서 보낸 상태 변경 요청 거절
- 비밀번호 재설정·비활성화 때 웹·PC 알림 프로그램·AI 커넥터 연결을 모두 끊음
- https 에서는 __Host- 쿠키
"""

from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from newsbot import auth
from newsbot.app import create_app
from newsbot.config import BASE_DIR, Settings
from newsbot.db import Database, now

GOOD = {"username": "admin", "password": "admin-password-1"}
BAD = {"username": "admin", "password": "wrong-password"}


@pytest.fixture()
def env(tmp_path: Path):
    settings = Settings(db_path=tmp_path / "t.db", data_dir=tmp_path, rules_path=BASE_DIR / "config/rules.toml")
    db = Database(settings.db_path)
    admin = auth.create_user(db, "admin", "관리자", "admin-password-1", role="admin")
    reporter = auth.create_user(db, "reporter", "기자", "reporter-password-1")
    app = create_app(settings, db, start_poller=False)
    return app, db, admin, reporter


def from_ip(app, ip: str) -> TestClient:
    """실제 접속 IP 가 ip 인 클라이언트 (uvicorn 이 프록시 헤더를 반영한 뒤의 값)."""
    async def wrapped(scope, receive, send):
        if scope["type"] == "http":
            scope = {**scope, "client": (ip, 50000)}
        await app(scope, receive, send)
    return TestClient(wrapped)


# --- 로그인 잠금 -------------------------------------------------------------
def test_spoofed_forwarding_headers_do_not_reset_lock(env):
    app, *_ = env
    c = from_ip(app, "127.0.0.1")  # 같은 PC 의 프록시 뒤라도 헤더를 바꿔 가며 시도
    for i in range(5):
        c.post("/api/login", json=BAD, headers={"CF-Connecting-IP": f"203.0.113.{i}",
                                                 "X-Forwarded-For": f"198.51.100.{i}"})
    r = c.post("/api/login", json=GOOD, headers={"CF-Connecting-IP": "192.0.2.77"})
    assert r.status_code == 429


def test_lock_is_per_real_ip(env):
    app, *_ = env
    attacker, user = from_ip(app, "203.0.113.9"), from_ip(app, "198.51.100.1")
    for _ in range(5):
        attacker.post("/api/login", json=BAD)
    assert attacker.post("/api/login", json=GOOD).status_code == 429
    assert user.post("/api/login", json=GOOD).status_code == 200  # 다른 곳의 진짜 사용자는 로그인됨


def test_username_variants_share_one_counter(env):
    app, *_ = env
    c = from_ip(app, "203.0.113.9")
    for name in ("admin", " admin", "ADMIN", "admin ", "\tAdmin"):
        assert c.post("/api/login", json={"username": name, "password": "wrong-password"}).status_code == 401
    assert c.post("/api/login", json=GOOD).status_code == 429


def test_account_cap_across_ips(env):
    app, *_ = env
    for i in range(auth.MAX_ACCOUNT_FAILS):  # IP 를 바꿔 가며 (각 IP 에서는 4번 이하)
        from_ip(app, f"203.0.113.{i // 4}").post("/api/login", json=BAD)
    assert from_ip(app, "198.51.100.200").post("/api/login", json=GOOD).status_code == 429


def test_device_and_connector_logins_share_limiter(env):
    app, *_ = env
    c = from_ip(app, "203.0.113.9")
    for _ in range(5):
        c.post("/api/device/login", json={"username": " admin", "password": "x" * 10, "name": "PC"})
    assert c.post("/api/login", json=GOOD).status_code == 429


# --- CSRF ---------------------------------------------------------------------
def test_cross_site_post_is_rejected(env):
    app, db, admin, reporter = env
    c = TestClient(app)
    assert c.post("/api/login", json=GOOD).status_code == 200
    url = f"/api/admin/users/{reporter}/active?active=0"
    # 남의 sslip.io 주소에서 자동 제출된 폼
    r = c.post(url, headers={"Origin": "https://5-6-7-8.sslip.io", "Sec-Fetch-Site": "same-site"})
    assert r.status_code == 403
    r = c.post(url, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    assert db.one("SELECT active FROM users WHERE id=?", (reporter,))["active"] == 1
    # 우리 화면에서 보낸 요청은 통과
    r = c.post(url, headers={"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"})
    assert r.status_code == 200
    assert db.one("SELECT active FROM users WHERE id=?", (reporter,))["active"] == 0


def test_cross_site_login_and_consent_rejected(env):
    app, *_ = env
    c = TestClient(app)
    r = c.post("/api/login", json=GOOD, headers={"Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 403
    r = c.post("/oauth/consent", data={"req": "x", "action": "allow"}, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403


def test_device_api_is_not_origin_checked(env):
    """PC 알림 프로그램은 쿠키가 아니라 토큰을 쓰므로 Origin 검사 대상이 아니다."""
    app, *_ = env
    r = TestClient(app).post("/api/device/login", json={"username": "reporter", "password": "reporter-password-1",
                                                         "name": "PC"}, headers={"Origin": "null"})
    assert r.status_code == 200


# --- 연결 끊기 ----------------------------------------------------------------
def device_token(app):
    r = TestClient(app).post("/api/device/login", json={"username": "reporter", "password": "reporter-password-1",
                                                         "name": "PC"})
    assert r.status_code == 200
    return r.json()["token"]


def poll(app, token):
    return TestClient(app).get("/api/device/alerts?wait=0", headers={"Authorization": f"Bearer {token}"})


def test_deactivate_cuts_everything_and_reactivate_does_not_revive(env):
    app, db, admin, reporter = env
    tok = device_token(app)
    rc = TestClient(app)
    assert rc.post("/api/login", json={"username": "reporter", "password": "reporter-password-1"}).status_code == 200
    ac = TestClient(app)
    assert ac.post("/api/login", json=GOOD).status_code == 200
    assert ac.post(f"/api/admin/users/{reporter}/active?active=0").status_code == 200
    assert ac.post(f"/api/admin/users/{reporter}/active?active=1").status_code == 200
    assert poll(app, tok).status_code == 401  # PC 알림 프로그램 토큰은 다시 켜도 되살아나지 않음
    assert rc.get("/api/me").status_code == 401  # 웹 로그인도 끊김


def test_revoke_all_used_by_password_reset(env):
    app, db, admin, reporter = env
    tok = device_token(app)
    auth.revoke_all(db, reporter)
    assert poll(app, tok).status_code == 401


def test_idle_device_token_expires(env):
    app, db, admin, reporter = env
    tok = device_token(app)
    assert poll(app, tok).status_code == 200
    old = (now() - timedelta(days=61)).isoformat(timespec="seconds")
    db.execute("UPDATE devices SET last_seen_at=?, created_at=?", (old, old))
    assert poll(app, tok).status_code == 401
    assert not db.one("SELECT 1 FROM devices")


# --- 쿠키 ---------------------------------------------------------------------
def test_https_uses_host_prefixed_cookie(tmp_path: Path):
    settings = Settings(db_path=tmp_path / "t.db", data_dir=tmp_path, rules_path=BASE_DIR / "config/rules.toml",
                        public_url="https://briefing.example.com")
    db = Database(settings.db_path)
    auth.create_user(db, "admin", "관리자", "admin-password-1", role="admin")
    c = TestClient(create_app(settings, db, start_poller=False), base_url="https://briefing.example.com")
    r = c.post("/api/login", json=GOOD)
    assert r.status_code == 200
    sc = r.headers["set-cookie"]
    assert sc.startswith("__Host-nb_session=") and "Secure" in sc and "Domain" not in sc and "Path=/" in sc
    assert c.get("/api/me").status_code == 200
    # 다른 하위 주소가 Domain 으로 심은 같은 이름의 옛 쿠키는 무시된다
    c2 = TestClient(create_app(settings, db, start_poller=False), base_url="https://briefing.example.com")
    c2.cookies.set("nb_session", "ATTACKER")
    assert c2.get("/api/me").status_code == 401


# --- 화면 파일 캐시: 배포 뒤 기자 브라우저가 옛 스크립트를 쓰지 않게 ----------------------------
def test_static_scripts_are_revalidated(env):
    app, *_ = env
    c = TestClient(app)
    for path in ("/static/app.js", "/static/app.css"):
        r = c.get(path)
        assert r.status_code == 200 and r.headers.get("cache-control") == "no-cache"


def test_index_versions_asset_urls(env):
    app, *_ = env
    html = TestClient(app).get("/").text
    assert "/static/app.js?v=" in html and "/static/app.css?v=" in html


def test_inbox_summary_counts_share_one_snapshot(env):
    from datetime import timedelta

    from newsbot.db import now_iso
    app, db, admin, reporter = env
    old = (now() - timedelta(days=10)).isoformat(timespec="seconds")
    for no, seen in (("R1", now_iso()), ("R2", now_iso()), ("R3", old)):
        db.execute("""INSERT INTO disclosures(rcept_no, corp_code, corp_name, report_nm, rcept_dt, level, keyword,
                      is_correction, watched, first_seen_at) VALUES(?, 'A', '회사', '제목', '20261201', 'red', '-', 0, 1, ?)""",
                   (no, seen))
    db.execute("INSERT INTO claims(rcept_no, user_id, claimed_at) VALUES('R1', ?, ?)", (reporter, now_iso()))
    c = TestClient(app)
    assert c.post("/api/login", json=GOOD).status_code == 200
    n = c.get("/api/counts").json()
    assert (n["red_all"], n["inbox_red"], n["inbox_red_unclaimed"]) == (3, 2, 1)
