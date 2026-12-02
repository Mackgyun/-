"""식약처(공공데이터포털)와 국회(열린국회정보) 수집.

수집한 항목은 DART·알리오와 같은 disclosures 표에 넣는다(source='mfds' / 'assembly').
그래서 분류 등급, 알림, 목록, 검색, AI 도구가 그대로 적용된다.

- 피드마다 처음 수집할 때는 최근 BOOTSTRAP_DAYS 일 것만 알림 없이 저장한다(과거 자료가 알림으로 쏟아지지 않게).
- 그 뒤로는 새로 보이는 항목을 저장하고, 등급이 red 면 알림을 보낸다.
- 오래된 순으로 주는 API(행정처분·공급중단·임상 등)는 마지막 페이지를 읽는다.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable
from urllib.parse import quote, quote_plus

import httpx

from .db import Database, now, now_iso
from .rules import GRAY, RED, YELLOW, Rules

log = logging.getLogger(__name__)

DG_BASE = "https://apis.data.go.kr/1471000"
DG_ROOT = "https://apis.data.go.kr"
_ORG_PATH = re.compile(r"^[A-Z]?\d{6,7}/")  # '1741000/...', 'B551182/...' 처럼 기관 코드로 시작하면 그대로
NA_BASE = "https://open.assembly.go.kr/portal/openapi"
NEDRUG_ITEM = "https://nedrug.mfds.go.kr/pbp/CCBBB01/getItemDetail?itemSeq={}"
NEDRUG_HOME = "https://nedrug.mfds.go.kr/index"
BOOTSTRAP_DAYS = 14
KEEP_DAYS = 45  # 이보다 오래된 날짜의 항목은 새로 보여도 넣지 않는다

# 토론회·세미나 중 보건의료 관련만 고르는 낱말 (제목·주최·설명)
HEALTH_WORDS = (
    "의료", "의사", "의대", "의학", "병원", "간호", "보건", "건강", "환자", "질병", "감염", "백신", "제약", "바이오",
    "약사", "의약", "약가", "신약", "복지부", "정신건강", "돌봄", "요양", "치매", "응급", "필수의료", "공공의료",
    "건보", "건강보험", "암 ", "희귀질환", "헬스케어", "디지털헬스", "의료기기", "한의", "치과", "마약",
)

# 식약처 표기 ↔ DART 표기 (감시 기업 판단용)
ALIASES = {
    "제이더블유중외제약": "JW중외제약", "제이더블유홀딩스": "JW홀딩스", "에이치케이이노엔": "HK이노엔",
    "지씨녹십자": "녹십자", "GC녹십자": "녹십자", "에스케이바이오팜": "SK바이오팜", "에스케이바이오사이언스": "SK바이오사이언스",
}
_LEGAL = re.compile(r"\(주\)|㈜|주식회사|\(유\)|유한회사|\(재\)|재단법인|\(사\)|사단법인|\s+")


def company_key(name: str) -> str:
    key = _LEGAL.sub("", name or "")
    return ALIASES.get(key, key)


def _ymd(value: Any) -> str:
    """'2026-11-23', '20261123111140', '2026.11.23.' → '20261123' (없거나 달력에 없는 날짜면 '')."""
    digits = re.sub(r"\D", "", str(value or ""))
    if len(digits) < 8:
        return ""
    try:
        datetime.strptime(digits[:8], "%Y%m%d")
    except ValueError:
        return ""
    return digits[:8]


def _clip(text: Any, n: int) -> str:
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def _h(*parts: Any) -> str:
    return hashlib.sha1("|".join(str(p) for p in parts).encode()).hexdigest()[:12]


def _check(r: httpx.Response) -> None:
    """HTTP 오류를 주소 없이 올린다 (주소에 인증키가 들어 있어 로그·AI 답변에 새지 않게)."""
    if r.status_code >= 400:
        raise RuntimeError(f"{r.url.host} HTTP {r.status_code}")


def redact_keys(text: str, *keys: str) -> str:
    """인증키를 가린다. 키 그대로, URL 인코딩된 모양(+ → %2B 등), 주소의 serviceKey=·KEY= 값까지."""
    text = str(text)
    for k in keys:
        if k:
            for form in {k, quote(k, safe=""), quote_plus(k, safe="")}:
                text = re.sub(re.escape(form), "<KEY>", text, flags=re.I)
    return re.sub(r"(?<![A-Za-z0-9_])(servicekey|key|crtfc_key)=[^&\s'\"]+", r"\1=<KEY>", text, flags=re.I)


class GovClient:
    def __init__(self, dg_key: str, na_key: str, http: httpx.AsyncClient | None = None, delay: float = 0.3):
        self.dg_key, self.na_key = dg_key, na_key
        self.http = http or httpx.AsyncClient(timeout=30, headers={"User-Agent": "chungnyun-newsbot"})
        self.delay = delay
        self.notes: list[str] = []          # 이번 수집에서 일부만 읽은 경우 (피드 상태에 표시)
        self.since: datetime | None = None  # 이 피드가 마지막으로 성공한 때 (멈췄던 기간을 다시 훑는 데 씀)

    def days_back(self, default: int, cap: int = 14) -> int:
        """기본 조회 일수. 서버가 오래 멈췄다 켜지면 마지막 성공일부터 다시 훑는다 (최대 cap 일)."""
        if not self.since:
            return default
        return max(default, min(cap, (now() - self.since).days + 2))

    @staticmethod
    def _url(path: str) -> str:
        return f"{DG_ROOT}/{path}" if _ORG_PATH.match(path) else f"{DG_BASE}/{path}"

    async def data_go_xml(self, path: str, **params) -> ET.Element:
        """JSON을 주지 않는 API(관보, 정책브리핑, 응급의료)용."""
        r = await self.http.get(self._url(path), params={"serviceKey": self.dg_key, **params})
        _check(r)
        await asyncio.sleep(self.delay)
        try:
            root = ET.fromstring(r.content)
        except ET.ParseError:
            raise RuntimeError(f"공공데이터포털 응답 오류: {_clip(r.text, 160)}") from None
        # 게이트웨이 오류(키 미등록·호출 한도 초과 등)는 HTTP 200 + OpenAPI_ServiceResponse 로 온다
        gw = (root.findtext(".//returnReasonCode") or "").strip()
        if root.tag == "OpenAPI_ServiceResponse" or gw:
            msg = root.findtext(".//returnAuthMsg") or root.findtext(".//errMsg") or "게이트웨이 오류"
            raise RuntimeError(f"공공데이터포털 {gw or 'ERR'}: {msg}")
        code = (root.findtext(".//resultCode") or "").strip()
        if code not in ("", "0", "00"):
            raise RuntimeError(f"공공데이터포털 {code}: {root.findtext('.//resultMsg')}")
        return root

    async def data_go(self, path: str, page: int = 1, rows: int = 100, **params) -> tuple[int, list[dict]]:
        params.setdefault("type", "json")  # type=None 으로 넘기면 빼고 보낸다 (심평원·질병청은 다른 이름을 쓴다)
        q = {"serviceKey": self.dg_key, "numOfRows": rows, "pageNo": page, **params}
        r = await self.http.get(self._url(path), params={k: v for k, v in q.items() if v is not None})
        _check(r)
        await asyncio.sleep(self.delay)
        try:
            d = r.json()
        except ValueError:
            raise RuntimeError(f"공공데이터포털 응답 오류: {_clip(r.text, 160)}") from None
        header = d.get("header") or d.get("response", {}).get("header") or {}
        if header.get("resultCode") not in (None, "00"):
            raise RuntimeError(f"공공데이터포털 {header.get('resultCode')}: {header.get('resultMsg')}")
        body = d.get("body") or d.get("response", {}).get("body") or {}
        items = body.get("items") or []
        if isinstance(items, dict):
            items = items.get("item") or []
        if isinstance(items, dict):
            items = [items]
        # 일부 API는 [{"item": {...}}] 모양으로 준다
        items = [i.get("item", i) if isinstance(i, dict) and set(i) == {"item"} else i for i in items]
        return int(body.get("totalCount") or 0), items

    async def data_go_latest(self, path: str, rows: int = 100, pages: int = 2, **params) -> list[dict]:
        """오래된 순으로 주는 API에서 가장 최근 rows*pages 건."""
        total, _ = await self.data_go(path, 1, 1, **params)
        last = max(1, math.ceil(total / rows))
        out: list[dict] = []
        for p in range(max(1, last - pages + 1), last + 1):
            out += (await self.data_go(path, p, rows, **params))[1]
        return out

    async def data_go_all(self, path: str, rows: int = 100, max_pages: int = 60, **params) -> list[dict]:
        """정렬 순서가 없는 API를 처음부터 끝까지 읽는다 (건수가 적은 API, 또는 필터로 좁힌 경우)."""
        total, out = await self.data_go(path, 1, rows, **params)
        page = 1
        while len(out) < total and page < max_pages:
            page += 1
            got = (await self.data_go(path, page, rows, **params))[1]
            if not got:
                break
            out += got
        if len(out) < total:
            self.notes.append(f"{len(out):,}/{total:,}건만 읽음")
        return out

    async def assembly(self, code: str, page: int = 1, size: int = 100, **params) -> list[dict]:
        r = await self.http.get(f"{NA_BASE}/{code}", params={"KEY": self.na_key, "Type": "json",
                                                             "pIndex": page, "pSize": size, **params})
        _check(r)
        await asyncio.sleep(self.delay)
        d = r.json()
        v = d.get(code)
        if not v:
            res = d.get("RESULT") or {}
            if res.get("CODE") == "INFO-200":  # 자료 없음
                return []
            raise RuntimeError(f"열린국회정보 {res.get('CODE')}: {res.get('MESSAGE')}")
        return v[1].get("row", []) if len(v) > 1 else []


@dataclass
class Feed:
    key: str
    source: str            # mfds | assembly
    label: str             # 목록·분류 근거에 표시 (keyword)
    fetch: Callable[[GovClient], Any]
    convert: Callable[[dict, Rules], dict | None]
    needs: str = "dg"      # dg | na
    every_min: int = 0     # 0 = 매 수집마다. 무거운(전체를 읽는) 피드는 이 간격으로만 돈다


class MissingDate(ValueError):
    """날짜가 없거나 달력에 없는 날짜인 행. 저장하지 않고 건너뛰되, 피드 오류로 세지는 않는다
    (정상 응답에도 날짜가 빈 행이 있을 수 있어, 오류로 세면 수집 기준점이 영영 멈춘다)."""


def _first_date(v: dict, *fields: str) -> str:
    """앞에서부터 읽을 수 있는 첫 날짜."""
    for f in fields:
        d = _ymd(v.get(f))
        if d:
            return d
    return ""


def _row(feed: str, ref: str, corp: str, title: str, date: str, level: str, rm: str, link: str,
         watched: bool, corp_code: str = "") -> dict:
    if not date:  # 날짜가 없거나 달력에 없는 날짜: 오늘 소식으로 넣으면 옛 항목이 새 알림이 된다 → 건너뛴다
        raise MissingDate(f"{feed}: 날짜 없음 ({_clip(title, 40)})")
    return {"ref": f"{feed}:{ref}", "corp_code": corp_code or "", "corp_name": _clip(corp, 60) or "-",
            "report_nm": _clip(title, 200), "rcept_dt": date, "level": level,
            "rm": rm.strip()[:2000] or None, "link": link, "watched": int(watched)}


# --- 식약처 -------------------------------------------------------------------------------
async def _recall(c: GovClient):
    return (await c.data_go("MdcinRtrvlSleStpgeInfoService05/getMdcinRtrvlSleStpgelList05", 1, 100))[1]


def _recall_row(v: dict, rules: Rules) -> dict | None:
    corp, seq = v.get("ENTRPS") or "", v.get("ITEM_SEQ") or ""
    # 자진 회수는 명령일이 비어 있을 수 있어 다른 날짜 필드로 (필드 이름은 API 명세의 날짜 항목들)
    date = _first_date(v, "RECALL_COMMAND_DATE", *sorted(k for k in v if k.endswith(("_DATE", "_DT", "_YMD")) and k != "RECALL_COMMAND_DATE"))
    forced = (v.get("ENFRC_YN") or "").upper() == "Y"
    watched = rules.is_watched(company_key(corp))
    # 보건용 마스크(의약외품) 성능 부적합 회수는 잦고 기사 가치가 낮아 감시 기업이 아니면 일반으로
    mask = "마스크" in (v.get("PRDUCT") or "")
    return _row("mfds:recall", f"{seq}:{date}:{_h(v.get('PRDUCT'))}", corp, f"[의약품 회수] {v.get('PRDUCT') or ''}",
                date, RED if watched or (forced and not mask) else YELLOW,
                f"회수 사유: {v.get('RTRVL_RESN') or '-'} · {'회수 명령(강제)' if forced else '자진 회수'}",
                NEDRUG_ITEM.format(seq) if seq else NEDRUG_HOME, watched, v.get("BIZRNO") or "")


async def _letter(c: GovClient):
    return (await c.data_go("DrugSafeLetterService02/getDrugSafeLetterList02", 1, 50))[1]


def _letter_row(v: dict, rules: Rules) -> dict | None:
    body = v.get("PBANC_CONT") or ""
    # 제목이 '안전성 서한 배포 알림'처럼 같은 경우가 많아 본문의 약 이름을 앞에 붙인다
    m = re.search(r"[\"“'‘]([^\"”'’]{2,40})[\"”'’]", body) or re.search(r"\(([^()]{2,40})\)에 대한 안전성", body)
    title = v.get("TITLE") or "안전성 서한"
    if m and m.group(1) not in title:
        title = f"{title} ({m.group(1)})"
    return _row("mfds:letter", v.get("SAFT_LETT_NO") or _h(title), "식약처", f"[{v.get('PBANC_DIVS_NM') or '안전성서한'}] {title}",
                _ymd(v.get("PBANC_YMD")), RED, _clip(body, 800), v.get("ATTACH_FILE_URL") or NEDRUG_HOME, False)


async def _admin(c: GovClient):
    return await c.data_go_latest("MdcinExaathrService04/getMdcinExaathrList04", 100, 2)


def _admin_row(v: dict, rules: Rules) -> dict | None:
    corp, law = v.get("ENTP_NAME") or "", (v.get("BEF_APPLY_LAW") or "") + (v.get("EXPOSE_CONT") or "")
    cosmetic = "화장품법" in law and not v.get("ITEM_NAME")
    watched = rules.is_watched(company_key(corp))
    seq = (v.get("ITEM_SEQ") or "").split(",")[0].strip()
    what = _clip(v.get("ITEM_NAME") or "", 60)
    return _row("mfds:admin", v.get("ADM_DISPS_SEQ") or _h(corp, law), corp,
                f"[행정처분] {what + ' · ' if what else ''}{_clip(v.get('ADM_DISPS_NAME'), 90)}",
                _ymd(v.get("LAST_SETTLE_DATE")), GRAY if cosmetic else (RED if watched else YELLOW),
                f"{_clip(v.get('EXPOSE_CONT'), 600)}\n처분: {_clip(v.get('ADM_DISPS_NAME'), 300)}",
                NEDRUG_ITEM.format(seq) if seq else NEDRUG_HOME, watched, v.get("BIZRNO") or "")


async def _shortage(c: GovClient):
    return await c.data_go_latest("MdcinPrdctnIncmeSuplyService2/getMdcinPrdctnIncmeSuplyList", 100, 2)


def _shortage_row(v: dict, rules: Rules) -> dict | None:
    corp, seq = v.get("ENTP_NAME") or "", v.get("ITEM_SEQ") or ""
    watched = rules.is_watched(company_key(corp))
    reason = v.get("SUSPEND_REASON") or "-"
    return _row("mfds:shortage", v.get("SUSPEND_REPORT_SEQ") or _h(corp, seq), corp,
                f"[공급중단 보고] {v.get('ITEM_NAME') or ''} ({v.get('SUSPEND_REPORT_FLAG') or ''})",
                _ymd(v.get("REPORT_DATE")), RED if watched else YELLOW,
                f"중단(예정)일 {v.get('SUSPEND_DATE') or '-'} · 사유: {_clip(reason, 300)} · 처리 상태: {v.get('REPORT_PGS_CODE') or '-'}",
                NEDRUG_ITEM.format(seq) if seq else NEDRUG_HOME, watched, v.get("BIZRNO") or "")


async def _trial(c: GovClient):
    return await c.data_go_latest("MdcinClincTestInfoService02/getMdcinClincTestInfoList02", 100, 2)


def _trial_row(v: dict, rules: Rules) -> dict | None:
    corp, step = (v.get("APPLY_ENTP_NAME") or "").strip(), (v.get("CLINIC_STEP_NAME") or "").strip()
    watched = rules.is_watched(company_key(corp))
    be = step in ("생동", "생물학적동등성") or "생물학적 동등성" in (v.get("CLINIC_EXAM_TITLE") or "")
    level = GRAY if be else (RED if watched else YELLOW)
    return _row("mfds:trial", v.get("CLNC_TEST_SN") or _h(corp, v.get("GOODS_NAME")), corp,
                f"[임상 승인] {v.get('GOODS_NAME') or ''} {step}".strip(), _ymd(v.get("APPROVAL_TIME")), level,
                f"{_clip(v.get('CLINIC_EXAM_TITLE'), 500)}\n실시기관: {_clip(v.get('LAB_NAME'), 300)}",
                NEDRUG_HOME, watched)


async def _device_recall(c: GovClient):
    items = await c.data_go_latest("MdlpRtrvlSleStpgeInfoService04/getItemNameList04", 100, 1)
    firms = await c.data_go_latest("MdlpRtrvlSleStpgeInfoService04/getCompanyNameList04", 100, 1)
    by_time = {f.get("REPORT_SUBMIT_DATE"): f for f in firms}
    for i in items:  # 품목 목록에는 업체명이 없어 같은 보고 시각의 업체 목록과 맞춘다
        i["_firm"] = by_time.get(i.get("REPORT_SUBMIT_DATE")) or {}
    return items


def _device_recall_row(v: dict, rules: Rules) -> dict | None:
    firm = v.get("_firm") or {}
    corp = firm.get("ENTP_NAME") or "(업체 미상)"
    watched = rules.is_watched(company_key(corp))
    return _row("mfds:devrecall", f"{v.get('DEPT_RECEIPT_NO')}:{v.get('RECALL_ITEM_SEQ')}", corp,
                f"[의료기기 회수] {v.get('ITEM_NAME') or ''} ({v.get('RECALL_REPORT_NAME') or '보고'})",
                _ymd(v.get("REPORT_SUBMIT_DATE")), RED if watched else YELLOW,
                f"{v.get('GRADE') or '-'}등급 · 품목 {v.get('MEA_CLASS_NAME') or '-'} · {firm.get('REPORT_KIND_NAME') or ''}"
                f"{' · 사유: ' + _clip(firm.get('RTRVL_RESN_CN'), 300) if firm.get('RTRVL_RESN_CN') else ''}",
                NEDRUG_HOME, watched, firm.get("BRNO") or "")


async def _permit(c: GovClient):
    """품목허가: 날짜 조건이 없어, 품목일련번호(앞 4자리가 연도)에 올해(1월이면 작년도)를 넣어 올해 것만 읽는다."""
    years = [now().strftime("%Y")] + ([str(now().year - 1)] if now().month == 1 else [])
    out: list[dict] = []
    for y in years:  # 이 조건은 '포함' 검색이라 결과에서 앞자리가 연도인 것만 남긴다
        out += [r for r in await c.data_go_all("DrugPrdtPrmsnInfoService08/getDrugPrdtPrmsnInq08", prdlst_Stdr_code=y)
                if str(r.get("ITEM_SEQ") or "").startswith(y)]
    return out


def _permit_row(v: dict, rules: Rules) -> dict | None:
    corp, seq = (v.get("ENTP_NAME") or "").strip(), v.get("ITEM_SEQ") or ""
    watched = rules.is_watched(company_key(corp))
    kind, induty = v.get("PERMIT_KIND_CODE") or "", v.get("INDUTY") or ""
    # 감시 기업·첨단바이오는 중요, 신고(허가보다 간단한 절차) 품목은 기록
    level = RED if watched or "첨단바이오" in induty else (GRAY if kind == "신고" else YELLOW)
    return _row("mfds:permit", seq, corp, f"[품목{kind or '허가'}] {v.get('ITEM_NAME') or ''} ({v.get('SPCLTY_PBLC') or '-'})",
                _ymd(v.get("ITEM_PERMIT_DATE")), level,
                f"성분: {_clip(v.get('ITEM_INGR_NAME'), 200) or '-'} · 분류: {v.get('PRDUCT_TYPE') or '-'} · 업종: {induty or '-'}",
                NEDRUG_ITEM.format(seq) if seq else NEDRUG_HOME, watched, v.get("BIZRNO") or "")


async def _device_trial(c: GovClient):
    return await c.data_go_all("MdeqClncTestPlanAprvAplyListService/getMdeqClncTestPlanAprvAplyListInq")


def _device_trial_row(v: dict, rules: Rules) -> dict | None:
    if (v.get("DEL_YN") or "N") == "Y" or (v.get("INFO_RLS_YN") or "Y") == "N":
        return None
    corp = v.get("APLY_BSSH_NM") or v.get("MNFT_IPRT_BSSH_NM") or ""
    watched = rules.is_watched(company_key(corp))
    kind = " ".join(x for x in (v.get("CLINIC_EXAM_CODE_NAME"), v.get("CLINIC_EXAM_DETAIL_CODE_NAME")) if x)
    return _row("mfds:devtrial", v.get("CLST_PLAN_APRV_NO") or _h(corp, v.get("PRDT_NM")), corp,
                f"[의료기기 임상 승인] {v.get('PRDT_NM') or ''}",
                _first_date(v, "APPROVAL_DATE", *sorted(k for k in v if k.endswith(("_DATE", "_DT", "_YMD")) and k != "APPROVAL_DATE")),
                RED if watched else YELLOW,
                f"분류번호 {v.get('MDEQ_CLSF_NO') or '-'}{' · ' + kind if kind else ''} · 제조·수입 {v.get('MNFT_IPRT_BSSH_NM') or '-'}",
                NEDRUG_HOME, watched, v.get("BRNO") or "")


async def _rare(c: GovClient):
    return await c.data_go_latest("RareMdcinInfoService03/getRareMdcinList03", 100, 1)


def _rare_row(v: dict, rules: Rules) -> dict | None:
    corp = v.get("APPLY_NAME") or v.get("MANUF_NAME") or ""
    watched = rules.is_watched(company_key(corp))
    name = v.get("GOODS_NAME") or v.get("PRODT_NAME") or ""
    return _row("mfds:rare", v.get("RARITY_DRUG_APPOINT_NO") or _h(name), corp or "-", f"[희귀의약품 지정] {name}",
                _ymd(v.get("APPOINT_DATE")), RED if watched else YELLOW,
                f"대상 질환: {_clip(v.get('TARGET_DISEASE'), 400) or '-'}\n제조원: {v.get('MANUF_NAME') or '-'}"
                f"{' · 지정 취소 ' + str(v.get('APPOINT_CANCEL_DATE')) if v.get('APPOINT_CANCEL_DATE') else ''}",
                NEDRUG_HOME, watched)


async def _device_permit(c: GovClient):
    out: list[dict] = []
    for d in range(c.days_back(3)):  # 허가일자 조건으로 최근 3일 (하루 수십 건). 멈췄던 기간이 있으면 그만큼 더
        day = (now() - timedelta(days=d)).strftime("%Y%m%d")
        out += await c.data_go_all("MdlpPrdlstPrmisnInfoService06/getMdlpPrdlstPrmisnList05", 100, 10, prmisnDt=day)
    return out


def _device_permit_row(v: dict, rules: Rules) -> dict | None:
    corp, no = v.get("ENTRPS") or "", v.get("PRDUCT_PRMISN_NO") or ""
    if v.get("RTRCN_DSCTN_DIVS_CD"):  # 취하·취소된 것
        return None
    watched = rules.is_watched(company_key(corp))
    kind = "허가" if "허" in no else "인증" if "인" in no else "신고" if "신" in no else "허가"
    maker = v.get("MANUF_NM") or v.get("MNFT_CLNT_NM")
    return _row("mfds:devpermit", no or _h(corp, v.get("PRDUCT")), corp, f"[의료기기 {kind}] {v.get('PRDUCT') or ''}",
                _ymd(v.get("PRMISN_DT")), RED if watched else (YELLOW if kind == "허가" else GRAY),
                f"번호 {no or '-'}{' · 제조원 ' + maker if maker else ''}", NEDRUG_HOME, watched)


HEALTH_AGENCIES = ("보건복지부", "식품의약품안전처", "질병관리청")
HEALTH_LAWS = ("의료법", "약사법", "건강보험", "의료기기", "감염병", "응급의료", "공공보건", "보건의료", "정신건강", "마약류",
               "첨단재생", "희귀질환", "암관리", "혈액관리", "장기등", "생명윤리", "간호법", "의료급여", "국민건강증진")


async def _notice(c: GovClient):
    q = {"reqFrom": (now() - timedelta(days=c.days_back(14, 30))).strftime("%Y%m%d"), "reqTo": now().strftime("%Y%m%d")}
    rows: list[dict] = []
    total = 0
    for page in range(1, 11):  # 100건씩, 전체 건수만큼 (최대 10쪽)
        root = await c.data_go_xml("1741000/ApiPblancLgsltService/getApiPblancLgsltList", pageNo=page, pageSize=100, **q)
        got = [{ch.tag: (ch.text or "").strip() for ch in it} for it in root.iter("item")]
        rows += got
        total = int(root.findtext(".//totalCount") or 0)
        # 전체 건수를 알면 그만큼, 모르면 한 쪽이 덜 찼을 때 멈춘다
        if not got or (len(rows) >= total if total else len(got) < 100):
            break
    if total and len(rows) < total:
        c.notes.append(f"관보 {len(rows):,}/{total:,}건만 읽음")
    elif not total and rows and len(rows) >= 1000:  # 전체 건수를 모르는데 10쪽이 다 찼으면 더 있을 수 있다
        c.notes.append(f"관보 {len(rows):,}건까지만 읽음")
    return [r for r in rows if r.get("cntntSj", "").startswith(HEALTH_AGENCIES)
            or any(w in r.get("cntntSj", "") for w in HEALTH_LAWS)]


def _notice_row(v: dict, rules: Rules) -> dict | None:
    title = v.get("cntntSj") or ""
    agency = re.match(r"^(.+?)(공고|고시|훈령|예규)", title)
    inner = re.search(r"\((.+)\)\s*$", title)
    path = v.get("pdfFilePath") or ""
    return _row("gov:notice", v.get("cntntSeqNo") or _h(title), agency.group(1) if agency else "관보",
                f"[입법예고] {inner.group(1) if inner else title}", _ymd(v.get("hopePblictDt")), YELLOW,
                f"{title}\n근거: {v.get('basisLawNm') or '-'}"
                f"{chr(10) + _clip(v.get('rvsnRsnMainCn'), 600) if v.get('rvsnRsnMainCn') else ''}",
                f"https://gwanbo.go.kr{path}" if path.startswith("/") else "https://gwanbo.go.kr", False)


async def _policy_news(c: GovClient):
    root = await c.data_go_xml("1371000/policyNewsService2/policyNewsList2",
                               startDate=(now() - timedelta(days=c.days_back(2, 3))).strftime("%Y%m%d"),
                               endDate=now().strftime("%Y%m%d"))
    rows = [{ch.tag: "".join(ch.itertext()).strip() for ch in it} for it in root.iter("NewsItem")]
    return [r for r in rows if r.get("MinisterCode") in HEALTH_AGENCIES]


def _policy_news_row(v: dict, rules: Rules) -> dict | None:
    d = re.match(r"(\d{2})/(\d{2})/(\d{4})", v.get("ApproveDate") or "")
    date = _ymd(f"{d.group(3)}{d.group(1)}{d.group(2)}") if d else _ymd(v.get("ApproveDate"))
    if not date:  # 날짜를 못 읽은 기사를 오늘 소식으로 넣지 않는다
        raise ValueError(f"정책뉴스 날짜 형식: {v.get('ApproveDate')!r}")
    sub = re.sub(r"<[^>]+>", " ", v.get("SubTitle1") or "")
    return _row("gov:news", v.get("NewsItemId") or _h(v.get("Title")), v.get("MinisterCode") or "정부",
                f"[정책뉴스] {v.get('Title') or ''}", date, YELLOW,
                _clip(sub, 600), v.get("OriginalUrl") or "https://www.korea.kr", False)


# --- 국회 -----------------------------------------------------------------------------------
COMMITTEE = "보건복지위원회"


async def _bills(c: GovClient):
    return await c.assembly("nzmimeepazxkubdpn", 1, 100, AGE=22, COMMITTEE=COMMITTEE)


def _bill_row(v: dict, rules: Rules) -> dict | None:
    proposer = v.get("PROPOSER") or ""
    lead = re.sub(r"의원.*$", "", proposer).strip()
    return _row("assembly:bill", v.get("BILL_ID") or v.get("BILL_NO"), f"{lead} 의원" if lead else proposer or "국회",
                f"[법안 발의] {v.get('BILL_NAME') or ''}", _ymd(v.get("PROPOSE_DT")), YELLOW,
                f"제안: {proposer} · 소관: {v.get('COMMITTEE') or COMMITTEE} · 의안번호 {v.get('BILL_NO') or '-'}",
                v.get("DETAIL_LINK") or "https://likms.assembly.go.kr/bill/", False)


async def _plenary(c: GovClient):
    rows = await c.assembly("nwbpacrgavhjryiph", 1, 100, AGE=22)
    return [r for r in rows if (r.get("COMMITTEE_NM") or "") == COMMITTEE]


def _plenary_row(v: dict, rules: Rules) -> dict | None:
    result = v.get("PROC_RESULT_CD") or "처리"
    passed = "가결" in result
    votes = (f"재석 {v.get('VOTE_TCNT')} · 찬성 {v.get('YES_TCNT')} · 반대 {v.get('NO_TCNT')} · 기권 {v.get('BLANK_TCNT')}"
             if v.get("VOTE_TCNT") else "표결 정보 없음")
    return _row("assembly:plenary", v.get("BILL_ID") or v.get("BILL_NO"), "국회 본회의",
                f"[본회의 {result}] {v.get('BILL_NM') or ''}", _ymd(v.get("RGS_PROC_DT")), RED if passed else YELLOW,
                f"{votes} · 제안: {v.get('PROPOSER') or '-'} · 소관: {COMMITTEE}",
                v.get("LINK_URL") or "https://likms.assembly.go.kr/bill/", False)


async def _seminars(c: GovClient):
    rows = await c.assembly("nfcoioopazrwmjrgs", 1, 100)
    return [r for r in rows if any(w in f"{r.get('TITLE')} {r.get('NAME')} {r.get('DESCRIPTION')}" for w in HEALTH_WORDS)]


def _seminar_row(v: dict, rules: Rules) -> dict | None:
    day = _ymd(v.get("SDATE"))
    if not day:
        return None
    md = f"{int(day[4:6])}/{int(day[6:8])}"
    row = _row("assembly:seminar", f"{day}:{_h(v.get('TITLE'))}", v.get("NAME") or "국회",
               f"[토론회 {md}] {v.get('TITLE') or ''}", day, YELLOW,
               f"일시 {v.get('SDATE')} {v.get('STIME') or ''} · 장소 {v.get('LOCATION') or '-'}\n{_clip(v.get('DESCRIPTION'), 600)}",
               v.get("LINK") or "https://ampos.nanet.go.kr:7443/seminarList.do", False)
    row["event"] = True  # 날짜가 행사일이라 '접수일'로는 오늘을 쓴다
    return row


FEEDS: list[Feed] = [
    Feed("mfds:recall", "mfds", "의약품 회수", _recall, _recall_row),
    Feed("mfds:letter", "mfds", "안전성서한", _letter, _letter_row),
    Feed("mfds:admin", "mfds", "의약품 행정처분", _admin, _admin_row),
    Feed("mfds:shortage", "mfds", "공급중단 보고", _shortage, _shortage_row),
    Feed("mfds:trial", "mfds", "임상시험 승인", _trial, _trial_row),
    Feed("mfds:devrecall", "mfds", "의료기기 회수", _device_recall, _device_recall_row),
    Feed("mfds:permit", "mfds", "의약품 허가", _permit, _permit_row, every_min=60),
    Feed("mfds:devtrial", "mfds", "의료기기 임상 승인", _device_trial, _device_trial_row, every_min=180),
    Feed("mfds:rare", "mfds", "희귀의약품 지정", _rare, _rare_row, every_min=360),
    Feed("mfds:devpermit", "mfds", "의료기기 허가", _device_permit, _device_permit_row, every_min=60),
    Feed("gov:notice", "gov", "입법예고", _notice, _notice_row, every_min=60),
    Feed("gov:news", "gov", "정책뉴스", _policy_news, _policy_news_row, every_min=20),
    Feed("assembly:bill", "assembly", "법안 발의", _bills, _bill_row, "na"),
    Feed("assembly:plenary", "assembly", "본회의 처리", _plenary, _plenary_row, "na"),
    Feed("assembly:seminar", "assembly", "토론회", _seminars, _seminar_row, "na"),
]


@dataclass
class GovCollector:
    client: GovClient
    db: Database
    rules: Rules
    feeds: list[Feed] = field(default_factory=lambda: list(FEEDS))

    def enabled_feeds(self) -> list[Feed]:
        return [f for f in self.feeds if (self.client.dg_key if f.needs == "dg" else self.client.na_key)]

    async def poll(self) -> tuple[list[dict], dict[str, str]]:
        """모든 피드를 한 번 돈다. (새로 저장한 알림 대상 행, 피드별 상태)."""
        new_rows: list[dict] = []
        status: dict[str, str] = {}
        for feed in self.enabled_feeds():
            last_key, fail_key = f"gov_last:{feed.key}", f"gov_fail:{feed.key}"
            last, failed_at = self.db.get(last_key), self.db.get(fail_key)
            if feed.every_min:
                if last and now() - datetime.fromisoformat(last) < timedelta(minutes=feed.every_min - 1):
                    continue
                # 무거운 피드가 방금 실패했으면 매 수집마다 다시 두드리지 않고 30분 쉰다
                if failed_at and now() - datetime.fromisoformat(failed_at) < timedelta(minutes=29):
                    continue
            self.client.notes = []
            self.client.since = datetime.fromisoformat(last) if last else None
            try:
                raw = await feed.fetch(self.client)
                rows, added, bad = self._ingest(feed, raw)
                new_rows += rows
                head = "일부만 수집" if (self.client.notes or bad) else "정상"
                extra = ("".join(f" · {n}" for n in self.client.notes) + (f" · 형식 오류 {bad}건" if bad else "")
                         + (f" · 날짜 없음 {self.skipped}건 건너뜀" if getattr(self, "skipped", 0) else ""))
                status[feed.key] = f"{head} · {added}건 추가{extra}"
                if raw and bad == len(raw):  # 받은 것을 하나도 못 읽었으면 정상이 아니다
                    status[feed.key] = f"오류: 받은 {bad}건을 모두 읽지 못함 (형식 변경?)"
                if bad:
                    # 못 읽은 건이 있으면 '마지막 성공'을 앞당기지 않는다 → 다음 수집이 그 기간을 다시 훑는다
                    self.db.set(fail_key, now_iso())
                else:
                    self.db.set(last_key, now_iso())
                    self.db.set(fail_key, "")
            except Exception as e:  # noqa: BLE001 - 한 피드가 실패해도 나머지는 돈다
                msg = redact_keys(repr(e), self.client.dg_key, self.client.na_key)
                status[feed.key] = f"오류: {_clip(msg, 180)}"
                self.db.set(fail_key, now_iso())
                self.db.log("error", f"gov {feed.key}: {msg}"[:400])
                log.warning("gov feed %s failed: %s", feed.key, msg)
        return new_rows, status

    def _ingest(self, feed: Feed, raw: list[dict]) -> tuple[list[dict], int]:
        boot_key = f"gov_boot:{feed.key}"
        boot = self.db.get(boot_key) or ""
        first = not boot
        today = now().strftime("%Y%m%d")
        # 수집을 시작한 날(전날까지 여유). 그보다 앞선 날짜의 항목은 늦게 보여도 새 소식이 아니므로 알리지 않는다
        boot_day = boot if len(boot) == 8 else today
        watch_from = (datetime.strptime(boot_day, "%Y%m%d") - timedelta(days=1)).strftime("%Y%m%d")
        boot_cut = (now() - timedelta(days=BOOTSTRAP_DAYS)).strftime("%Y%m%d")
        keep_cut = (now() - timedelta(days=KEEP_DAYS)).strftime("%Y%m%d")
        alerts, added, bad = [], 0, 0
        self.skipped = 0
        for v in raw:
            try:
                r = feed.convert(v, self.rules)
            except MissingDate:
                self.skipped += 1
                continue
            except Exception as e:  # noqa: BLE001 - 형식이 다른 한 건 때문에 피드 전체가 멈추지 않게
                bad += 1
                msg = redact_keys(repr(e), self.client.dg_key, self.client.na_key)
                self.db.log("error", f"gov {feed.key} convert: {msg}"[:300])
                continue
            if not r:
                continue
            event = r.pop("event", False)
            date = r["rcept_dt"]
            if not event and date < (boot_cut if first else keep_cut):
                continue
            key = r.pop("ref")
            if self.db.one("SELECT 1 FROM disclosures WHERE rcept_no=?", (key,)):
                continue
            quiet = first or (not event and date < watch_from)
            seen_at = now_iso()
            if quiet and not event and date < today:
                # 처음 들여온 과거 항목은 그날 수집된 것처럼 둔다 ('미확인' 3일 창에 몰리지 않게)
                seen_at = f"{date[:4]}-{date[4:6]}-{date[6:8]}T09:00:00+09:00"
            row = {**r, "rcept_no": key, "stock_code": None, "flr_nm": {"mfds": "식약처", "assembly": "국회"}.get(feed.source, "정부"),
                   "keyword": feed.label, "is_correction": 0, "first_seen_at": seen_at, "source": feed.source,
                   "alerted_at": "bootstrap" if quiet else None}
            if event:
                row["rcept_dt"] = today
            self.db.execute(
                """INSERT OR IGNORE INTO disclosures(rcept_no, corp_code, corp_name, stock_code, report_nm, rcept_dt,
                   flr_nm, rm, level, keyword, is_correction, watched, first_seen_at, source, link, alerted_at)
                   VALUES(:rcept_no,:corp_code,:corp_name,:stock_code,:report_nm,:rcept_dt,:flr_nm,:rm,:level,:keyword,
                          :is_correction,:watched,:first_seen_at,:source,:link,:alerted_at)""", row)
            added += 1
            if not quiet:
                alerts.append(row)
        if first and (added or not raw or bad < len(raw)):  # 하나도 못 읽은 첫 수집은 '처음'으로 치지 않는다
            self.db.set(boot_key, today)
        return alerts, added, bad
