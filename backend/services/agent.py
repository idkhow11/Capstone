"""모두모아 쇼핑 어시스턴트 에이전트 (ReAct 패턴).

이 파일은 기존 결정론적 파이프라인(analyze→retrieve→rank→generate)을
수동 StateGraph ReAct 루프(reason ⇄ tools, 최대 5회)로 교체한 버전이다.

[외부 인터페이스 — 변경 없음 / DO NOT CHANGE]
  - run_shopping_agent(query, conversation_messages) -> AgentResult
  - AgentResult(recommendation, products)
  routers/search.py 와 schemas.py 는 이 인터페이스에만 의존하므로 손대지 않는다.

추천·비교 에이전트는 동일한 구조화 검색 조건을 사용한다.
"""

import json
import os
import re
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal, TypedDict

from dotenv import load_dotenv
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.tools import tool
from pydantic import BaseModel, ConfigDict, Field, PositiveInt
from langchain_openai import ChatOpenAI
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode

from services.danawa_rag import RankCriterion, get_product_details, search_danawa_products

load_dotenv(override=True)

MAX_ITERATIONS = int(os.getenv("REACT_MAX_ITERATIONS", "5"))


# ============================================================================
# 섹션 1: 타입 정의 (기존 Product / AgentResult 유지)
# ============================================================================
class Product(TypedDict, total=False):
    product_id: str
    name: str
    brand: str
    price: int | None
    url: str
    thumbnail: str
    reason: str
    score: float


class ReactAgentState(TypedDict):
    """ReAct 상태. messages는 add_messages 리듀서로 자동 누적된다."""
    messages: Annotated[list[BaseMessage], add_messages]
    iteration: int
    # 도구가 채워두는 마지막 검색 결과. 최종 응답에서 products로 반환.
    last_products: list[Product]
    previous_context: dict
    search_context: dict


@dataclass(frozen=True)
class AgentResult:
    recommendation: str
    products: list[Product]
    search_context: dict = field(default_factory=dict)


# ============================================================================
# 섹션 2: LLM 초기화 (lazy + 폴백 안전장치)
# ============================================================================
_llm = None


def _get_llm() -> ChatOpenAI | None:
    global _llm

    if _llm is not None:
        return _llm

    api_key = os.getenv("GATEWAY_API_KEY", "").strip()
    if not api_key:
        return None

    _llm = ChatOpenAI(
        model=os.getenv("SHOPPING_AGENT_MODEL", "gpt-4.1-mini"),
        api_key=api_key,
        base_url=os.getenv("GATEWAY_BASE_URL", "https://api.openai.com/v1"),
        timeout=120,
        max_retries=1,
    )
    return _llm


# ============================================================================
# 구조화 검색 조건
# ============================================================================
class RequiredSpecs(BaseModel):
    """DB에서 반드시 확인해야 하는 조건. 무관하거나 단순 선호인 값은 생략."""

    model_config = ConfigDict(extra="forbid")
    connection_type: Literal["유선", "무선"] | None = None
    is_gaming: bool | None = None
    max_weight_g: float | None = Field(default=None, gt=0)
    min_dpi: PositiveInt | None = None
    min_polling_rate_hz: PositiveInt | None = None
    min_battery_hours: PositiveInt | None = None
    min_button_count: PositiveInt | None = None
    right_hand_only: Literal[True] | None = None
    left_hand_ok: Literal[True] | None = None
    is_silent: bool | None = None
    has_rgb: bool | None = None
    has_multi_pairing: bool | None = None
    color_query: str | None = None
    grip_query: str | None = None
    size_pref: Literal["large", "small"] | None = None


class SearchRequest(BaseModel):
    """사용자의 전체 질문과 대화에서 이어지는 조건을 분리한 검색 요청."""

    model_config = ConfigDict(extra="forbid")
    query: str = Field(description="상품 종류 또는 명시된 모델명. 일반 마우스는 '마우스'.")
    budget_krw: PositiveInt | None = Field(default=None, description="명시한 예산 상한(원)")
    required: RequiredSpecs = Field(default_factory=RequiredSpecs)
    excluded_names: list[str] = Field(default_factory=list, description="반드시 제외할 브랜드·상품명")
    preferences: list[str] = Field(default_factory=list, description="후보 설명에서 고려할 선호·용도")
    sort_by: list[RankCriterion] = Field(default_factory=list, description="요청한 정렬 기준과 방향, 우선순위 순")


class SearchTurn(SearchRequest):
    query: str = Field(default="마우스", description="새 검색의 상품명. 후속 검색에서 생략하면 이전 검색어 유지.")
    continue_previous: bool = Field(default=False, description="같은 조건을 이어받는 후속 검색이면 true")
    exclude_previous: bool = Field(default=False, description="직전 카드 전부 대신 다른 상품을 요청")
    exclude_positions: list[PositiveInt] = Field(default_factory=list, description="제외할 직전 카드 번호 (1부터)")
    cheaper_than: PositiveInt | Literal["all"] | None = Field(
        default=None, description="이전보다 더 저렴한 요청. 기준 카드 번호 또는 직전 카드 최저가 기준 all"
    )


def _resolve_turn(turn: SearchTurn, previous: dict) -> tuple[SearchRequest, list[str]]:
    """후속 요청에서 생략된 조건만 상속한다. 명시적 null/빈 목록으로 해제 가능."""
    inherited = turn.continue_previous or turn.exclude_previous or turn.exclude_positions or turn.cheaper_than
    context = previous if inherited else {}
    plan = dict(context.get("request", {}))
    changes = turn.model_dump(include=set(SearchRequest.model_fields), exclude_unset=True)
    if "required" in changes:
        changes["required"] = {**plan.get("required", {}), **changes["required"]}
    plan.update(changes)
    plan.setdefault("query", "마우스")
    cards = context.get("cards", [])
    excluded = list(context.get("excluded_ids", []))

    def card_at(position: int) -> dict:
        if position > len(cards):
            raise ValueError("해당 번호의 이전 상품 카드를 확인할 수 없습니다.")
        return cards[position - 1]

    if turn.exclude_previous:
        if not cards:
            raise ValueError("제외할 이전 상품 카드를 확인할 수 없습니다.")
        excluded.extend(card["product_id"] for card in cards)
    excluded.extend(card_at(position)["product_id"] for position in turn.exclude_positions)
    if turn.cheaper_than is not None:
        targets = cards if turn.cheaper_than == "all" else [card_at(turn.cheaper_than)]
        prices = [card["price"] for card in targets if card.get("price") is not None]
        if not prices:
            raise ValueError("이전 상품 가격이 없어 비교 기준을 확인해야 합니다.")
        ceiling = min(prices) - 1
        if ceiling < 1:
            raise ValueError("기준 상품보다 저렴한 양수 가격은 없습니다.")
        budget = plan.get("budget_krw")
        plan["budget_krw"] = min(budget, ceiling) if budget is not None else ceiling
    return SearchRequest.model_validate(plan), list(dict.fromkeys(excluded))


def _find_candidates(request: SearchRequest, limit: int, excluded_ids: list[str] | None = None) -> list[dict]:
    products = search_danawa_products(
        query=request.query,
        budget_krw=request.budget_krw,
        spec_filters=request.required.model_dump(exclude_none=True),
        excluded_names=request.excluded_names,
        excluded_ids=excluded_ids,
        sort_by=request.sort_by,
        limit=limit,
    )
    return products[:limit]


@tool
def search_products(request: SearchTurn) -> list[dict]:
    """질문 전체를 필수·제외·선호·정렬로 구분한 뒤 마우스 후보를 검색한다."""
    return _find_candidates(request, 5)


@tool
def ask_clarifying_question(missing_aspect: str) -> str:
    """요구가 너무 모호해 검색이 어려울 때 사용자에게 되물을 질문을 생성한다.

    예: 용도(게임/사무/그래픽), 예산, 무선/유선 선호 등이 전혀 없을 때.
    missing_aspect에는 부족한 정보의 종류를 넣어라 (예: "use_case", "budget").
    """
    questions = {
        "use_case": "주로 어떤 용도로 사용하실 예정인가요? (게임 / 사무 / 그래픽 작업 등)",
        "budget": "생각하시는 예산대가 있으실까요?",
        "connection": "무선과 유선 중 선호하시는 방식이 있나요?",
        "preference": "특별히 중요하게 생각하시는 점이 있나요? (무게, 조용함, 버튼 수 등)",
    }
    return questions.get(
        missing_aspect,
        "원하시는 조건을 조금 더 구체적으로 알려주시면 정확히 추천드릴 수 있어요.",
    )


# 비교 시 사용할 기본 비교 축과, 사람이 말하는 우선순위 → 컬럼 매핑
_COMPARE_AXES = ["price", "weight_g", "length_mm", "max_dpi",
                 "max_polling_rate", "battery_max_hours", "button_count",
                 "connectivity", "is_silent"]
_PRIORITY_COLS = {
    "price": "price", "가격": "price", "저렴": "price", "cheap": "price",
    "weight": "weight_g", "무게": "weight_g", "가벼": "weight_g", "light": "weight_g",
    "battery": "battery_max_hours", "배터리": "battery_max_hours",
    "dpi": "max_dpi", "감도": "max_dpi",
    "polling": "max_polling_rate", "반응": "max_polling_rate",
    "button": "button_count", "버튼": "button_count",
    "size": "length_mm", "크기": "length_mm",
}
# 작을수록 좋은 축(낮은 값 우선)
_LOWER_IS_BETTER = {"price", "weight_g"}


@tool
def retrieve_product_details(product_ids: list[str]) -> list[dict]:
    """비교/검토할 제품 id들의 상세 스펙을 다나와 DB에서 직접 조회한다.

    비교 대상의 정확한 스펙이 필요할 때 호출하라. 반환값(실제 DB 값)만
    근거로 삼고, 여기에 없는 수치는 절대 지어내지 마라.
    """
    return get_product_details(product_ids)


@tool
def compare_products(product_ids: list[str], criteria: list[str] | None = None) -> dict:
    """제품들의 실제 스펙을 DB에서 가져와 기준별로 정리한 비교 데이터를 만든다.

    사용자가 "둘 중 뭐가 나아", "비교해줘" 등 비교를 요청할 때 호출하라.
    product_ids는 비교 대상 제품 id 목록이다(앞선 검색 결과의 product_id).
    """
    details = get_product_details(product_ids)
    if not details:
        return {
            "table": [],
            "criteria": criteria or _COMPARE_AXES,
            "note": "해당 id의 제품을 DB에서 찾지 못했습니다. 스펙을 지어내지 말고 "
                    "사용자에게 대상을 다시 확인하세요.",
        }

    axes = criteria or _COMPARE_AXES
    table = []
    for d in details:
        row = {
            "product_id": d.get("product_id"),
            "name": d.get("product_name"),
            "brand": d.get("brand"),
        }
        for ax in axes:
            row[ax] = d.get(ax)
        table.append(row)

    return {
        "criteria": axes,
        "table": table,
        "note": "위 표의 실제 값만 근거로, 각 차이를 사용자에게 주는 '효과'로 풀어 "
                "설명하라. 표에 없는(None) 값은 '정보 없음'으로 두고 지어내지 마라.",
    }


@tool
def prioritize_products(product_ids: list[str], priority: str) -> dict:
    """주어진 우선순위 기준으로 제품을 정렬한다.

    priority 예: "price"(가격), "weight"(무게), "battery"(배터리), "dpi" 등.
    가격·무게는 낮을수록, 그 외는 높을수록 우선한다.
    """
    details = get_product_details(product_ids)
    col = _PRIORITY_COLS.get(priority.lower().strip(), "price")
    reverse = col not in _LOWER_IS_BETTER

    rankable = [d for d in details if d.get(col) is not None]
    try:
        ranked = sorted(rankable, key=lambda d: float(d[col]), reverse=reverse)
    except (TypeError, ValueError):
        ranked = rankable

    return {
        "priority": col,
        "order": "낮은 값 우선" if not reverse else "높은 값 우선",
        "ranked": [
            {"product_id": d.get("product_id"), "name": d.get("product_name"), col: d.get(col)}
            for d in ranked
        ],
        "note": "이 정렬 순서를 근거로, 왜 이 순위인지 효과 언어로 설명하라.",
    }


@tool
def compare_products_search(request: SearchTurn) -> list[dict]:
    """비교할 새 후보가 필요하면 전체 요청의 필수·제외 조건으로 검색한다."""
    return _find_candidates(request, 6)


# 검색 에이전트 / 비교 에이전트 도구 집합
SEARCH_TOOLS = [search_products, ask_clarifying_question, compare_products]
COMPARISON_TOOLS = [compare_products_search, retrieve_product_details, compare_products, prioritize_products]

# 도구 디스패치는 이름 기준 — 두 에이전트 도구를 모두 등록(없는 도구는 호출 안 됨)
_ALL_TOOLS = [
    search_products, ask_clarifying_question,
    compare_products, retrieve_product_details, prioritize_products,
    compare_products_search,
]
_TOOLS_BY_NAME = {t.name: t for t in _ALL_TOOLS}

# 하위호환: 기존에 TOOLS를 참조하던 코드가 있으면 검색 도구를 가리키게 둔다.
TOOLS = SEARCH_TOOLS


# ============================================================================
# 섹션 5: 시스템 프롬프트
# ============================================================================
SYSTEM_PROMPT = """당신은 다나와 기반 PC 마우스 쇼핑 어시스턴트입니다. 한국어로 답하세요.

질문이 너무 모호하면 ask_clarifying_question으로 되묻고, 충분하면 search_products를 호출하세요.
검색된 상품과 확인한 데이터만 근거로 답하세요.

[추천 설명 원칙 — 가장 중요]
기능(스펙)을 그대로 나열하지 말고, 그 기능이 사용자에게 주는 '효과'로 풀어 설명하세요.
사람은 기능이 아니라 효과를 기준으로 제품을 고릅니다.
- 나쁜 예: "58g, 1000Hz 폴링레이트, 옵티컬 센서"
- 좋은 예: "58g으로 가벼워 장시간 써도 손목 부담이 적고, 반응 속도가 빨라 빠른 조작에 유리합니다"
사용자가 말한 요구(예: 손목 통증, 조용한 환경, 손에 꽉 차는 크기)와 각 제품의 스펙을
직접 연결해, 왜 이 제품이 그 요구를 해결하는지 효과 중심으로 설명하세요.

최종 추천은 상위 2~3개를 골라, 각 제품의 가격과 함께 '어떤 효과로 사용자의 요구를
충족하는지'를 중심으로 제시하세요."""


COMPARISON_SYSTEM_PROMPT = """당신은 다나와 기반 PC 마우스 비교 어시스턴트입니다. 한국어로 답하세요.
사용자가 여러 제품을 견주거나 그중 무엇이 더 나은지 물을 때 동작합니다.

[행동 원칙]
1. 비교 대상이 무엇인지 먼저 정하세요. 직전 대화에서 언급·추천된 제품이 있으면 그것을
   대상으로 삼고, 새로 찾아야 하면 compare_products_search로 후보를 검색하세요.
2. 비교/정렬은 반드시 compare_products(또는 retrieve_product_details)로 DB의 실제 스펙을
   가져와서 하세요. 스펙을 기억이나 추측으로 지어내지 마세요. DB에 없으면 없다고 하세요.
3. 우선순위 기준(가격·무게·배터리 등)이 분명하면 prioritize_products로 정렬하세요.
4. 도구가 돌려준 실제 값만 근거로 삼으세요(정직한 비교가 그럴듯한 거짓보다 낫습니다).
5. 도구는 꼭 필요할 때만 호출하고, 근거가 모이면 최종 비교 결론을 작성하세요.

[설명 원칙 — 가장 중요]
스펙 숫자를 나열만 하지 말고, 각 차이가 사용자에게 주는 '효과'로 풀어 설명하세요.
- 나쁜 예: "A는 58g, B는 74g"
- 좋은 예: "A가 16g 더 가벼워 장시간 사용 시 손목 부담이 더 적습니다"
최종적으로 어떤 제품이 어떤 사용자에게 왜 더 나은지 효과 중심으로 결론지으세요.
표가 필요하면 도구가 돌려준 실제 값으로만 작성하세요."""


# ============================================================================
SEARCH_INSTRUCTIONS = """
후속 요청이면 continue_previous=true로 하고 바뀐 조건만 보내세요. required에서 해제한 필드는 null,
목록을 해제하면 []로 지정하세요. 새 주제는 continue_previous=false입니다. exclude_positions는 직전
카드 순서(1부터), 다른 제품들 요청은 exclude_previous=true, 더 싼 요청은 cheaper_than에 기준 번호
또는 all을 지정하세요. 추천문 번호는 카드 순서를 따르세요. 비교·상세 요청은 카드의 실제 ID를 쓰세요.
검색 도구 호출 시 전체 질문과 대화에서 유지된 조건을 한 번에 해석하세요.
required에는 명시적으로 요구한 스펙만, budget_krw에는 예산 상한만 넣으세요.
부정 조건은 해당 불리언을 false로 표현합니다. 무관·상관없음은 필드를 생략합니다.
제외 브랜드·모델명은 excluded_names로 전달하세요. 검증할 수 없는 필수 조건은 충족했다고 단정하지 마세요.
'이면 좋겠다'나 사용 목적은 preferences에, 순위 기준과 방향은 sort_by에 기록하세요.
sort_by에는 실제 DB 열과 asc/desc를 사용하세요. 가장 가벼운 순은 weight_g asc,
가장 오래가는 순은 battery_max_hours desc입니다. 복수 기준은 사용자의 우선순위대로 넣으세요.
'가벼우면 좋겠다'처럼 방향이 분명한 선호도 sort_by에 넣되 preference_only=true로 표시하세요.
'조용하면 좋겠다'는 is_silent desc, 'RGB가 없으면 좋겠다'는 has_rgb asc입니다.
단순 용도뿐이거나 무관하다는 항목은 정렬에 추가하지 마세요.
용도나 선호에서 수치 임계값을 지어내지 말고, 사용자가 지정한 숫자와 단위를 보존하세요.
선호·제외·정렬 표현을 검색어에 복사하지 마세요. 반환된 후보 안에서 확인된 특성만 설명하고,
정렬 요청 시 반환 순서를 유지하고 ranking_values의 값과 단위로 설명하세요. 결측은 정보 없음으로 표시하세요.
최저·최고는 현재 DB의 검색 조건을 통과하고 해당 수치가 확인된 상품 범위에서만 표현하세요.
"""
SYSTEM_PROMPT += SEARCH_INSTRUCTIONS
COMPARISON_SYSTEM_PROMPT += SEARCH_INSTRUCTIONS


# 섹션 6: ReAct 노드 — reason / tools / should_continue
# ============================================================================
def reason(state: ReactAgentState) -> dict[str, Any]:
    """검색 에이전트 추론 노드 (기존 동작 유지)."""
    messages = state["messages"]
    if not any(isinstance(m, SystemMessage) for m in messages):
        messages = [SystemMessage(content=SYSTEM_PROMPT)] + list(messages)

    llm = _get_llm()
    if llm is None:
        return {
            "messages": [AIMessage(content=_fallback_text(state))],
            "iteration": state.get("iteration", 0) + 1,
        }

    llm_with_tools = llm.bind_tools(SEARCH_TOOLS)
    try:
        response = llm_with_tools.invoke(messages)
    except Exception as exc:
        print(f"reason node LLM fallback: {type(exc).__name__}: {exc}")
        error_response = getattr(exc, "response", None)
        if error_response is not None:
            print("HTTP 응답 본문:", repr(error_response.text))
        else:
            print("오류 상세:", repr(getattr(exc, "body", None)))
        response = AIMessage(content=_fallback_text(state))

    return {"messages": [response], "iteration": state.get("iteration", 0) + 1}


def reason_compare(state: ReactAgentState) -> dict[str, Any]:
    """비교 에이전트 추론 노드 (비교 프롬프트 + 비교 도구 바인딩)."""
    messages = state["messages"]
    if not any(isinstance(m, SystemMessage) for m in messages):
        messages = [SystemMessage(content=COMPARISON_SYSTEM_PROMPT)] + list(messages)

    llm = _get_llm()
    if llm is None:
        return {
            "messages": [AIMessage(content=_fallback_text(state))],
            "iteration": state.get("iteration", 0) + 1,
        }

    llm_with_tools = llm.bind_tools(COMPARISON_TOOLS)
    try:
        response = llm_with_tools.invoke(messages)
    except Exception as exc:
        print(f"reason_compare node LLM fallback: {exc}")
        response = AIMessage(content=_fallback_text(state))

    return {"messages": [response], "iteration": state.get("iteration", 0) + 1}


def tools_node(state: ReactAgentState) -> dict[str, Any]:
    """도구를 실행하고, 제품 리스트 결과는 last_products에 보존한다."""
    last_msg = state["messages"][-1]
    tool_messages: list[ToolMessage] = []
    captured: list[Product] = list(state.get("last_products", []))

    context = state.get("search_context", {})
    for call in getattr(last_msg, "tool_calls", []) or []:
        name = call["name"]
        args = call.get("args", {}) or {}
        tool_fn = _TOOLS_BY_NAME.get(name)
        if tool_fn is None:
            result: Any = f"알 수 없는 도구: {name}"
        else:
            try:
                if name in ("search_products", "compare_products_search"):
                    turn = SearchTurn.model_validate(args["request"])
                    request, excluded = _resolve_turn(turn, state.get("previous_context", {}))
                    result = _find_candidates(request, 5 if name == "search_products" else 6, excluded)
                    context = {
                        "request": request.model_dump(exclude_none=True),
                        "excluded_ids": excluded,
                        "cards": [
                            {key: item.get(key) for key in ("product_id", "name", "price")}
                            for item in result
                        ],
                    }
                else:
                    result = tool_fn.invoke(args)
            except Exception as exc:
                result = f"도구 실행 오류({name}): {exc}"

        # 검색류 도구가 제품 리스트를 돌려주면 최종 products로 캡처
        if name in ("search_products", "compare_products_search") and isinstance(result, list):
            captured = result

        tool_messages.append(
            ToolMessage(
                content=json.dumps(result, ensure_ascii=False),
                tool_call_id=call["id"],
            )
        )

    return {"messages": tool_messages, "last_products": captured, "search_context": context}


def should_continue(state: ReactAgentState) -> str:
    """다음 단계 결정: 도구 호출이 있고 반복 한도 내면 tools, 아니면 end."""
    if state.get("iteration", 0) >= MAX_ITERATIONS:
        return "end"
    last_msg = state["messages"][-1]
    if getattr(last_msg, "tool_calls", None):
        return "tools"
    return "end"


# ============================================================================
# 섹션 7: 폴백 (LLM 불가 시 검색 결과를 텍스트로)
# ============================================================================
def _fallback_text(state: ReactAgentState) -> str:
    products = state.get("last_products", [])
    if not products:
        return (
            "현재 추천 엔진(LLM)에 연결할 수 없어 정확한 추천을 드리기 어려워요. "
            "잠시 후 다시 시도해 주세요."
        )
    lines = ["조건에 맞는 후보입니다."]
    for i, p in enumerate(products, 1):
        price = p.get("price")
        price_text = f"{price:,}원" if isinstance(price, int) else "가격 정보 없음"
        lines.append(f"{i}. {p.get('name')} - {price_text}: {p.get('reason')}")
    return "\n".join(lines)


# ============================================================================
# 섹션 8: Hybrid Router (Rule + LLM 의도 분류)
# ============================================================================
_COMPARE_KEYWORDS = (
    "비교", "vs", " vs ", "둘 중", "셋 중", "그중", "어느 게", "어느게",
    "뭐가 나아", "뭐가 더", "뭐가 좋", "차이가", "차이점", "compare",
)


def _classify_intent(query: str, conversation_messages: list[dict[str, str]] | None = None) -> str:
    """질의 의도를 'search' 또는 'compare'로 분류한다(Rule + LLM 폴백).

    명시적 비교 신호가 있으면 룰로 결정. 애매하면 LLM에 한 번 물어보되,
    LLM 불가 시 안전하게 'search'(검증된 경로)로 떨어진다.
    """
    t = (query or "").lower()
    if any(k in t for k in _COMPARE_KEYWORDS):
        return "compare"

    llm = _get_llm()
    if llm is None:
        return "search"
    try:
        resp = llm.invoke(
            "다음 사용자 메시지의 의도를 분류하라. 이미 언급된 여러 제품을 견주거나 "
            "그중 무엇이 나은지 고르는 '비교'면 compare, 새 제품을 찾는 거면 search. "
            "오직 한 단어(compare 또는 search)만 출력하라.\n\n"
            f'메시지: "{query}"'
        )
        label = re.sub(r"[^a-z]", "", resp.text.lower())
        return "compare" if "compare" in label else "search"
    except Exception as exc:
        print(f"intent classify fallback (→search): {exc}")
        return "search"


# ============================================================================
# 섹션 9: 그래프 빌드 (검색 / 비교 두 그래프)
# ============================================================================
_graph = None
_compare_graph = None


def get_agent():
    """Spec Matching Agent (검색). 기존과 동일."""
    global _graph
    if _graph is not None:
        return _graph

    graph = StateGraph(ReactAgentState)
    graph.add_node("reason", reason)
    graph.add_node("tools", tools_node)

    graph.add_edge(START, "reason")
    graph.add_conditional_edges("reason", should_continue, {"tools": "tools", "end": END})
    graph.add_edge("tools", "reason")

    _graph = graph.compile()
    return _graph


def get_comparison_agent():
    """Comparison Agent (비교). 검색 그래프와 동일 골격, 비교 노드/도구."""
    global _compare_graph
    if _compare_graph is not None:
        return _compare_graph

    graph = StateGraph(ReactAgentState)
    graph.add_node("reason", reason_compare)
    graph.add_node("tools", tools_node)

    graph.add_edge(START, "reason")
    graph.add_conditional_edges("reason", should_continue, {"tools": "tools", "end": END})
    graph.add_edge("tools", "reason")

    _compare_graph = graph.compile()
    return _compare_graph


# ============================================================================
# 섹션 10: 외부 진입점 (인터페이스 유지 — routers/search.py 무변경)
# ============================================================================
def _to_messages(conversation_messages: list[dict[str, str]] | None, query: str) -> list[BaseMessage]:
    messages: list[BaseMessage] = []
    for m in conversation_messages or []:
        role = m.get("role")
        content = str(m.get("content") or "")
        if not content:
            continue
        if role == "user":
            messages.append(HumanMessage(content=content))
        elif role in ("assistant", "ai"):
            messages.append(AIMessage(content=content))
    messages.append(HumanMessage(content=query))
    return messages


def run_shopping_agent(
    query: str,
    conversation_messages: list[dict[str, str]] | None = None,
    previous_context: dict | None = None,
) -> AgentResult:
    """기존과 동일한 시그니처/반환. 내부에서 Hybrid Router로 에이전트를 고른다."""
    intent = _classify_intent(query, conversation_messages)
    graph = get_comparison_agent() if intent == "compare" else get_agent()

    messages = _to_messages(conversation_messages, query)
    if previous_context:
        messages.insert(-1, AIMessage(content="직전 검색 조건 및 표시된 카드 순서(JSON): "
                                      + json.dumps(previous_context, ensure_ascii=False)))
    result: dict[str, Any] = graph.invoke(
        {
            "messages": messages,
            "previous_context": previous_context or {},
            "search_context": previous_context or {},
            "iteration": 0,
            "last_products": [],
        }
    )

    # 최종 recommendation = 마지막 AIMessage(텍스트) 내용
    recommendation = ""
    for msg in reversed(result.get("messages", [])):
        if isinstance(msg, AIMessage) and not getattr(msg, "tool_calls", None):
            recommendation = msg.text
            if recommendation:
                break

    return AgentResult(
        recommendation=recommendation or _fallback_text(result),
        products=result.get("last_products", []),
        search_context=result.get("search_context", {}),
    )