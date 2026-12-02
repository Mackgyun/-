"""2026-12-02 Codex·Claude 검수에서 나온 버그의 회귀 테스트.

숫자 대조, 지난 경고 재사용, 게이트웨이 오류, 일부만 읽은 수집 표시, 날짜 파싱, 키 가림,
심평원 재시도, 식약처·정부 항목 원문.
"""

import asyncio
import json

import httpx
import pytest

from newsbot import auth
from newsbot.config import BASE_DIR, Settings
from newsbot.db import Database, now
from newsbot.govdata import GovClient
from tests.test_govdata import WEEK, env  # noqa: F401 - env 는 pytest 픽스처


def test_answer_number_check_catches_wrong_digits():
    from newsbot.qa import unverified_numbers

    trace = [{"tool": "drug_usage",
              "output": '{"total_amount_krw": 26713612191, "max_price_krw": 2100556, "rate": 12345.01}'}]
    # 부분 문자열 비교로는 통과하던 자릿수 틀린 숫자
    assert unverified_numbers("사용금액 2,671,361,219원", trace) == ["2,671,361,219"]
    assert unverified_numbers("상한금액 21,005원", trace) == ["21,005"]
    # 쉼표로 붙여 쓴 두 수는 따로 검사
    assert unverified_numbers("2100556,2105556", trace) == ["2105556"]
    # 소수점 아래가 다르면 틀린 것, 끝의 0만 다르면 같은 수
    assert unverified_numbers("12,345.67", trace) == ["12,345.67"]
    assert unverified_numbers("12,345.010", trace) == []
    # 맞는 숫자, 작은 숫자, 질문에 있던 숫자는 통과
    assert unverified_numbers("사용금액 26,713,612,191원, 61건", trace) == []
    assert unverified_numbers("말씀하신 98,765건은", trace, question="98,765건 맞아?") == []


def test_previous_warning_is_not_fed_back_to_model(tmp_path):
    from newsbot.llm import AgentResult
    from newsbot.qa import CHECK_MARK, ask

    db = Database(tmp_path / "t.db")
    uid = auth.create_user(db, "r", "기자", "reporter-password-1")
    db.execute("INSERT INTO chats(user_id, question, answer, trace_json, model, created_at) VALUES(?,?,?,?,?,?)",
               (uid, "q1", "답 1,234,567원" + CHECK_MARK + "다음 숫자는 ... 1,234,567", "[]", "m",
                "2026-12-01T00:00:00"))
    seen = {}

    class FakeLLM:
        def agent(self, system, history, tools, **kw):
            seen["history"] = history
            return AgentResult(text="ok", trace=[{"tool": "x", "input": {}, "output": "y" * 30000}], model="m")

    settings = Settings(db_path=tmp_path / "t.db", data_dir=tmp_path, rules_path=BASE_DIR / "config/rules.toml")
    ask(settings, db, FakeLLM(), {"id": uid}, "q2", None, None)
    assert seen["history"][1]["content"] == "답 1,234,567원"
    stored = json.loads(db.one("SELECT trace_json FROM chats ORDER BY id DESC LIMIT 1")["trace_json"])
    assert len(stored[0]["output"]) == 20000  # DB 에는 줄여서 남김


def test_gateway_error_xml_is_an_error_not_zero_rows(env):  # noqa: F811
    col, db, fake = env
    orig = fake.handler

    def gw(request):
        if request.url.path.endswith("getApiPblancLgsltList"):
            return httpx.Response(200, text=(
                "<OpenAPI_ServiceResponse><cmmMsgHeader><errMsg>SERVICE ERROR</errMsg>"
                "<returnAuthMsg>LIMITED_NUMBER_OF_SERVICE_REQUESTS_EXCEEDS_ERROR</returnAuthMsg>"
                "<returnReasonCode>22</returnReasonCode></cmmMsgHeader></OpenAPI_ServiceResponse>"))
        return orig(request)

    col.client.http = httpx.AsyncClient(transport=httpx.MockTransport(gw))
    _, status = asyncio.run(col.poll())
    assert status["gov:notice"].startswith("오류") and "22" in status["gov:notice"]


def test_truncated_read_is_reported(env, monkeypatch):  # noqa: F811
    col, db, fake = env
    y = now().strftime("%Y")
    fake.data["getDrugPrdtPrmsnInq08"] = [
        {"ITEM_SEQ": f"{y}{i:05d}", "ITEM_NAME": f"약{i}", "ENTP_NAME": "회사", "ITEM_PERMIT_DATE": WEEK,
         "PERMIT_KIND_CODE": "허가"} for i in range(250)]
    orig = GovClient.data_go_all

    async def small(self, path, rows=100, max_pages=60, **params):
        return await orig(self, path, rows, 2, **params)  # 2쪽(200건)에서 끊기게

    monkeypatch.setattr(GovClient, "data_go_all", small)
    _, status = asyncio.run(col.poll())
    assert status["mfds:permit"].startswith("일부만 수집") and "200/250" in status["mfds:permit"]


def test_unparseable_policy_news_date_is_not_today(env):  # noqa: F811
    col, db, fake = env
    fake.data["policyNewsList2"] = [{"NewsItemId": "p9", "Title": "날짜 이상", "MinisterCode": "보건복지부",
                                     "ApproveDate": "어제쯤"}]
    _, status = asyncio.run(col.poll())
    assert not db.one("SELECT 1 FROM disclosures WHERE report_nm LIKE '%날짜 이상%'")
    assert status["gov:news"].startswith("오류")  # 받은 1건을 모두 못 읽음


def test_redaction_covers_encoded_and_lowercase_keys():
    from newsbot.govdata import redact_keys

    key = "ab+c/d=="
    msg = redact_keys(f"url ...?servicekey=ab%2Bc%2Fd%3D%3D&x=1 raw={key} SERVICEKEY=zzz", key)
    assert "ab%2B" not in msg and key not in msg and "zzz" not in msg


def _hira_client(handler):
    return GovClient("k", "", http=httpx.AsyncClient(transport=httpx.MockTransport(handler)), delay=0)


def test_hira_retry_keeps_page_and_size(monkeypatch):
    import newsbot.govtools as gt

    calls = []

    def handler(request):
        q = request.url.params
        calls.append((q.get("pageNo"), q.get("numOfRows")))
        if len(calls) == 1:
            return httpx.Response(200, json={"response": {"header": {"resultCode": "99", "resultMsg": "DB 연결 부족"}}})
        return httpx.Response(200, json={"response": {"header": {"resultCode": "00"},
                                                      "body": {"totalCount": 0, "items": []}}})

    real_sleep = asyncio.sleep
    monkeypatch.setattr(gt.asyncio, "sleep", lambda s: real_sleep(0))
    asyncio.run(gt.GovLookup("k")._hira(_hira_client(handler), "B551182/x/y", pageNo=3, numOfRows=1000, a=1))
    assert calls == [("3", "1000"), ("3", "1000")]


def test_hira_does_not_retry_permanent_errors():
    from newsbot.govtools import GovLookup

    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(200, json={"response": {"header": {"resultCode": "30", "resultMsg": "등록되지 않은 키"}}})

    with pytest.raises(RuntimeError):
        asyncio.run(GovLookup("k")._hira(_hira_client(handler), "B551182/x/y"))
    assert len(calls) == 1


def test_get_disclosure_returns_saved_text_for_non_dart(tmp_path):
    from newsbot.qa import build_tools

    db = Database(tmp_path / "t.db")
    db.execute("""INSERT INTO disclosures(rcept_no, corp_code, corp_name, report_nm, rcept_dt, level, keyword,
                  is_correction, watched, first_seen_at, source, rm) VALUES('gov:notice:n1','','보건복지부',
                  '[입법예고] 의료법','20261201','yellow','입법예고',0,0,'2026-12-01T09:00:00+09:00','gov','개정 사유')""")
    settings = Settings(db_path=tmp_path / "t.db", data_dir=tmp_path, rules_path=BASE_DIR / "config/rules.toml")
    tools = {t.name: t for t in build_tools(settings, db, {"id": 1}, None, None)}
    assert tools["get_disclosure"].func({"id": "gov:notice:n1"})["text"] == "개정 사유"
