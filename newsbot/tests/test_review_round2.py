"""Codex 재검수(0e24343)에서 나온 남은 문제의 회귀 테스트."""

import asyncio
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from newsbot import auth
from newsbot.app import create_app
from newsbot.config import BASE_DIR, Settings
from newsbot.db import Database
from newsbot.govdata import GovClient, _ymd, redact_keys
from tests.test_govdata import env  # noqa: F401 - pytest 픽스처
from tests.test_mcp import REDIRECT, init, pkce, register, start_authorize
from tests.test_mcp import env as mcp_env  # noqa: F401


# --- 연결 끊기: 아직 안 쓴 인가 코드, 경합 --------------------------------------------
def _approved_code(client):
    from urllib.parse import parse_qs, urlparse

    client_id = register(client).json()["client_id"]
    verifier, challenge = pkce()
    req = start_authorize(client, client_id, challenge)
    r = client.post("/oauth/consent", data={"req": req, "action": "allow", "username": "reporter",
                                            "password": "reporter-password-1"}, follow_redirects=False)
    code = parse_qs(urlparse(r.headers["location"]).query)["code"][0]
    return client_id, code, verifier


def test_unused_authorization_code_dies_with_revoke(mcp_env):  # noqa: F811
    client, db, uid = mcp_env
    client_id, code, verifier = _approved_code(client)
    auth.revoke_all(db, uid, pw_hash=auth.hash_password("new-password-123"))
    tok = client.post("/token", data={"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
                                      "client_id": client_id, "code_verifier": verifier})
    assert tok.status_code == 400


def test_refresh_token_can_be_used_only_once(mcp_env):  # noqa: F811
    client, db, uid = mcp_env
    client_id, code, verifier = _approved_code(client)
    tok = client.post("/token", data={"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
                                      "client_id": client_id, "code_verifier": verifier}).json()
    first = client.post("/token", data={"grant_type": "refresh_token", "refresh_token": tok["refresh_token"],
                                        "client_id": client_id})
    second = client.post("/token", data={"grant_type": "refresh_token", "refresh_token": tok["refresh_token"],
                                         "client_id": client_id})
    assert first.status_code == 200 and second.status_code == 400
    assert init(client, first.json()["access_token"]).status_code == 200


def test_login_that_raced_a_password_reset_gets_no_session(tmp_path: Path):
    db = Database(tmp_path / "t.db")
    uid = auth.create_user(db, "r", "기자", "reporter-password-1")
    user = auth.authenticate(db, "r", "reporter-password-1")  # 비밀번호 확인까지 끝난 요청
    auth.revoke_all(db, uid, pw_hash=auth.hash_password("new-password-123"))  # 그 사이 재설정
    with pytest.raises(PermissionError):
        auth.create_session(db, uid, user["auth_epoch"])
    from newsbot.push import Pusher  # noqa: F401 - add_device 도 같은 검사

    # 비활성화 → 재활성화 사이에 끼어도 마찬가지
    user = auth.authenticate(db, "r", "new-password-123")
    auth.revoke_all(db, uid, active=0)
    db.execute("UPDATE users SET active=1 WHERE id=?", (uid,))
    with pytest.raises(PermissionError):
        auth.create_session(db, uid, user["auth_epoch"])
    assert not db.one("SELECT 1 FROM sessions WHERE user_id=?", (uid,))


# --- 로그인 잠금: 동시 요청, 기록 만료 ----------------------------------------------
def test_concurrent_attempts_count_toward_lock():
    lim = auth.LoginLimiter()
    held = [lim.attempt("admin", "1.2.3.4") for _ in range(auth.MAX_FAILS)]  # 모두 비밀번호 확인 중
    assert not any(a.locked for a in held)
    assert lim.attempt("admin", "1.2.3.4").locked  # 6번째는 결과를 기다리지 않고 막힘
    for a in held:
        a.failed()
    assert lim.attempt(" ADMIN ", "1.2.3.4").locked


def test_old_failures_expire(monkeypatch):
    lim = auth.LoginLimiter()
    t = [1000.0]
    monkeypatch.setattr(auth.time, "monotonic", lambda: t[0])
    for _ in range(auth.MAX_FAILS - 1):
        with lim.attempt("admin", "1.2.3.4") as a:
            a.failed()
    t[0] += auth.LOCK_SECONDS + 1  # 10분 넘게 지난 오타는 잊는다
    with lim.attempt("admin", "1.2.3.4") as a:
        a.failed()
    assert not lim.attempt("admin", "1.2.3.4").locked


def test_attempt_without_result_releases_slot():
    lim = auth.LoginLimiter()
    for _ in range(auth.MAX_FAILS + 2):
        with pytest.raises(RuntimeError):
            with lim.attempt("admin", "1.2.3.4") as a:
                assert not a.locked
                raise RuntimeError("DB 오류")
    assert not lim.attempt("admin", "1.2.3.4").locked


# --- CSRF: 두 헤더를 각각 검사 ----------------------------------------------------
def test_origin_checked_even_with_same_origin_fetch_site(tmp_path: Path):
    settings = Settings(db_path=tmp_path / "t.db", data_dir=tmp_path, rules_path=BASE_DIR / "config/rules.toml")
    db = Database(settings.db_path)
    auth.create_user(db, "admin", "관리자", "admin-password-1", role="admin")
    c = TestClient(create_app(settings, db, start_poller=False))
    r = c.post("/api/login", json={"username": "admin", "password": "admin-password-1"},
               headers={"Sec-Fetch-Site": "same-origin", "Origin": "https://evil.example"})
    assert r.status_code == 403
    r = c.post("/api/login", json={"username": "admin", "password": "admin-password-1"},
               headers={"Origin": "https://testserver"})  # 스킴이 다르면 다른 출처
    assert r.status_code == 403


# --- 숫자 대조 경계 ---------------------------------------------------------------
def test_number_check_signs_and_comma_runs():
    from newsbot.qa import unverified_numbers

    trace = [{"tool": "x", "output": '{"op": 12345, "loss": -54321, "a": 1000, "b": 2000}'}]
    assert unverified_numbers("영업이익 -12,345원", trace) == ["-12,345"]  # 부호가 틀림
    assert unverified_numbers("순손실 54,321원", trace) == []  # 부호 없이 쓴 음수는 통과
    assert unverified_numbers("-54,321", trace) == []
    assert unverified_numbers("1,000,2,000", trace) == []  # 두 금액으로 읽어 둘 다 자료에 있음
    assert unverified_numbers("1,000,3,000", trace) == ["3,000"]
    assert unverified_numbers("기간 2026-12-01, 범위 1,000-2,000", trace) == []


# --- 수집 ------------------------------------------------------------------------
def test_short_pages_keep_reading_until_total():
    def handler(request):
        page = int(request.url.params.get("pageNo", 1))
        items = [{"n": i} for i in range((page - 1) * 50, min(page * 50, 120))]  # 서버가 50건씩만 준다
        return httpx.Response(200, json={"header": {"resultCode": "00"}, "body": {"totalCount": 120, "items": items}})

    c = GovClient("k", "", http=httpx.AsyncClient(transport=httpx.MockTransport(handler)), delay=0)
    out = asyncio.run(c.data_go_all("X/y", 100))
    assert len(out) == 120 and not c.notes


def test_impossible_dates_and_key_param_boundaries():
    assert _ymd("2026-13-40") == "" and _ymd("2026.02.30") == "" and _ymd("2026-12-01") == "20261201"
    assert redact_keys("monkey=banana&key=abc", "") == "monkey=banana&key=<KEY>"


def test_partial_conversion_does_not_advance_last_success(env):  # noqa: F811
    col, db, fake = env
    asyncio.run(col.poll())

    fake.data["policyNewsList2"] = [
        {"NewsItemId": "ok1", "Title": "정상", "MinisterCode": "보건복지부", "ApproveDate": "12/01/2026 10:00:00"},
        {"NewsItemId": "bad1", "Title": "이상", "MinisterCode": "보건복지부", "ApproveDate": "??"}]
    db.set("gov_last:gov:news", "2000-01-01T00:00:00+09:00")  # 주기 대기 없이 바로 돌게
    _, status = asyncio.run(col.poll())
    assert status["gov:news"].startswith("일부만 수집") and "형식 오류 1건" in status["gov:news"]
    assert db.get("gov_last:gov:news") == "2000-01-01T00:00:00+09:00"


def test_first_poll_with_all_rows_broken_stays_first(env):  # noqa: F811
    col, db, fake = env
    fake.data["policyNewsList2"] = [{"NewsItemId": "x", "Title": "t", "MinisterCode": "보건복지부", "ApproveDate": "??"}]
    asyncio.run(col.poll())
    assert not db.get("gov_boot:gov:news")


# --- PC 알림 프로그램: 기다리는 사이 끊긴 연결 -------------------------------------------
def test_long_poll_rechecks_device(tmp_path: Path, monkeypatch):
    settings = Settings(db_path=tmp_path / "t.db", data_dir=tmp_path, rules_path=BASE_DIR / "config/rules.toml")
    db = Database(settings.db_path)
    uid = auth.create_user(db, "r", "기자", "reporter-password-1")
    app = create_app(settings, db, start_poller=False)
    c = TestClient(app)
    tok = c.post("/api/device/login", json={"username": "r", "password": "reporter-password-1", "name": "PC"}).json()["token"]
    real_sleep = asyncio.sleep

    async def revoke_then_sleep(s):
        auth.revoke_all(db, uid)
        await real_sleep(0)

    import newsbot.app as app_mod
    monkeypatch.setattr(app_mod.asyncio, "sleep", revoke_then_sleep)
    r = c.get("/api/device/alerts?wait=2", headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 401


# --- 세 번째 Codex 검수 ------------------------------------------------------------
def test_impossible_date_is_a_format_error_not_today(env):  # noqa: F811
    col, db, fake = env
    fake.data["getMdcinRtrvlSleStpgelList05"].append(
        {"item": {"PRDUCT": "이상한날", "ENTRPS": "회사", "RTRVL_RESN": "-", "ENFRC_YN": "Y",
                  "RECALL_COMMAND_DATE": "2026-02-30", "ITEM_SEQ": "9"}})
    _, status = asyncio.run(col.poll())
    assert not db.one("SELECT 1 FROM disclosures WHERE report_nm LIKE '%이상한날%'")
    assert "날짜 없음 1건 건너뜀" in status["mfds:recall"] and status["mfds:recall"].startswith("정상")


def test_register_then_revoked_before_auto_login(tmp_path: Path, monkeypatch):
    settings = Settings(db_path=tmp_path / "t.db", data_dir=tmp_path, rules_path=BASE_DIR / "config/rules.toml")
    db = Database(settings.db_path)
    code = auth.create_invite(db, None)
    real = auth.redeem_invite

    def redeem_then_reset(*a, **kw):
        uid = real(*a, **kw)
        auth.revoke_all(db, uid, pw_hash=auth.hash_password("admin-reset-123"))  # 그 사이 관리자가 재설정
        return uid

    monkeypatch.setattr(auth, "redeem_invite", redeem_then_reset)
    c = TestClient(create_app(settings, db, start_poller=False))
    r = c.post("/api/register", json={"code": code, "username": "new", "display_name": "새 기자",
                                      "password": "my-password-123"})
    assert r.status_code == 409  # 500 이 아니라 안내, 세션은 없음
    assert not db.one("SELECT 1 FROM sessions")


def test_limiter_never_exceeds_max_keys(monkeypatch):
    monkeypatch.setattr(auth.LoginLimiter, "MAX_KEYS", 4)
    lim = auth.LoginLimiter()
    for i in range(10):
        with lim.attempt(f"user{i}", f"10.0.0.{i}") as a:
            a.failed()
        assert len(lim._fails) <= 4
    # 상한에서 기존 계정이 새 IP로 실패해도 넘지 않고, 그 계정 기록은 지워지지 않는다
    for i in range(5):
        with lim.attempt("user9", f"10.9.9.{i}") as a:
            a.failed()
        assert len(lim._fails) <= 4
    assert lim._fails["acct:user9"][0] == 6


def test_missing_dates_skip_without_blocking_checkpoint(env):  # noqa: F811
    col, db, fake = env
    fake.data["getMdcinRtrvlSleStpgelList05"] = [
        {"item": {"PRDUCT": "자진회수약", "ENTRPS": "회사", "RTRVL_RESN": "-", "ENFRC_YN": "N",
                  "RECALL_COMMAND_DATE": "", "RTRVL_APRV_DT": "2026-11-28", "ITEM_SEQ": "7"}},
        {"item": {"PRDUCT": "날짜없음", "ENTRPS": "회사", "RTRVL_RESN": "-", "ENFRC_YN": "N", "ITEM_SEQ": "8"}}]
    _, status = asyncio.run(col.poll())
    assert db.one("SELECT rcept_dt FROM disclosures WHERE report_nm LIKE '%자진회수약%'")["rcept_dt"] == "20261128"
    assert not db.one("SELECT 1 FROM disclosures WHERE report_nm LIKE '%날짜없음%'")
    assert status["mfds:recall"].startswith("정상") and db.get("gov_last:mfds:recall")


def test_notice_full_pages_without_total_is_partial():
    from newsbot.govdata import _notice

    def handler(request):
        items = "".join(f"<item><cntntSeqNo>{i}</cntntSeqNo><cntntSj>보건복지부공고 {i}</cntntSj></item>" for i in range(100))
        return httpx.Response(200, text=f"<response><resultCode>0</resultCode><items>{items}</items></response>")

    c = GovClient("k", "", http=httpx.AsyncClient(transport=httpx.MockTransport(handler)), delay=0)
    asyncio.run(_notice(c))
    assert c.notes and "1,000건까지만" in c.notes[0]
