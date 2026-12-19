# -*- coding: utf-8 -*-
"""
네이버 블로그 원고 자동 생성기 (Gemini API 무료 티어용)

흐름:
  inputs/ 폴더의 원본 데이터(.json / .txt)
    → Gemini로 JSON 구조 원고 생성
    → 자동 검수(허위 경험담, AI 말투, 원본에 없는 숫자, 원문 복사, 글자수 등)
    → (선택) 2차 팩트체크 호출
    → 문제 있으면 피드백 붙여서 재생성 (최대 N회)
    → outputs/ 폴더에 post.txt / post.html / post.json / report.txt / meta.json 저장

사용법:
  python blog_generator.py                 # inputs/ 안의 모든 파일 처리
  python blog_generator.py --file a.json   # 특정 파일만
  python blog_generator.py --list-models   # 내 키로 쓸 수 있는 모델 이름 확인
  python blog_generator.py --dry-run       # API 호출 없이 입력 파일/프롬프트만 점검
  python blog_generator.py --no-factcheck  # 2차 팩트체크 끄기 (요청 수 절약)
  python blog_generator.py --selftest      # API 없이 검수 로직 자체 테스트
"""
from __future__ import annotations

import argparse
import html
import json
import math
import os
import random
import re
import shutil
import sys
import time
import traceback
import warnings
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import List, Optional

warnings.filterwarnings("ignore", category=FutureWarning)
warnings.filterwarnings("ignore", category=UserWarning)

# 윈도우 파워쉘에서 한글 깨짐 방지
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except Exception:
        pass

try:
    from pydantic import BaseModel, ValidationError
except ImportError:
    print("[설치 필요] pip install google-genai  (pydantic이 같이 설치됩니다)")
    sys.exit(1)

try:
    from google import genai
    from google.genai import errors as genai_errors
    from google.genai import types
except ImportError:
    print("[설치 필요] pip install google-genai")
    print("예전 패키지(google-generativeai)는 단종됐으니 pip uninstall google-generativeai 로 지워도 됩니다.")
    sys.exit(1)

try:
    import httpx
    NETWORK_ERRORS = (httpx.HTTPError, ConnectionError, TimeoutError, OSError)
except ImportError:
    NETWORK_ERRORS = (ConnectionError, TimeoutError, OSError)


# =====================================================================
# 설정 (여기 숫자만 바꿔서 조절)
# =====================================================================
BASE_DIR = Path(__file__).resolve().parent
INPUT_DIR = BASE_DIR / "inputs"
DONE_DIR = INPUT_DIR / "done"
FAILED_DIR = INPUT_DIR / "failed"
OUTPUT_DIR = BASE_DIR / "outputs"
LOG_DIR = BASE_DIR / "logs"
SYSTEM_PROMPT_FILE = BASE_DIR / "system_prompt.txt"
ENV_FILE = BASE_DIR / ".env"
USAGE_FILE = LOG_DIR / "usage.json"

# 앞에서부터 순서대로 시도. 404(모델 없음)가 나면 다음 모델로 넘어감.
# 에러 메시지가 새 모델을 추천하면 자동으로 목록에 추가됨.
# --list-models 로 확인한 이름을 여기에 추가해도 됨.
MODEL_CANDIDATES = ["gemini-3.8-flash"]

TEMPERATURE = 0.8               # 원고 생성 창의성 (0~1)
MAX_OUTPUT_TOKENS = 16384
MAX_GENERATION_ATTEMPTS = 3     # 검수 실패 시 재생성 최대 횟수
MAX_API_RETRIES = 6             # 네트워크/서버 오류 재시도 횟수
MIN_SECONDS_BETWEEN_REQUESTS = 7.0   # 무료 티어 분당 요청 제한 대비 간격
DAILY_REQUEST_LIMIT = 100       # 하루 최대 요청 수 (AI Studio에서 내 한도 보고 조절)
ENABLE_FACT_CHECK = True        # 2차 팩트체크 (글 1개당 요청 1회 추가)
DEFAULT_IS_AFFILIATE = True     # 입력 파일에 제휴 여부가 없을 때 기본값
MAX_RAW_CHARS = 30000           # 원본 데이터가 이보다 길면 잘라냄

# 검수 기준
TITLE_MAX_LEN = 28
TITLE_KEYWORD_ZONE = 12
SUMMARY_LINE_COUNT = 3
SECTION_MIN, SECTION_MAX = 3, 4
TAG_MIN, TAG_MAX = 5, 7
PARAGRAPH_MAX_SENTENCES = 4
KEYWORD_MAX_REPEAT = 8
BODY_MIN_CHARS, BODY_MAX_CHARS = 800, 6000
COPY_WARN_LEN = 20              # 원문과 공백 제외 20자 이상 똑같으면 경고
COPY_ERROR_LEN = 40             # 40자 이상 똑같으면 복붙으로 판단 → 재생성

LINK_PLACEHOLDER = "[이곳에 외부 링크 삽입 예정]"
FTC_TEXT = "이 포스팅은 쿠팡 파트너스 활동의 일환으로, 이에 따른 일정액의 수수료를 제공받습니다."

# 유형별 추가 지침
CONTENT_TYPES = {
    "coupang": ("쿠팡 상품 소개/비교", [
        "정보를 비교·정리해주는 큐레이터 시점. 직접 써본 척 금지.",
        "원본에 있는 스펙·가격·옵션만 사용. 원본에 없는 재질·기능·내구성·사용감 서술 금지.",
        "장점은 원본 스펙에서 논리적으로 도출되는 것만 (예: '12cm 옵션이 있어 좁은 틈에 맞추기 좋다').",
        "'이런 분께 맞아요 / 이런 분은 다른 걸 보세요' 같은 구매 판단 기준을 넣어 신뢰도와 전환율을 같이 잡을 것.",
    ]),
    "news": ("뉴스/이슈 정리", [
        "기사 문장을 옮기지 말고 사실(누가·언제·무엇·수치)만 뽑아 새로 서술.",
        "독자 입장에서 '그래서 나한테 뭐가 달라지는지' 중심으로 풀 것.",
        "언론사·기자 이름 인용은 최소화.",
    ]),
    "community": ("커뮤니티 인기글 큐레이션", [
        "실명·닉네임·구체 지역·업체명·직장명 등 식별 가능한 정보는 삭제하거나 일반화.",
        "원글 문장을 그대로 인용하지 말고 요지만 새 문장으로 요약.",
        "특정인 비난·조롱 금지. 조회수 등 수치는 원본 그대로.",
    ]),
    "subscription": ("청약/공공 일정", [
        "날짜·시간·접수처·대상 조건은 원본 그대로 정확히.",
        "원본에 없는 자격조건·경쟁률·분양가·당첨 가능성 추정 금지.",
        "일정은 bullets에 날짜순으로 정리.",
    ]),
    "travel": ("여행 상품 특가", [
        "가격·출발일·일정·포함사항은 원본 그대로. 다녀온 척 금지.",
        "원본에 없는 호텔 등급·포함사항·현지 정보 추측 금지.",
    ]),
    "general": ("일반 정보글", [
        "원본에 있는 사실만 사용.",
    ]),
}
VOLATILE_TYPES = {"coupang", "travel", "subscription", "news"}

# 금지 표현
INTRO_BANNED = ["안녕하세요", "오늘은", "이번 포스팅", "이번 글에서는", "이번 시간"]
AI_CLICHES = [
    "알아보겠습니다", "알아볼게요", "알아보도록", "살펴보겠습니다", "살펴볼게요",
    "어떨까요", "마무리하며", "결론적으로", "도움이 되셨길", "도움이 되었으면",
    "유익한 정보", "에 대해 알아", "정리해 보았습니다", "정리해보았습니다",
]
HEDGING_STRONG = [
    "확인되지 않은", "확인되지 않았", "재확인", "후보 명칭", "기록만 보존", "비교에서 뺐",
    "자료 기준", "직접 사용 후기 아님", "사용 후기 아님", "사용해보지 않", "써보지 않",
    "정확하지 않을 수", "보장할 수 없", "AI가 작성", "인공지능이 작성",
]
HEDGING_SOFT = ["확인 필요", "확인이 필요", "것 같아요", "일 수도 있", "수도 있습니다"]
OVERHYPE = ["무조건 사세요", "무조건 사야", "인생템", "삶의 질 수직", "안 사면 손해", "역대급"]
FAKE_EXPERIENCE_PATTERNS = [
    r"제가\s*(직접|써|사용|구매|사서|샀|주문)",
    r"저는\s*[^.!?]{0,25}(샀|구매했|주문했|써\s*봤|사용해\s*봤|쓰고\s*있|사용\s*중|다녀왔)",
    r"(써|사용해|먹어|발라|입어|다녀와)\s*보니",
    r"내돈내산", r"찐후기", r"실사용\s*후기", r"직접\s*(써|사용해)\s*본",
    r"(한|두|몇)\s*(달|주)\s*(동안\s*)?(써|사용)", r"(우리|저희)\s*집(은|에서는|에선)",
]


# =====================================================================
# 출력 스키마 (Gemini가 이 구조대로 JSON을 뱉게 강제)
# 주의: Gemini 스키마는 기본값(default)을 지원 안 해서 전부 필수 필드로 둠
# =====================================================================
class TitleCandidate(BaseModel):
    title: str
    style: str
    reason: str


class Section(BaseModel):
    heading: str
    paragraphs: List[str]
    bullets: List[str]
    quote: str
    image_suggestion: str


class FAQ(BaseModel):
    question: str
    answer: str


class BlogPost(BaseModel):
    main_keyword: str
    sub_keywords: List[str]
    title_candidates: List[TitleCandidate]
    recommended_title_index: int
    summary_lines: List[str]
    sections: List[Section]
    faqs: List[FAQ]
    cta_text: str
    tags: List[str]
    thumbnail_suggestion: str


class UnsupportedClaim(BaseModel):
    claim: str
    reason: str


class FactCheckResult(BaseModel):
    unsupported_claims: List[UnsupportedClaim]


FACT_CHECK_SYSTEM = """너는 꼼꼼한 팩트체커다.
[원본 데이터]와 [원고]를 비교해서, 원고에 있는 사실 주장 중 원본 데이터로 뒷받침되지 않는 것을 전부 찾아라.
대상: 가격, 할인율, 날짜, 치수, 스펙, 재질, 기능, 옵션, 순위, 조회수, 판매량, 인기, 사용 경험, 외부 상식 수치.
원본 가격 두 개로 계산한 차액·할인율은 뒷받침되는 것으로 본다.
제외: 일반적인 구매 요령(예: '사기 전에 줄자로 재보세요'), 감정 표현, 제목 수사, 원본 사실을 바꿔 말한 것.
없으면 unsupported_claims를 빈 배열로 둔다. 애매하면 넣지 마라(오탐보다 누락이 낫다)."""


# =====================================================================
# 공통 유틸
# =====================================================================
_LOG_FILE: Optional[Path] = None


def log(msg: str) -> None:
    line = f"[{datetime.now().strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    if _LOG_FILE:
        try:
            with open(_LOG_FILE, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass


def today_korean(d: Optional[date] = None) -> str:
    d = d or date.today()
    return f"{d.year}년 {d.month}월 {d.day}일"


def safe_filename(text: str, limit: int = 30) -> str:
    text = re.sub(r'[\\/:*?"<>|\r\n\t]', "", text).strip()
    text = re.sub(r"\s+", "_", text)
    return (text[:limit] or "untitled").rstrip("._")


def ensure_dirs() -> None:
    for d in (INPUT_DIR, DONE_DIR, FAILED_DIR, OUTPUT_DIR, LOG_DIR):
        d.mkdir(parents=True, exist_ok=True)


class FatalAPIError(Exception):
    """재시도해도 소용없는 오류 (키 오류, 지역 제한, 모델 없음 등)"""


class DailyQuotaExceeded(Exception):
    """오늘 할당량 소진 → 전체 중단"""


# =====================================================================
# API 키 로딩
# =====================================================================
def load_api_key() -> str:
    key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not key and ENV_FILE.exists():
        for raw_line in ENV_FILE.read_text(encoding="utf-8-sig").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
                key = v.strip().strip('"').strip("'")
                break
    if not key or "여기에" in key or len(key) < 20:
        print("\n[API 키 없음]")
        print(f"  {ENV_FILE} 파일을 만들고 아래 한 줄을 넣어주세요:")
        print("  GEMINI_API_KEY=발급받은키")
        print("  (.env.example 파일을 복사해서 이름을 .env 로 바꾸면 편해요)\n")
        sys.exit(1)
    return key


# =====================================================================
# 하루 사용량 기록
# =====================================================================
def _load_usage() -> dict:
    try:
        return json.loads(USAGE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def get_today_usage() -> int:
    return int(_load_usage().get(date.today().isoformat(), 0))


def add_usage(n: int = 1) -> None:
    data = _load_usage()
    k = date.today().isoformat()
    data[k] = int(data.get(k, 0)) + n
    # 최근 30일치만 보관
    data = dict(sorted(data.items())[-30:])
    try:
        USAGE_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


# =====================================================================
# Gemini 호출 래퍼 (재시도 / 모델 교체 / 할당량 처리)
# =====================================================================
class GeminiClient:
    def __init__(self, api_key: str, models: List[str]):
        self.client = genai.Client(api_key=api_key)
        self.models = list(models)
        self.idx = 0
        self._last_call = 0.0

    @property
    def model(self) -> str:
        return self.models[self.idx]

    def _throttle(self) -> None:
        gap = time.time() - self._last_call
        if gap < MIN_SECONDS_BETWEEN_REQUESTS:
            time.sleep(MIN_SECONDS_BETWEEN_REQUESTS - gap)
        self._last_call = time.time()

    @staticmethod
    def _backoff(attempt: int) -> float:
        return min(90.0, (2 ** attempt) * 3 + random.uniform(0, 3))

    @staticmethod
    def _retry_delay_from_msg(msg: str) -> Optional[float]:
        m = re.search(r"retry(?:Delay| in)[\"'\s:]*([\d.]+)\s*s", msg, re.I)
        if m:
            try:
                return float(m.group(1)) + 2
            except ValueError:
                return None
        return None

    def _switch_model(self, msg: str) -> bool:
        suggested = re.search(r"use\s+models/([\w.\-]+)", msg)
        if suggested and suggested.group(1) not in self.models:
            self.models.insert(self.idx + 1, suggested.group(1))
            log(f"  에러 메시지가 추천한 모델 '{suggested.group(1)}'을 후보에 추가")
        if self.idx + 1 < len(self.models):
            self.idx += 1
            log(f"  모델 교체 → {self.model}")
            return True
        return False

    def generate(self, contents, system_instruction: str, schema, temperature: float):
        attempt = 0
        while attempt < MAX_API_RETRIES:
            if get_today_usage() >= DAILY_REQUEST_LIMIT:
                raise DailyQuotaExceeded(
                    f"오늘 요청 {get_today_usage()}회 = 설정 한도 {DAILY_REQUEST_LIMIT}회 도달")
            self._throttle()
            config = types.GenerateContentConfig(
                system_instruction=system_instruction,
                temperature=temperature,
                max_output_tokens=MAX_OUTPUT_TOKENS,
                response_mime_type="application/json",
                response_schema=schema,
                automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            )
            try:
                resp = self.client.models.generate_content(
                    model=self.model, contents=contents, config=config)
                add_usage()
                return resp
            except genai_errors.ClientError as e:
                code = getattr(e, "code", None)
                msg = str(e)
                low = msg.lower()
                if code == 429:
                    if "perday" in low.replace(" ", "") or "per day" in low or "daily" in low:
                        raise DailyQuotaExceeded("구글 쪽 일일 무료 할당량 소진 (태평양 시간 자정에 초기화)")
                    wait = self._retry_delay_from_msg(msg) or self._backoff(attempt)
                    log(f"  분당 요청 제한(429) → {wait:.0f}초 대기 후 재시도")
                    time.sleep(wait)
                    attempt += 1
                    continue
                add_usage()
                if code == 404 or "not found" in low or "no longer available" in low:
                    log(f"  모델 '{self.model}' 사용 불가: {msg[:160]}")
                    if self._switch_model(msg):
                        continue
                    raise FatalAPIError(
                        "쓸 수 있는 모델이 없음. --list-models 로 이름 확인 후 MODEL_CANDIDATES 수정")
                if code in (401, 403) or "api key not valid" in low or "api_key_invalid" in low:
                    raise FatalAPIError(f"API 키 문제(잘못됐거나 권한 없음): {msg[:200]}")
                if "location is not supported" in low or "user location" in low:
                    raise FatalAPIError("현재 지역에서 이 API를 쓸 수 없음")
                if code == 400 and ("schema" in low or "response_schema" in low):
                    raise FatalAPIError(f"응답 스키마 오류(코드 수정 필요): {msg[:300]}")
                raise FatalAPIError(f"요청 오류 {code}: {msg[:300]}")
            except genai_errors.ServerError as e:
                wait = self._backoff(attempt)
                log(f"  구글 서버 오류({getattr(e, 'code', '?')}) → {wait:.0f}초 후 재시도")
                time.sleep(wait)
                attempt += 1
            except genai_errors.APIError as e:
                wait = self._backoff(attempt)
                log(f"  API 오류({getattr(e, 'code', '?')}) → {wait:.0f}초 후 재시도")
                time.sleep(wait)
                attempt += 1
            except NETWORK_ERRORS as e:
                wait = self._backoff(attempt)
                log(f"  네트워크 오류({type(e).__name__}) → {wait:.0f}초 후 재시도")
                time.sleep(wait)
                attempt += 1
        raise FatalAPIError(f"재시도 {MAX_API_RETRIES}회 모두 실패")


def response_text(resp) -> str:
    try:
        return resp.text or ""
    except Exception:
        return ""


def finish_reason(resp) -> str:
    try:
        return str(resp.candidates[0].finish_reason or "")
    except Exception:
        return ""


def block_reason(resp) -> str:
    try:
        br = resp.prompt_feedback.block_reason
        return str(br) if br else ""
    except Exception:
        return ""


def token_usage(resp) -> dict:
    try:
        u = resp.usage_metadata
        return {"prompt": u.prompt_token_count or 0,
                "output": u.candidates_token_count or 0,
                "total": u.total_token_count or 0}
    except Exception:
        return {"prompt": 0, "output": 0, "total": 0}


def parse_model(resp, model_cls):
    """(객체 또는 None, 에러 설명)"""
    parsed = getattr(resp, "parsed", None)
    if isinstance(parsed, model_cls):
        return parsed, ""
    text = response_text(resp).strip()
    if not text:
        return None, "빈 응답"
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        return None, "JSON을 찾을 수 없음"
    try:
        return model_cls.model_validate(json.loads(text[start:end + 1])), ""
    except json.JSONDecodeError as e:
        return None, f"JSON 문법 오류: {e}"
    except ValidationError as e:
        return None, f"필드 구조 오류: {str(e)[:300]}"


# =====================================================================
# 입력 파일 로딩
# =====================================================================
@dataclass
class InputItem:
    path: Path
    content_type: str
    is_affiliate: bool
    affiliate_link: str
    topic_hint: str
    raw_data: str
    extra_instructions: str
    load_warnings: List[str] = field(default_factory=list)


def _to_bool(v) -> bool:
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("1", "true", "yes", "y", "예", "o", "on")


def load_input(path: Path) -> InputItem:
    warns: List[str] = []
    text = path.read_text(encoding="utf-8-sig")
    if path.suffix.lower() == ".json":
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            raise ValueError(f"JSON 문법 오류 ({e}). 쉼표·따옴표 확인")
        if not isinstance(data, dict):
            raise ValueError("JSON 최상위는 {...} 객체여야 함")
        raw = data.get("raw_data", "")
        if isinstance(raw, list):
            raw = "\n".join(str(x) for x in raw)
        meta = data
    else:
        # .txt: 맨 위에 @type=coupang / @affiliate=true / @link=... / @topic=... 헤더 가능
        meta, body = {}, []
        for line in text.splitlines():
            m = re.match(r"^@(\w+)\s*=\s*(.*)$", line.strip())
            if m and not body:
                meta[m.group(1).lower()] = m.group(2).strip()
            else:
                body.append(line)
        raw = "\n".join(body)
        meta = {
            "content_type": meta.get("type", "general"),
            "is_affiliate": meta.get("affiliate", DEFAULT_IS_AFFILIATE),
            "affiliate_link": meta.get("link", ""),
            "topic_hint": meta.get("topic", ""),
            "extra_instructions": meta.get("extra", ""),
        }

    raw = str(raw).strip()
    if not raw:
        raise ValueError("raw_data(원본 데이터)가 비어 있음")
    if len(raw) > MAX_RAW_CHARS:
        warns.append(f"원본이 {len(raw)}자라 앞 {MAX_RAW_CHARS}자만 사용")
        raw = raw[:MAX_RAW_CHARS]
    if len(raw) < 30:
        warns.append("원본 데이터가 30자 미만이라 글이 빈약하거나 재생성이 반복될 수 있음")

    ctype = str(meta.get("content_type", "general")).strip().lower()
    if ctype not in CONTENT_TYPES:
        warns.append(f"알 수 없는 content_type '{ctype}' → general로 처리")
        ctype = "general"

    link = str(meta.get("affiliate_link", "") or "").strip()
    if link and not re.match(r"^https?://", link):
        warns.append(f"링크 형식 이상('{link[:40]}') → 플레이스홀더로 대체")
        link = ""

    return InputItem(
        path=path,
        content_type=ctype,
        is_affiliate=_to_bool(meta.get("is_affiliate", DEFAULT_IS_AFFILIATE)),
        affiliate_link=link,
        topic_hint=str(meta.get("topic_hint", "") or "").strip(),
        raw_data=raw,
        extra_instructions=str(meta.get("extra_instructions", "") or "").strip(),
        load_warnings=warns,
    )


def build_user_prompt(item: InputItem) -> str:
    label, rules = CONTENT_TYPES[item.content_type]
    parts = [
        f"오늘 날짜: {today_korean()}",
        f"콘텐츠 유형: {label}",
        f"제휴 링크 글 여부: {'예' if item.is_affiliate else '아니오'}",
        "",
        "[이 유형 추가 규칙]",
        *[f"- {r}" for r in rules],
    ]
    if item.topic_hint:
        parts += ["", f"[주제 힌트] {item.topic_hint}"]
    if item.extra_instructions:
        parts += ["", f"[사용자 추가 요청] {item.extra_instructions}"]
    parts += [
        "", "[원본 데이터 시작]", item.raw_data, "[원본 데이터 끝]", "",
        "위 원본 데이터에 있는 사실만 근거로, 지정된 JSON 형식의 블로그 원고를 작성해.",
    ]
    return "\n".join(parts)


# =====================================================================
# 자동 정리(sanitize): 고칠 수 있는 건 코드로 바로 고침
# =====================================================================
_MD_RULES = [
    (re.compile(r"\*\*(.+?)\*\*", re.S), r"\1"),
    (re.compile(r"__(.+?)__", re.S), r"\1"),
    (re.compile(r"`+"), ""),
    (re.compile(r"^\s{0,3}#{1,6}\s*", re.M), ""),
    (re.compile(r"^\s*[-*+•]\s+", re.M), ""),
    (re.compile(r"^\s*>\s?", re.M), ""),
    (re.compile(r"^\s*-{3,}\s*$", re.M), ""),
]
_SENT_END = re.compile(r"[.!?…](?=\s|$|[\"”’)])")


def clean_text(s: str) -> str:
    s = s or ""
    for pat, rep in _MD_RULES:
        s = pat.sub(rep, s)
    s = s.replace(FTC_TEXT, "").replace(LINK_PLACEHOLDER, "")
    s = re.sub(r"https?://\S+", "", s)
    s = re.sub(r"[ \t]{2,}", " ", s)
    return s.strip()


def count_sentences(p: str) -> int:
    return max(1, len(_SENT_END.findall(p.strip())))


def split_paragraph(p: str, chunk: int = 3) -> List[str]:
    sents = [x.strip() for x in re.split(r"(?<=[.!?…])\s+", p.strip()) if x.strip()]
    return [" ".join(sents[i:i + chunk]) for i in range(0, len(sents), chunk)]


def sanitize_post(post: BlogPost) -> List[str]:
    fixes: List[str] = []
    before = post.model_dump_json()

    post.main_keyword = clean_text(post.main_keyword)
    post.sub_keywords = [clean_text(k) for k in post.sub_keywords if clean_text(k)]
    for t in post.title_candidates:
        t.title = clean_text(t.title).strip("\"'“”‘’[]")
        t.style, t.reason = clean_text(t.style), clean_text(t.reason)
    post.summary_lines = [clean_text(x) for x in post.summary_lines if clean_text(x)]
    for s in post.sections:
        s.heading = clean_text(s.heading)
        s.paragraphs = [clean_text(p) for p in s.paragraphs if clean_text(p)]
        s.bullets = [clean_text(b) for b in s.bullets if clean_text(b)]
        s.quote = clean_text(s.quote).strip("\"'“”")
        s.image_suggestion = clean_text(s.image_suggestion)
    for f in post.faqs:
        f.question = re.sub(r"^Q[.:]\s*", "", clean_text(f.question))
        f.answer = re.sub(r"^A[.:]\s*", "", clean_text(f.answer))
    post.faqs = [f for f in post.faqs if f.question and f.answer]
    post.cta_text = clean_text(post.cta_text)
    post.thumbnail_suggestion = clean_text(post.thumbnail_suggestion)

    if post.model_dump_json() != before:
        fixes.append("마크다운 기호/링크/공정위 문구 중복 등 자동 정리")

    # 긴 문단 쪼개기
    split_count = 0
    for s in post.sections:
        new_ps: List[str] = []
        for p in s.paragraphs:
            if count_sentences(p) > PARAGRAPH_MAX_SENTENCES:
                new_ps.extend(split_paragraph(p))
                split_count += 1
            else:
                new_ps.append(p)
        s.paragraphs = new_ps
    if split_count:
        fixes.append(f"{PARAGRAPH_MAX_SENTENCES}문장 넘는 문단 {split_count}개를 3문장 단위로 분할")

    # 이미지 설명 비어 있으면 채움
    for s in post.sections:
        if not s.image_suggestion:
            s.image_suggestion = f"'{s.heading}' 내용을 보여주는 이미지"
            fixes.append(f"'{s.heading}' 섹션 이미지 설명 자동 입력")

    # 태그 정리
    tags, seen = [], set()
    for t in post.tags:
        t = re.sub(r"\s+", "", t.lstrip("#"))
        t = re.sub(r"[^\w가-힣]", "", t)
        if t and t.lower() not in seen:
            seen.add(t.lower())
            tags.append(t)
    if len(tags) > TAG_MAX:
        fixes.append(f"태그 {len(tags)}개 → {TAG_MAX}개로 자름")
        tags = tags[:TAG_MAX]
    if tags != post.tags:
        post.tags = tags

    # 추천 제목 인덱스 범위 보정
    if post.title_candidates and not (0 <= post.recommended_title_index < len(post.title_candidates)):
        post.recommended_title_index = 0
        fixes.append("추천 제목 번호가 범위를 벗어나 0번으로 보정")
    return fixes


# =====================================================================
# 검수(validate): 코드로 못 고치는 건 에러로 → 재생성
# =====================================================================
@dataclass
class ValidationReport:
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    fixes: List[str] = field(default_factory=list)


def post_body_text(post: BlogPost) -> str:
    chunks = list(post.summary_lines)
    for s in post.sections:
        chunks.append(s.heading)
        chunks += s.paragraphs + s.bullets
        if s.quote:
            chunks.append(s.quote)
    for f in post.faqs:
        chunks += [f.question, f.answer]
    chunks.append(post.cta_text)
    return "\n".join(chunks)


def post_all_text(post: BlogPost) -> str:
    return "\n".join([t.title for t in post.title_candidates]) + "\n" + post_body_text(post)


_NUM = r"(?<![\d.])(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?"
RAW_NUM_RE = re.compile(_NUM)
OUT_NUM_RE = re.compile(_NUM + r"\s*(만|천)?\s*(원|%|퍼센트)?")


def _num(intpart: str, frac: Optional[str]) -> float:
    return round(float(intpart.replace(",", "") + ("." + frac if frac else "")), 2)


def allowed_numbers(raw: str, d: Optional[date] = None) -> set:
    d = d or date.today()
    vals = set()
    for m in RAW_NUM_RE.finditer(raw):
        v = _num(m.group(1), m.group(2))
        vals.add(v)
        tail = raw[m.end():m.end() + 3].lstrip()
        if tail.startswith("만"):
            vals.add(round(v * 10000, 2))
        elif tail.startswith("천"):
            vals.add(round(v * 1000, 2))
    prices = sorted(v for v in vals if v >= 100)
    if len(prices) <= 80:  # 차액·할인율 계산 허용
        for i, a in enumerate(prices):
            for b in prices[i + 1:]:
                hi, lo = max(a, b), min(a, b)
                vals.add(round(hi - lo, 2))
                pct = (hi - lo) / hi * 100
                vals.update({float(math.floor(pct)), float(math.ceil(pct)), float(round(pct))})
    vals.update({float(d.year), float(d.month), float(d.day)})
    vals.update(float(i) for i in range(0, 11))
    return vals


def check_numbers(text: str, raw: str) -> tuple:
    allowed = allowed_numbers(raw)
    errs, warns = [], []
    for m in OUT_NUM_RE.finditer(text):
        v = _num(m.group(1), m.group(2))
        mult = 10000 if m.group(3) == "만" else 1000 if m.group(3) == "천" else 1
        unit = m.group(4)
        full = round(v * mult, 2)
        if mult > 1:
            if full in allowed:          # '2만 원'은 20000으로만 판단
                continue
        elif v in allowed:
            continue
        after = text[m.end():m.end() + 1]
        before = text[max(0, m.start() - 3):m.start()]
        approx = after in ("대", "여", "쯤") or "약" in before
        token = m.group(0).strip()
        if unit and not approx:
            errs.append(f"원본에 없는 가격/비율 '{token}'")
        elif v > 10:
            warns.append(f"원본에 없는 숫자 '{token}' (맞는지 확인)")
    return sorted(set(errs)), sorted(set(warns))


def copied_spans(raw: str, out: str, min_len: int) -> List[str]:
    r, o = re.sub(r"\s+", "", raw), re.sub(r"\s+", "", out)
    spans, i = [], 0
    while i <= len(r) - min_len:
        if r[i:i + min_len] in o:
            j = i + min_len
            while j < len(r) and r[i:j + 1] in o:
                j += 1
            spans.append(r[i:j])
            i = j
        else:
            i += 1
    return spans


def validate_post(post: BlogPost, item: InputItem) -> ValidationReport:
    rep = ValidationReport()
    E, W = rep.errors.append, rep.warnings.append
    kw = post.main_keyword.strip()

    # 제목
    if len(post.title_candidates) != 3:
        E(f"제목 후보가 {len(post.title_candidates)}개 (정확히 3개 필요)")
    for t in post.title_candidates:
        if not t.title:
            E("빈 제목 후보가 있음")
        elif len(t.title) > TITLE_MAX_LEN:
            E(f"제목 '{t.title}' {len(t.title)}자 (최대 {TITLE_MAX_LEN}자)")
    if post.title_candidates:
        rec = post.title_candidates[post.recommended_title_index].title
        if kw and kw.replace(" ", "") not in rec.replace(" ", "")[:TITLE_KEYWORD_ZONE + 2]:
            W(f"추천 제목 앞 {TITLE_KEYWORD_ZONE}자 안에 메인 키워드 '{kw}' 없음")

    # 구조
    if not kw:
        E("main_keyword 비어 있음")
    if len(post.summary_lines) != SUMMARY_LINE_COUNT:
        E(f"3줄 요약이 {len(post.summary_lines)}줄 (정확히 {SUMMARY_LINE_COUNT}줄 필요)")
    for line in post.summary_lines:
        if len(line) > 80:
            W(f"요약 한 줄이 너무 김({len(line)}자): '{line[:30]}...'")
    if not (SECTION_MIN <= len(post.sections) <= SECTION_MAX):
        E(f"소제목 섹션 {len(post.sections)}개 ({SECTION_MIN}~{SECTION_MAX}개 필요)")
    for i, s in enumerate(post.sections, 1):
        if not s.heading:
            E(f"{i}번 섹션 소제목 비어 있음")
        if not s.paragraphs:
            E(f"{i}번 섹션 본문 문단 없음")
        for p in s.paragraphs:
            if count_sentences(p) > PARAGRAPH_MAX_SENTENCES:
                W(f"{i}번 섹션에 {PARAGRAPH_MAX_SENTENCES}문장 넘는 문단 있음")
    if len(post.tags) < TAG_MIN:
        E(f"태그 {len(post.tags)}개 (최소 {TAG_MIN}개)")
    if not post.cta_text:
        E("CTA 문구 비어 있음")

    body = post_body_text(post)
    alltext = post_all_text(post)
    blen = len(re.sub(r"\s", "", body))
    if blen < BODY_MIN_CHARS:
        W(f"본문 {blen}자 (공백 제외) — {BODY_MIN_CHARS}자 미만이면 검색 노출에 불리")
    elif blen > BODY_MAX_CHARS:
        W(f"본문 {blen}자 — 너무 길면 이탈률 증가")

    # 도입부 금지어 (요약 + 첫 문단)
    intro = " ".join(post.summary_lines[:3])
    if post.sections:
        intro += " " + " ".join(post.sections[0].paragraphs)[:300]
    for w in INTRO_BANNED:
        if w in intro:
            E(f"도입부 금지 표현 '{w}'")

    for w in AI_CLICHES:
        if w in alltext:
            E(f"AI 말투 '{w}'")
    for w in HEDGING_STRONG:
        if w in alltext:
            E(f"메타/면책 표현 '{w}'")
    for w in HEDGING_SOFT:
        if w in alltext:
            W(f"흐리는 표현 '{w}'")
    for w in OVERHYPE:
        if w in alltext:
            E(f"과장 광고 표현 '{w}' (표시광고법 리스크)")
    for pat in FAKE_EXPERIENCE_PATTERNS:
        m = re.search(pat, alltext)
        if m:
            E(f"허위 경험담 의심 '{m.group(0)}' (써본 척 금지)")

    # 숫자 검증
    n_err, n_warn = check_numbers(alltext, item.raw_data)
    rep.errors += n_err
    rep.warnings += n_warn

    # 원문 복사
    spans = copied_spans(item.raw_data, body, COPY_WARN_LEN)
    long_spans = [s for s in spans if len(s) >= COPY_ERROR_LEN]
    for s in long_spans[:3]:
        E(f"원문 {len(s)}자 그대로 복사: '{s[:30]}...'")
    short = [s for s in spans if len(s) < COPY_ERROR_LEN]
    if short:
        W(f"원문과 20자 이상 겹치는 구간 {len(short)}곳 (상품명이면 괜찮음): '{short[0][:25]}'")

    # 키워드
    if kw:
        cnt = body.replace(" ", "").count(kw.replace(" ", ""))
        if cnt > KEYWORD_MAX_REPEAT:
            W(f"메인 키워드 {cnt}회 반복 (키워드 스터핑 위험, {KEYWORD_MAX_REPEAT}회 이하 권장)")
        if cnt == 0:
            W("본문에 메인 키워드가 한 번도 없음")
        if not any(kw.replace(" ", "") in x.replace(" ", "") for x in post.summary_lines):
            W("3줄 요약에 메인 키워드 없음")
        if post.sections and post.sections[0].paragraphs and \
                kw.replace(" ", "") not in "".join(post.sections[0].paragraphs).replace(" ", ""):
            W("첫 섹션에 메인 키워드 없음")
    return rep


def build_feedback(rep: ValidationReport, extra: Optional[List[str]] = None) -> str:
    lines = ["방금 원고를 검수했더니 아래 문제가 있어. 전부 고친 전체 원고를 같은 JSON 형식으로 다시 써줘."]
    lines += [f"- {e}" for e in rep.errors]
    if extra:
        lines += [f"- {e}" for e in extra]
    lines += [
        "",
        "고칠 때 규칙 다시 강조:",
        "- 원본 데이터에 없는 숫자·스펙·경험은 지우거나 원본에 있는 사실로 바꿔.",
        "- 써본 척하는 1인칭 후기 대신 정보 비교·정리 시점으로.",
        "- 문제 없는 부분은 최대한 유지해.",
    ]
    return "\n".join(lines)


# =====================================================================
# 2차 팩트체크
# =====================================================================
def fact_check(client: GeminiClient, post: BlogPost, item: InputItem) -> tuple:
    """(문제 리스트, 경고 리스트)"""
    prompt = (f"[원본 데이터]\n{item.raw_data}\n\n[원고]\n{post_all_text(post)}")
    contents = [types.Content(role="user", parts=[types.Part.from_text(text=prompt)])]
    try:
        resp = client.generate(contents, FACT_CHECK_SYSTEM, FactCheckResult, 0.0)
    except (FatalAPIError,) as e:
        return [], [f"팩트체크 실패로 건너뜀: {e}"]
    fc, err = parse_model(resp, FactCheckResult)
    if fc is None:
        return [], [f"팩트체크 응답 해석 실패로 건너뜀: {err}"]
    issues = [f"근거 없는 주장: '{c.claim[:60]}' ({c.reason[:60]})" for c in fc.unsupported_claims[:8]]
    return issues, []


# =====================================================================
# 결과물 렌더링
# =====================================================================
def has_volatile_info(item: InputItem) -> bool:
    return item.content_type in VOLATILE_TYPES or bool(re.search(r"\d\s*(원|%)", item.raw_data))


def render_plain(post: BlogPost, item: InputItem) -> str:
    L: List[str] = []
    title = post.title_candidates[post.recommended_title_index].title if post.title_candidates else ""
    link = item.affiliate_link or LINK_PLACEHOLDER
    L += ["[제목]", title, "", "=" * 40, ""]
    if item.is_affiliate:
        L += [FTC_TEXT, ""]
    L += [f"[대표 이미지: {post.thumbnail_suggestion}]", ""]
    for s in post.summary_lines:
        L.append(f"✔ {s}")
    L.append("")
    for s in post.sections:
        L += [f"■ {s.heading}", "", f"[이미지 삽입: {s.image_suggestion}]", ""]
        for p in s.paragraphs:
            L += [p, ""]
        if s.bullets:
            L += [f"• {b}" for b in s.bullets] + [""]
        if s.quote:
            L += [f"“{s.quote}”", ""]
    if post.faqs:
        L += ["■ 자주 묻는 질문", ""]
        for f in post.faqs:
            L += [f"Q. {f.question}", f"A. {f.answer}", ""]
    L += [post.cta_text, f"👉 {link}", ""]
    if has_volatile_info(item):
        L += [f"※ 가격·일정 정보는 {today_korean()} 기준입니다.", ""]
    if item.is_affiliate:
        L += [FTC_TEXT, ""]
    L.append(" ".join(f"#{t}" for t in post.tags))
    return "\n".join(L).strip() + "\n"


def render_html(post: BlogPost, item: InputItem) -> str:
    e = html.escape
    title = post.title_candidates[post.recommended_title_index].title if post.title_candidates else ""
    link = item.affiliate_link
    ftc = f'<p class="ftc">{e(FTC_TEXT)}</p>' if item.is_affiliate else ""
    out = [f"<h1>{e(title)}</h1>", ftc,
           f'<p class="img">[대표 이미지: {e(post.thumbnail_suggestion)}]</p>',
           '<div class="summary">' + "".join(f"<p>✔ {e(s)}</p>" for s in post.summary_lines) + "</div>"]
    for s in post.sections:
        out.append(f"<h2>{e(s.heading)}</h2>")
        out.append(f'<p class="img">[이미지 삽입: {e(s.image_suggestion)}]</p>')
        out += [f"<p>{e(p)}</p>" for p in s.paragraphs]
        if s.bullets:
            out.append("<ul>" + "".join(f"<li>{e(b)}</li>" for b in s.bullets) + "</ul>")
        if s.quote:
            out.append(f"<blockquote>{e(s.quote)}</blockquote>")
    if post.faqs:
        out.append("<h2>자주 묻는 질문</h2>")
        for f in post.faqs:
            out.append(f"<p><b>Q. {e(f.question)}</b><br>A. {e(f.answer)}</p>")
    out.append(f'<p class="cta">{e(post.cta_text)}</p>')
    out.append(f'<p class="cta"><a href="{e(link)}">👉 {e(link)}</a></p>' if link
               else f'<p class="cta">👉 {e(LINK_PLACEHOLDER)}</p>')
    if has_volatile_info(item):
        out.append(f'<p class="note">※ 가격·일정 정보는 {e(today_korean())} 기준입니다.</p>')
    out.append(ftc)
    out.append('<p class="tags">' + " ".join(f"#{e(t)}" for t in post.tags) + "</p>")
    body = "\n".join(x for x in out if x)
    return f"""<!DOCTYPE html>
<html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{e(title)}</title>
<style>
body{{max-width:680px;margin:32px auto;padding:0 16px;font-family:'Noto Sans KR','Malgun Gothic',sans-serif;line-height:1.8;color:#222}}
h1{{font-size:24px}} h2{{font-size:19px;margin-top:36px;border-left:4px solid #03c75a;padding-left:10px}}
.ftc{{background:#f3f3f3;padding:12px;font-size:14px;color:#555}}
.summary{{background:#f5fbf7;padding:12px 16px;border-radius:8px}}
.img{{color:#999;font-size:13px;border:1px dashed #ccc;padding:20px;text-align:center}}
blockquote{{font-style:italic;text-align:center;color:#444;margin:24px 0}}
.cta{{font-weight:bold}} .note{{font-size:13px;color:#777}} .tags{{color:#03c75a}}
</style></head><body>
{body}
</body></html>
"""


def render_report(item: InputItem, attempts: list, best_idx: int, status: str, models_used: list) -> str:
    L = [f"입력 파일: {item.path.name}",
         f"유형: {item.content_type} / 제휴: {item.is_affiliate}",
         f"최종 상태: {status}",
         f"사용 모델: {', '.join(dict.fromkeys(models_used))}",
         f"생성 시도: {len(attempts)}회 (채택: {best_idx + 1}번째)", ""]
    if item.load_warnings:
        L += ["[입력 경고]"] + [f"  - {w}" for w in item.load_warnings] + [""]
    for i, a in enumerate(attempts, 1):
        L.append(f"── {i}번째 시도 ── 토큰 {a.get('tokens', {})}")
        if a.get("parse_error"):
            L.append(f"  응답 해석 실패: {a['parse_error']}")
        for k, label in (("errors", "에러"), ("warnings", "경고"), ("fixes", "자동수정")):
            for x in a.get(k, []):
                L.append(f"  [{label}] {x}")
        L.append("")
    best = attempts[best_idx] if attempts else {}
    post = best.get("post")
    if post:
        L.append("[제목 후보]")
        for i, t in enumerate(post.title_candidates):
            mark = "★" if i == post.recommended_title_index else " "
            L.append(f" {mark} ({len(t.title)}자/{t.style}) {t.title}  — {t.reason}")
        L += ["", f"메인 키워드: {post.main_keyword}", f"연관 키워드: {', '.join(post.sub_keywords)}"]
    return "\n".join(L) + "\n"


# =====================================================================
# 입력 1개 처리
# =====================================================================
def process_input(path: Path, client: GeminiClient, system_prompt: str, use_fact_check: bool) -> str:
    item = load_input(path)
    for w in item.load_warnings:
        log(f"  [입력 경고] {w}")
    user_prompt = build_user_prompt(item)
    base = types.Content(role="user", parts=[types.Part.from_text(text=user_prompt)])
    contents = [base]
    attempts: list = []
    models_used: list = []

    for n in range(1, MAX_GENERATION_ATTEMPTS + 1):
        log(f"  {n}/{MAX_GENERATION_ATTEMPTS}차 생성 중... (모델: {client.model})")
        resp = client.generate(contents, system_prompt, BlogPost, TEMPERATURE)
        models_used.append(client.model)
        rec = {"tokens": token_usage(resp), "errors": [], "warnings": [], "fixes": []}

        br, fr = block_reason(resp), finish_reason(resp)
        post, perr = parse_model(resp, BlogPost)
        if post is None:
            hint = []
            if br:
                hint.append(f"요청이 차단됨({br}). 자극적 표현 없이 정보 위주로 작성해.")
            if "MAX_TOKENS" in fr:
                hint.append("응답이 너무 길어서 잘렸어. 문단을 줄여서 더 간결하게 써.")
            if "RECITATION" in fr:
                hint.append("원문 표현을 그대로 가져와서 차단됐어. 문장을 완전히 새로 써.")
            if "SAFETY" in fr:
                hint.append("안전 필터에 걸렸어. 중립적인 정보 전달 톤으로 써.")
            rec["parse_error"] = f"{perr} {('/ ' + fr) if fr else ''}".strip()
            attempts.append(rec)
            log(f"  응답 해석 실패: {rec['parse_error']}")
            contents = [base, types.Content(role="user", parts=[types.Part.from_text(
                text="직전 응답이 올바른 JSON이 아니었어. " + " ".join(hint) +
                     " 지정된 JSON 스키마에 정확히 맞춰 전체 원고를 다시 작성해.")])]
            continue

        rec["fixes"] = sanitize_post(post)
        rep = validate_post(post, item)
        if not rep.errors and use_fact_check:
            log("  2차 팩트체크 중...")
            issues, fc_warn = fact_check(client, post, item)
            rep.errors += issues
            rep.warnings += fc_warn
        rec["errors"], rec["warnings"], rec["post"] = rep.errors, rep.warnings, post
        attempts.append(rec)

        log(f"  → 에러 {len(rep.errors)}개 / 경고 {len(rep.warnings)}개 / 자동수정 {len(rec['fixes'])}개")
        for e_ in rep.errors[:6]:
            log(f"     ✗ {e_}")
        if not rep.errors:
            break
        contents = [base,
                    types.Content(role="model", parts=[types.Part.from_text(text=post.model_dump_json())]),
                    types.Content(role="user", parts=[types.Part.from_text(text=build_feedback(rep))])]

    valid = [(i, a) for i, a in enumerate(attempts) if a.get("post") is not None]
    if not valid:
        raise RuntimeError("모든 시도에서 JSON 응답 해석 실패")
    best_idx, best = min(valid, key=lambda x: (len(x[1]["errors"]), len(x[1]["warnings"])))
    status = "PASS" if not best["errors"] else "REVIEW"
    post: BlogPost = best["post"]

    title = post.title_candidates[post.recommended_title_index].title if post.title_candidates else path.stem
    out_dir = OUTPUT_DIR / f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{status}_{safe_filename(title)}"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "post.txt").write_text(render_plain(post, item), encoding="utf-8")
    (out_dir / "post.html").write_text(render_html(post, item), encoding="utf-8")
    (out_dir / "post.json").write_text(post.model_dump_json(indent=2), encoding="utf-8")
    (out_dir / "report.txt").write_text(
        render_report(item, attempts, best_idx, status, models_used), encoding="utf-8")
    meta = {
        "status": status,  # 나중에 발행 자동화는 PASS만 발행하도록 이 값을 봄
        "title": title,
        "main_keyword": post.main_keyword,
        "tags": post.tags,
        "is_affiliate": item.is_affiliate,
        "affiliate_link": item.affiliate_link,
        "content_type": item.content_type,
        "source_file": path.name,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "models": models_used,
        "attempts": len(attempts),
        "remaining_errors": best["errors"],
        "published": False,
    }
    (out_dir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    log(f"  저장 완료 [{status}] → {out_dir.name}")
    return status


def move_file(src: Path, dst_dir: Path) -> None:
    dst = dst_dir / src.name
    if dst.exists():
        dst = dst_dir / f"{src.stem}_{datetime.now().strftime('%H%M%S')}{src.suffix}"
    try:
        shutil.move(str(src), str(dst))
    except Exception as e:
        log(f"  파일 이동 실패({e}) — 다음 실행 때 다시 처리될 수 있음")


# =====================================================================
# 부가 기능: 모델 목록 / 드라이런 / 셀프테스트
# =====================================================================
def list_models(api_key: str) -> None:
    client = genai.Client(api_key=api_key)
    print("\n내 키로 쓸 수 있는 텍스트 생성 모델:")
    try:
        for m in client.models.list():
            actions = getattr(m, "supported_actions", None) or []
            if actions and "generateContent" not in actions:
                continue
            print(f"  {m.name.replace('models/', '')}")
    except Exception as e:
        print(f"  목록 조회 실패: {e}")
    print("\n쓰고 싶은 이름을 blog_generator.py 의 MODEL_CANDIDATES 에 넣으면 돼요.\n")


def dry_run(files: List[Path]) -> None:
    for f in files:
        print(f"\n===== {f.name} =====")
        try:
            item = load_input(f)
            for w in item.load_warnings:
                print(f"[입력 경고] {w}")
            print(build_user_prompt(item))
        except Exception as e:
            print(f"[입력 오류] {e}")


def run_selftest() -> None:
    raw = ("쿠팡 상품: VELMENT 냉장고 틈새 수납장. 옵션 12cm 4단 / 15cm 3단. "
           "판매가 13,800원(12cm), 18,200원(15cm). 하단 바퀴 4개.")
    item = InputItem(Path("selftest.json"), "coupang", True, "", "", raw, "")

    def mk(paragraph_extra: str, title: str = "냉장고 틈새 수납장 12cm·15cm 비교") -> BlogPost:
        return BlogPost(
            main_keyword="냉장고 틈새 수납장",
            sub_keywords=["틈새 수납장", "슬림 수납장"],
            title_candidates=[TitleCandidate(title=title, style="수치형", reason="숫자"),
                              TitleCandidate(title="틈새 수납장 고르는 법", style="호기심형", reason="궁금증"),
                              TitleCandidate(title="냉장고 옆 빈 틈 활용법", style="이득손해형", reason="이득")],
            recommended_title_index=0,
            summary_lines=["냉장고 틈새 수납장은 12cm와 15cm 두 옵션이에요.",
                           "12cm는 13,800원, 15cm는 18,200원입니다.",
                           "틈 너비를 먼저 재고 옵션을 고르면 됩니다."],
            sections=[
                Section(heading="냉장고 옆 빈 틈", paragraphs=[
                    "냉장고 틈새 수납장은 좁은 틈을 수납공간으로 바꾸는 제품이에요. " + paragraph_extra],
                    bullets=[], quote="", image_suggestion="냉장고 옆 틈 사진"),
                Section(heading="**옵션 비교**", paragraphs=["12cm는 4단, 15cm는 3단 구성입니다. 하단 바퀴가 4개 달려 있어요."],
                        bullets=["12cm 4단", "15cm 3단"], quote="", image_suggestion=""),
                Section(heading="가격", paragraphs=["두 옵션 차이는 4,400원이고 약 24% 차이예요."],
                        bullets=[], quote="틈부터 재세요", image_suggestion="가격표"),
            ],
            faqs=[], cta_text="옵션별 가격은 아래에서 볼 수 있어요.",
            tags=["#냉장고 틈새수납장", "틈새수납장", "주방수납", "슬림수납장", "수납정리", "틈새수납장"],
            thumbnail_suggestion="냉장고 옆 틈 + 큰 글씨")

    ok = True
    clean = mk("")
    fixes = sanitize_post(clean)
    rep = validate_post(clean, item)
    print("[깨끗한 원고] 자동수정:", fixes)
    print("  에러:", rep.errors)
    print("  경고:", rep.warnings)
    if rep.errors:
        ok = False

    bad = mk("저는 15cm 샀는데 써보니 삶의 질 수직 상승! 치킨 한 마리 2만 원보다 싸요. "
             "오늘은 알아보겠습니다. 할인율 35%에 확인되지 않은 정보도 있어요.",
             title="냉장고 틈새 수납장 내돈내산 12cm vs 15cm 솔직 비교 후기 총정리")
    sanitize_post(bad)
    rep2 = validate_post(bad, item)
    print("\n[문제 원고] 에러:")
    for e_ in rep2.errors:
        print("  ✗", e_)
    must_catch = ["허위 경험담", "과장 광고", "2만", "35%", "AI 말투", "메타/면책", "제목", "도입부"]
    missed = [k for k in must_catch if not any(k in e_ for e_ in rep2.errors)]
    if missed:
        ok = False
        print("  !! 못 잡은 항목:", missed)

    txt = render_plain(clean, item)
    assert FTC_TEXT in txt and LINK_PLACEHOLDER in txt and "**" not in txt
    render_html(clean, item)
    print("\n[렌더링 미리보기 앞부분]\n" + "\n".join(txt.splitlines()[:14]))
    print("\n셀프테스트 결과:", "통과 ✅" if ok else "실패 ❌")


# =====================================================================
# 메인
# =====================================================================
def main() -> None:
    global _LOG_FILE
    ap = argparse.ArgumentParser(description="네이버 블로그 원고 자동 생성기 (Gemini)")
    ap.add_argument("--file", help="특정 입력 파일만 처리")
    ap.add_argument("--list-models", action="store_true", help="사용 가능한 모델 이름 출력")
    ap.add_argument("--dry-run", action="store_true", help="API 호출 없이 입력/프롬프트만 점검")
    ap.add_argument("--no-factcheck", action="store_true", help="2차 팩트체크 끄기")
    ap.add_argument("--keep-input", action="store_true", help="처리한 입력 파일을 done/으로 옮기지 않음")
    ap.add_argument("--selftest", action="store_true", help="API 없이 검수 로직 테스트")
    args = ap.parse_args()

    if args.selftest:
        run_selftest()
        return

    ensure_dirs()
    _LOG_FILE = LOG_DIR / f"run_{date.today().strftime('%Y%m%d')}.log"

    if args.file:
        p = Path(args.file)
        if not p.is_absolute() and not p.exists():
            p = INPUT_DIR / args.file
        if not p.exists():
            print(f"[파일 없음] {args.file}")
            sys.exit(1)
        files = [p]
    else:
        files = sorted([*INPUT_DIR.glob("*.json"), *INPUT_DIR.glob("*.txt")])

    if args.dry_run:
        if not files:
            print(f"{INPUT_DIR} 에 처리할 파일이 없어요.")
        dry_run(files)
        return

    if not SYSTEM_PROMPT_FILE.exists():
        print(f"[없음] {SYSTEM_PROMPT_FILE} — system_prompt.txt 를 같은 폴더에 두세요.")
        sys.exit(1)
    system_prompt = SYSTEM_PROMPT_FILE.read_text(encoding="utf-8-sig")

    api_key = load_api_key()
    if args.list_models:
        list_models(api_key)
        return

    if not files:
        print(f"\n{INPUT_DIR} 에 처리할 .json/.txt 파일이 없어요. (예시: inputs/sample_coupang.json)\n")
        return

    use_fc = ENABLE_FACT_CHECK and not args.no_factcheck
    log(f"시작: 파일 {len(files)}개 / 오늘 사용량 {get_today_usage()}/{DAILY_REQUEST_LIMIT} / 팩트체크 {'ON' if use_fc else 'OFF'}")
    client = GeminiClient(api_key, MODEL_CANDIDATES)
    stats = {"PASS": 0, "REVIEW": 0, "FAIL": 0}

    for i, f in enumerate(files, 1):
        log(f"[{i}/{len(files)}] {f.name}")
        try:
            status = process_input(f, client, system_prompt, use_fc)
            stats[status] += 1
            if not args.keep_input:
                move_file(f, DONE_DIR)
        except DailyQuotaExceeded as e:
            log(f"■ 중단: {e}. 남은 파일은 inputs/에 그대로 있으니 내일 다시 실행하면 이어서 처리돼요.")
            break
        except FatalAPIError as e:
            log(f"■ 중단(설정 문제): {e}")
            break
        except ValueError as e:
            stats["FAIL"] += 1
            log(f"  입력 파일 문제: {e} → inputs/failed/ 로 이동")
            move_file(f, FAILED_DIR)
        except KeyboardInterrupt:
            log("■ 사용자가 중단함 (Ctrl+C)")
            break
        except Exception as e:
            stats["FAIL"] += 1
            log(f"  예상 못한 오류: {e}")
            if _LOG_FILE:
                with open(_LOG_FILE, "a", encoding="utf-8") as lf:
                    lf.write(traceback.format_exc() + "\n")
            move_file(f, FAILED_DIR)

    log(f"끝: 통과 {stats['PASS']} / 검토필요 {stats['REVIEW']} / 실패 {stats['FAIL']} "
        f"/ 오늘 사용량 {get_today_usage()}/{DAILY_REQUEST_LIMIT}")


if __name__ == "__main__":
    main()
