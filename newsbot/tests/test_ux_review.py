"""QA 검수·UX 개선 과정에서 추가·수정한 백엔드 계약 테스트."""

from __future__ import annotations

from fastapi.testclient import TestClient

from newsbot import auth
from newsbot.app import create_app
from newsbot.config import Settings
from newsbot.db import Database, now_iso


def _setup(tmp_path):
    rules = tmp_path / "rules.toml"
    rules.write_text('[watch]\ncompanies = ["유한양행"]\n[levels]\nred = ["기술이전"]\n', encoding="utf-8")
    settings = Settings(data_dir=tmp_path, rules_path=rules, public_url="http://127.0.0.1:8000")
    db = Database(tmp_path / "test.db")
    db.execute(
        "INSERT INTO users(username, display_name, pw_hash, role, active, created_at) VALUES(?,?,?,?,1,?)",
        ("rep1", "김기자", auth.hash_password("pass-12345678"), "reporter", now_iso()),
    )
    db.execute(
        "INSERT INTO users(username, display_name, pw_hash, role, active, created_at) VALUES(?,?,?,?,1,?)",
        ("rep2", "박기자", auth.hash_password("pass-12345678"), "reporter", now_iso()),
    )
    app = create_app(settings, db, start_poller=False)
    for no, src, lv in (("D1", "dart", "red"), ("D2", "mfds", "red"), ("D3", "mfds", "yellow")):
        db.execute(
            """INSERT INTO disclosures(rcept_no, corp_code, corp_name, report_nm, rcept_dt, level,
               is_correction, watched, first_seen_at, source) VALUES(?,?,?,?,?,?,0,1,?,?)""",
            (no, "00000001", "유한양행", f"제목 {no}", "20261203", lv, now_iso(), src),
        )
    return app, db


def test_disclosure_detail_includes_per_user_done_at(tmp_path):
    app, _ = _setup(tmp_path)
    c1, c2 = TestClient(app), TestClient(app)
    assert c1.post("/api/login", json={"username": "rep1", "password": "pass-12345678"}).status_code == 200
    assert c2.post("/api/login", json={"username": "rep2", "password": "pass-12345678"}).status_code == 200

    assert c1.get("/api/disclosures/D1").json()["done_at"] is None
    assert c1.post("/api/done/D1").status_code == 200
    assert c1.get("/api/disclosures/D1").json()["done_at"] is not None
    # 다른 기자의 확인 상태에는 영향을 주지 않는다
    assert c2.get("/api/disclosures/D1").json()["done_at"] is None

    assert c1.delete("/api/done/D1").status_code == 200
    assert c1.get("/api/disclosures/D1").json()["done_at"] is None


def test_done_all_batch_undo_is_scoped_to_current_user(tmp_path):
    app, _ = _setup(tmp_path)
    c1, c2 = TestClient(app), TestClient(app)
    assert c1.post("/api/login", json={"username": "rep1", "password": "pass-12345678"}).status_code == 200
    assert c2.post("/api/login", json={"username": "rep2", "password": "pass-12345678"}).status_code == 200

    # rep2도 D1을 확인 처리
    assert c2.post("/api/done/D1").status_code == 200
    r = c1.post("/api/done-all?split=inbox").json()
    assert r["done"] == 3 and c1.get("/api/counts").json()["inbox"] == 0

    u = c1.post("/api/done-all/undo", json={"ids": r["ids"]}).json()
    assert u["undone"] == 3
    assert c1.get("/api/counts").json()["inbox"] == 3
    # rep2의 확인 기록은 유지된다
    assert c2.get("/api/disclosures/D1").json()["done_at"] is not None


def test_feed_unseen_filter_on_source_split(tmp_path):
    app, _ = _setup(tmp_path)
    c1 = TestClient(app)
    assert c1.post("/api/login", json={"username": "rep1", "password": "pass-12345678"}).status_code == 200

    assert c1.post("/api/done/D2").status_code == 200
    all_mfds = [i["rcept_no"] for i in c1.get("/api/feed?split=mfds").json()["items"]]
    unseen_mfds = [i["rcept_no"] for i in c1.get("/api/feed?split=mfds&unseen=1").json()["items"]]
    red_mfds = [i["rcept_no"] for i in c1.get("/api/feed?split=mfds&level=red").json()["items"]]
    assert set(all_mfds) == {"D2", "D3"}
    assert unseen_mfds == ["D3"]
    assert red_mfds == ["D2"]
