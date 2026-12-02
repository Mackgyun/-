"""공공데이터포털 조회 도구 (AI 질문·MCP 커넥터용, 모두 읽기 전용).

알림 피드(govdata.py)와 달리, 기자가 물을 때 그 자리에서 공공 API를 불러 답한다.
심평원 서버는 가끔 '자원 부족'으로 실패하므로 두 번까지 다시 시도한다.
"""

from __future__ import annotations

import asyncio
import re
from datetime import timedelta
from typing import Any

import httpx

from .db import now
from .govdata import GovClient, redact_keys

HIRA_RETRY = 2
USAGE_MAX_PAGES = 10  # 의약품 사용량: 1000행씩 최대 10쪽


def _transient(e: Exception) -> bool:
    """다시 해 볼 만한 오류: 시간 초과·연결 끊김, 심평원 99(DB 연결 부족), HTTP 5xx·429."""
    if isinstance(e, (httpx.TimeoutException, httpx.TransportError)):
        return True
    m = str(e)
    return " 99:" in m or any(f"HTTP {c}" in m for c in (429, 500, 502, 503, 504))


def _first(v: Any) -> list[dict]:
    if isinstance(v, dict):
        return [v]
    return [x for x in (v or []) if isinstance(x, dict)]


def _clip(s: Any, n: int) -> str:
    t = re.sub(r"\s+", " ", str(s or "")).strip()
    return t if len(t) <= n else t[: n - 1] + "…"


class GovLookup:
    def __init__(self, dg_key: str):
        self.dg_key = dg_key

    async def _with(self, fn):
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(60, connect=10), headers={"User-Agent": "chungnyun-newsbot"}) as http:
                return await fn(GovClient(self.dg_key, "", http=http, delay=0))
        except (httpx.HTTPError, RuntimeError) as e:  # 도구 결과로 돌려준다 (인증키는 가림)
            return {"error": redact_keys(f"공공데이터 조회 실패: {e}", self.dg_key)}

    async def _hira(self, c: GovClient, path: str, **params) -> tuple[int, list[dict]]:
        """심평원 API: _type=json, 응답이 response 로 한 번 더 감싸져 있고 가끔 일시 오류(99)가 난다."""
        # 쪽 번호·건수는 반복 전에 한 번만 꺼낸다 (재시도 때 1쪽·100건으로 돌아가 합계가 겹치거나 빠지지 않게)
        page, rows = params.pop("pageNo", 1), params.pop("numOfRows", 100)
        last: Exception | None = None
        for i in range(HIRA_RETRY + 1):
            try:
                total, items = await c.data_go(path, page, rows, type=None, _type="json", **params)
                return total, [i2.get("item", i2) if set(i2) == {"item"} else i2 for i2 in items]
            except (RuntimeError, httpx.TimeoutException, httpx.TransportError) as e:
                if not _transient(e):  # 인증키·파라미터 오류 같은 영구 오류는 바로 올린다
                    raise
                last = e
                if i < HIRA_RETRY:  # 마지막 실패 뒤에는 기다리지 않는다
                    await asyncio.sleep(1.5 * (i + 1))
        raise RuntimeError(f"심평원 서버가 응답하지 않습니다. 잠시 뒤 다시 시도하세요. ({last})")

    # --- 의약품 -------------------------------------------------------------------------------
    async def drug_price(self, name: str) -> dict:
        async def go(c):
            total, items = await self._hira(c, "B551182/dgamtCrtrInfoService1.2/getDgamtList", numOfRows=30, itmNm=name)
            return {"source": "심평원 약가기준정보", "total": total, "items": [
                {"item": i.get("itmNm"), "company": i.get("mnfEntpNm"), "max_price_krw": i.get("mxCprc"),
                 "unit": i.get("unit"), "pay": i.get("payTpNm"), "type": i.get("spcGnlTpNm"),
                 "since": str(i.get("adtStaDd") or ""), "ingredient_code": i.get("gnlNmCd"), "product_code": i.get("mdsCd")}
                for i in items]}
        return await self._with(go)

    async def drug_usage(self, name: str, year_month: str = "") -> dict:
        """성분 사용량(건강보험+의료급여 전체, 조제 기준)을 상병별로 합쳐 보여 준다. 심평원 공개는 약 1년 늦다."""
        async def go(c):
            _, found = await self._hira(c, "B551182/dgamtCrtrInfoService1.2/getDgamtList", numOfRows=5, itmNm=name)
            code = name if re.fullmatch(r"[0-9A-Z]{9}", name) else next((i.get("gnlNmCd") for i in found if i.get("gnlNmCd")), "")
            if not code:
                return {"error": f"'{name}'의 성분코드를 약가 목록에서 찾지 못했습니다. 제품명을 바꿔 보세요."}
            months = [year_month] if re.fullmatch(r"\d{6}", year_month or "") else [
                (now().replace(day=1) - timedelta(days=31 * k)).strftime("%Y%m") for k in range(10, 18)]
            for ym in months:
                total, rows = await self._hira(c, "B551182/msupUserInfoService1.2/getCmpnSickList1.2", numOfRows=1000,
                                               diagYm=ym, gnlNmCd=code, insupTp=0, cpmdPrscTp="01")
                if not rows:
                    continue
                pages = -(-total // 1000)
                for p in range(2, min(USAGE_MAX_PAGES, pages) + 1):
                    rows += (await self._hira(c, "B551182/msupUserInfoService1.2/getCmpnSickList1.2", pageNo=p,
                                              numOfRows=1000, diagYm=ym, gnlNmCd=code, insupTp=0, cpmdPrscTp="01"))[1]
                amt = sum(float(r.get("msupUseAmt") or 0) for r in rows)
                qty = sum(float(r.get("totUseQty") or 0) for r in rows)
                by_sick: dict[str, float] = {}
                for r in rows:
                    by_sick[r.get("st3SickSymNm") or "-"] = by_sick.get(r.get("st3SickSymNm") or "-", 0) + float(r.get("msupUseAmt") or 0)
                top = sorted(by_sick.items(), key=lambda kv: -kv[1])[:10]
                partial = len(rows) < total
                return {"source": "심평원 의약품사용정보(성분별·상병별, 조제 기준)", "ingredient": rows[0].get("gnlNmCdNm"),
                        "ingredient_code": code, "year_month": ym,
                        "rows_read": len(rows), "rows_total": total, "complete": not partial,
                        ("partial_amount_krw" if partial else "total_amount_krw"): round(amt),
                        ("partial_quantity" if partial else "total_quantity"): round(qty), "top_diseases": [{"disease": k, "amount_krw": round(v)} for k, v in top],
                        "note": ("일부 행만 읽은 합계입니다. 전체 합계로 쓰지 마세요. " if partial else "")
                                + "건강보험·의료급여 합계. 심평원 공개 자료는 약 1년 늦게 올라옵니다."}
            return {"error": f"성분코드 {code}의 사용량 자료를 찾지 못했습니다 (조회한 달: {', '.join(months[:3])} 등)."}
        return await self._with(go)

    async def drug_ip(self, name: str) -> dict:
        """특허와 재심사(재심사 기간이 끝나야 복제약이 나올 수 있다)."""
        async def go(c):
            _, pats = await c.data_go("MdcinPatentInfoService2/getMdcinPatentInfoList2", 1, 50, item_name=name)
            _, rex = await c.data_go("MdcinRejdgeService02/getMdcinRdjdgeList02", 1, 30, item_name=name)
            seen, patents = set(), []
            for p in pats:
                key = (p.get("ITEM_NAME"), p.get("PATENT_NO") or p.get("PAGE_GB_NM"), p.get("PATENT_END_DATE") or p.get("PMS_END_DATE"))
                if key in seen:
                    continue
                seen.add(key)
                patents.append({k.lower(): v for k, v in p.items() if v not in (None, "", "-") and k in (
                    "ITEM_NAME", "ENTP_NAME", "INGR_NAME", "PAGE_GB_NM", "PATENT_NO", "PATENT_END_DATE", "PMS_END_DATE",
                    "DOMESTIC_INVN_NM", "ITEM_SEQ")})
            return {"source": "식약처 의약품 특허정보·재심사 정보", "patents": patents[:30],
                    "reexam": [{"item": r.get("ITEM_NAME"), "company": r.get("ENTP_NAME"), "kind": r.get("REEXAM_CODE_NM"),
                                "start": r.get("REEXAM_START_DATE"), "report": r.get("REPORT_FLAG_NM"),
                                "result_date": r.get("RESULT_DATE")} for r in rex]}
        return await self._with(go)

    async def emergency_drugs(self, name: str = "") -> dict:
        """희귀·필수의약품센터 긴급도입 의약품(보험 등재/미등재/마약류)."""
        async def go(c):
            out = {}
            q = {"MEDCIN_NAME": name} if name else {}
            for label, op in (("보험 등재", "getRareEmerIntdInsurceRegistMdcin"), ("보험 미등재", "getRareEmerIntdInsurceUnregistMdcin"),
                              ("마약류", "getRareEmerIntdNarticDrug")):
                _, items = await c.data_go(f"RareEsentMdcin/{op}", 1, 100, **q)
                out[label] = [{"name": i.get("MEDCIN_NAME"), "ingredient": i.get("INGR"), "efficacy": _clip(i.get("EFFICACY"), 120),
                               "price": i.get("INSRNC_MDFEE"), "notice_date": i.get("MDFEE_NTFC_DATE")} for i in items][:40]
            return {"source": "식약처 희귀필수의약품 정보", **out}
        return await self._with(go)

    async def trial_detail(self, query: str) -> dict:
        async def go(c):
            items: list[dict] = []
            for key in ("prdt_nm", "orgn_dev_bssh_nm", "gnrl_cd_nm"):
                items = (await c.data_go("ClncExamPlanDtlService03/getClncExamPlanDtlInq03", 1, 10, **{key: query}))[1]
                if items:
                    break
            return {"source": "식약처 의약품 임상시험 계획 상세", "items": [
                {"approved": i.get("CLST_APRV_DT"), "title": i.get("CLNC_TEST_TITLE"), "developer": i.get("ORGN_DEV_BSSH_NM"),
                 "country": i.get("ORGN_DEV_NATN_CD_NM"), "phase": i.get("CLNC_TEST_DTL_CD_NM"),
                 "disease": i.get("TRGT_DISS_DTL_CD_NM") or i.get("TRGT_DISS_CD_NM"), "purpose": _clip(i.get("IVSGT_PURPS"), 300),
                 "domestic_or_global": i.get("DMINT_DIVS_CD_NM")} for i in items]}
        return await self._with(go)

    # --- 의료기기 -----------------------------------------------------------------------------
    async def device_info(self, product: str = "", company: str = "") -> dict:
        async def go(c):
            q = {k: v for k, v in (("PRDUCT", product), ("ENTRPS", company)) if v}
            total, items = await c.data_go("MdlpPrdlstPrmisnInfoService06/getMdlpPrdlstPrmisnItem05", 1, 20, **q)
            return {"source": "식약처 의료기기 품목허가", "total": total, "items": [
                {"product": i.get("PRDUCT"), "company": i.get("ENTRPS"), "grade": i.get("GRADE"), "no": i.get("PRDUCT_PRMISN_NO"),
                 "date": i.get("PRMISN_DT"), "model": _clip(i.get("TYPE_NAME"), 80), "purpose": _clip(i.get("USE_PURPS"), 300),
                 "maker": i.get("MANUF_NM") or i.get("MNFT_CLNT_NM")} for i in items]}
        return await self._with(go)

    async def device_trial(self, product: str) -> dict:
        async def go(c):
            _, items = await c.data_go("MdeqClncTestPlanAprvAplyDtlService01/getMdeqClncTestPlanAprvAplyDtlInq01", 1, 20,
                                       PRDT_NM=product)
            return {"source": "식약처 의료기기 임상시험계획 승인", "items": [
                {"approved": i.get("APRV_YMD"), "product": i.get("PRDT_NM"), "applicant": i.get("APLY_BSSH_NM"),
                 "title": i.get("CLNC_TEST_TITLE"), "kind": i.get("CLST_DIVS_NM")} for i in items]}
        return await self._with(go)

    # --- 질병·응급·병원 ---------------------------------------------------------------------
    async def infectious_disease(self, disease: str, year_from: int = 0, year_to: int = 0, period: str = "month") -> dict:
        async def go(c):
            y2 = year_to or now().year
            y1 = year_from or y2
            ptype = {"year": 1, "month": 2, "week": 3}.get(period, 2)
            rows: list[dict] = []
            page, total = 1, 0
            while page <= 30:
                total, items = await c.data_go("1790387/EIDAPIService01/PeriodBasic01", page, 1000, type=None, resType=2,
                                               searchPeriodType=ptype, searchStartYear=y1, searchEndYear=y2)
                rows += items
                if page * 1000 >= total:
                    break
                page += 1
            key = disease.replace(" ", "")
            hit = [r for r in rows if key in (r.get("icdNm") or "").replace(" ", "")]
            names = sorted({r.get("icdNm") for r in hit})
            complete = len(rows) >= total and len(hit) <= 200
            return {"source": "질병관리청 전수신고 감염병 발생현황", "matched": names[:10], "complete": complete,
                    "note": None if complete else "자료가 많아 일부만 보여 줍니다. 기간을 좁혀 다시 조회하세요.",
                    "rows": [{"period": r.get("period"), "disease": r.get("icdNm"), "group": r.get("icdGroupNm"),
                              "cases": r.get("resultVal")} for r in hit][:200],
                    "hint": None if hit else "감염병 이름이 맞는지 확인하세요 (예: 백일해, 홍역, 결핵, 엠폭스)."}
        return await self._with(go)

    async def er_status(self, sido: str, sigungu: str = "") -> dict:
        """응급실 실시간 가용 병상과 진료 제한 메시지."""
        async def go(c):
            beds = await c.data_go_xml("B552657/ErmctInfoInqireService/getEmrrmRltmUsefulSckbdInfoInqire",
                                       STAGE1=sido, STAGE2=sigungu, pageNo=1, numOfRows=500)
            msgs = await c.data_go_xml("B552657/ErmctInfoInqireService/getEmrrmSrsillDissMsgInqire",
                                       Q0=sido, Q1=sigungu, pageNo=1, numOfRows=500)
            hospitals = [{"name": it.findtext("dutyName"), "er_beds_available": it.findtext("hvec"),
                          "updated": it.findtext("hvidate"), "phone": it.findtext("dutyTel3")} for it in beds.iter("item")]
            notes = [{"hospital": it.findtext("dutyName"), "message": it.findtext("symBlkMsg"),
                      "type": it.findtext("symBlkMsgTyp"), "until": it.findtext("symBlkEndDtm")} for it in msgs.iter("item")]
            total = int(beds.findtext(".//totalCount") or 0)
            msg_total = int(msgs.findtext(".//totalCount") or 0)
            complete = total <= len(hospitals) and msg_total <= len(notes) and len(notes) <= 60
            return {"source": "국립중앙의료원 응급의료기관 정보(실시간)", "region": f"{sido} {sigungu}".strip(),
                    "hospitals": hospitals, "restriction_messages": notes[:60], "complete": complete,
                    "note": None if complete else "일부 병원·메시지만 보여 줍니다. 시군구를 지정해 다시 조회하세요."}
        return await self._with(go)

    async def hospital_eval(self, name: str) -> dict:
        async def go(c):
            _, hosp = await self._hira(c, "B551182/hospInfoServicev2/getHospBasisList", numOfRows=5, yadmNm=name)
            if not hosp:
                return {"error": f"'{name}' 병원을 찾지 못했습니다."}
            out = []
            for h in hosp[:3]:
                _, ev = await self._hira(c, "B551182/hospAsmInfoService1/getHospAsmInfo1", numOfRows=5, ykiho=h.get("ykiho"))
                grades = {k: v for e in ev for k, v in e.items() if k.startswith("asmGrd") and v not in (None, "", "-")}
                out.append({"hospital": h.get("yadmNm"), "type": h.get("clCdNm"), "address": h.get("addr"),
                            "doctors": h.get("drTotCnt"), "evaluation_grades": grades})
            return {"source": "심평원 병원정보·병원평가", "items": out,
                    "note": "asmGrd 번호별 평가 항목은 심평원 병원평가 안내를 따른다(예: 항목별 1~5등급)."}
        return await self._with(go)


def lookup_tools(dg_key: str, run) -> list:
    """qa.build_tools 에 붙일 도구 목록. run(coro) 는 이벤트 루프에서 코루틴을 돌려 결과를 준다."""
    from .llm import Tool

    g = GovLookup(dg_key)
    S = lambda props, req=(): {"type": "object", "properties": props, "required": list(req)}  # noqa: E731
    s = {"type": "string"}
    return [
        Tool("drug_price", "심평원 약가: 제품명으로 보험 상한금액, 급여 여부, 업체, 성분코드를 찾는다.",
             S({"name": {**s, "description": "제품명 일부 (예: 키트루다)"}}, ["name"]), lambda a: run(g.drug_price(a["name"]))),
        Tool("drug_usage", "심평원 의약품 사용량: 성분(제품명으로 찾음)의 한 달 사용금액·사용량과 상병별 상위 10개. 자료는 약 1년 늦다.",
             S({"name": {**s, "description": "제품명이나 성분코드(9자리)"},
                "year_month": {**s, "description": "진료년월 YYYYMM (비우면 자료가 있는 가장 최근 달)"}}, ["name"]),
             lambda a: run(g.drug_usage(a["name"], a.get("year_month", "")))),
        Tool("drug_patent_reexam", "식약처 의약품 특허(특허 만료일)와 재심사(재심사 기간: 끝나야 복제약 허가 가능)를 제품명으로 찾는다.",
             S({"name": {**s, "description": "제품명 일부"}}, ["name"]), lambda a: run(g.drug_ip(a["name"]))),
        Tool("emergency_import_drugs", "희귀·필수의약품센터 긴급도입 의약품(보험 등재·미등재·마약류) 목록을 약 이름으로 찾는다.",
             S({"name": {**s, "description": "약 이름 일부 (비우면 전체)"}}), lambda a: run(g.emergency_drugs(a.get("name", "")))),
        Tool("clinical_trial_detail", "식약처 의약품 임상시험 계획 상세(대상 질환, 단계, 국내/다국가, 원개발사)를 제품코드명·회사·성분으로 찾는다.",
             S({"query": {**s, "description": "임상 제품명(코드명), 원개발사, 또는 성분명"}}, ["query"]),
             lambda a: run(g.trial_detail(a["query"]))),
        Tool("medical_device_info", "식약처 의료기기 품목허가(등급, 허가번호, 사용목적, 제조원)를 제품명·업체명으로 찾는다.",
             S({"product": {**s, "description": "제품(품목)명 일부"}, "company": {**s, "description": "업체명 일부"}}),
             lambda a: run(g.device_info(a.get("product", ""), a.get("company", "")))),
        Tool("medical_device_trial", "식약처 의료기기 임상시험계획 승인 내역을 제품명으로 찾는다.",
             S({"product": {**s, "description": "제품명 일부"}}, ["product"]), lambda a: run(g.device_trial(a["product"]))),
        Tool("infectious_disease_stats", "질병관리청 전수신고 감염병 발생 건수를 기간별로 가져온다 (연·월·주).",
             S({"disease": {**s, "description": "감염병 이름 (예: 백일해, 홍역, 결핵)"},
                "year_from": {"type": "integer"}, "year_to": {"type": "integer"},
                "period": {"type": "string", "enum": ["year", "month", "week"]}}, ["disease"]),
             lambda a: run(g.infectious_disease(a["disease"], int(a.get("year_from") or 0), int(a.get("year_to") or 0),
                                                a.get("period", "month")))),
        Tool("emergency_room_status", "응급실 실시간 가용 병상과 진료 제한 메시지(의료진 부족 등)를 지역별로 가져온다.",
             S({"sido": {**s, "description": "시도 (예: 서울특별시, 경기도)"},
                "sigungu": {**s, "description": "시군구 (예: 송파구, 비우면 시도 전체)"}}, ["sido"]),
             lambda a: run(g.er_status(a["sido"], a.get("sigungu", "")))),
        Tool("hospital_evaluation", "심평원 병원 기본정보(종별, 의사 수)와 병원평가 등급을 병원 이름으로 찾는다.",
             S({"name": {**s, "description": "병원 이름 일부 (예: 서울아산병원)"}}, ["name"]),
             lambda a: run(g.hospital_eval(a["name"]))),
    ]
