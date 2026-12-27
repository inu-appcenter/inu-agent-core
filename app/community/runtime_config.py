"""INTIP Control Plane에서 동적으로 내려받는 커뮤니티 봇·횃불이 AI 런타임 설정."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.community.filters import ALLOWED_CATEGORIES
from app.core.config import settings
from app.core.logging import logger


@dataclass(frozen=True)
class CategorySpec:
    name: str
    guide: str = ""


@dataclass(frozen=True)
class RoundupThemeSpec:
    theme: str
    board_category: str
    keywords: Tuple[str, ...]
    default_rag_query: str = ""


DEFAULT_ROUNDUP_THEMES: Tuple[RoundupThemeSpec, ...] = (
    RoundupThemeSpec(
        "새내기/신입생",
        "새내기게시판",
        ("신입생", "새내기", "입학", "오리엔테이션", "새터", "신입학"),
        "인천대학교 신입생 수강신청 학번 조회 입학 준비 안내",
    ),
    RoundupThemeSpec(
        "장학/근로",
        "정보게시판",
        ("장학", "근로", "교육봉사", "재단"),
        "인천대학교 교외장학금 국가장학금 중복수혜 주의사항",
    ),
    RoundupThemeSpec(
        "기숙사",
        "기숙사",
        ("기숙사", "생활원", "입사", "퇴사"),
        "인천대학교 생활원 기숙사 입사 제출 서류 결핵검사 규정",
    ),
    RoundupThemeSpec(
        "학사/일정",
        "정보게시판",
        ("수강", "전과", "복수전공", "계절학기", "졸업", "학사", "성적"),
        "인천대학교 학사일정 전과 복수전공 신청 기본 자격",
    ),
    RoundupThemeSpec(
        "공모전/대외활동",
        "정보게시판",
        ("공모전", "대외활동", "서포터즈", "모집"),
        "인천대학교 학생 비교과 공모전 참여 안내",
    ),
)


@dataclass(frozen=True)
class CommunityPolicy:
    daily_post_limit: int = 20
    active_start_hour: int = 8
    active_end_hour: int = 2
    campus_fact_ratio: int = 35
    ai_daily_post_limit: int = 4
    ai_min_gap_minutes: int = 120
    ai_post_score_threshold: int = 75
    ai_push_score_threshold: int = 88
    ai_active_start_hour: int = 8
    ai_active_end_hour: int = 22
    roundup_themes: Tuple[RoundupThemeSpec, ...] = DEFAULT_ROUNDUP_THEMES


@dataclass(frozen=True)
class CommunityRuntimeConfig:
    flags: Dict[str, bool] = field(
        default_factory=lambda: {"postEnabled": False, "replyEnabled": False, "aiPostEnabled": False}
    )
    bot_categories: Tuple[CategorySpec, ...] = field(
        default_factory=lambda: tuple(CategorySpec(name) for name in ALLOWED_CATEGORIES)
    )
    ai_categories: Tuple[CategorySpec, ...] = field(
        default_factory=lambda: tuple(CategorySpec(name) for name in ALLOWED_CATEGORIES)
    )
    policy: CommunityPolicy = field(default_factory=CommunityPolicy)


def is_within_active_hours(hour: int, start_hour: int, end_hour: int) -> bool:
    """자정 넘김(예: 8 -> 2), 일반 구간(예: 8 -> 22), 종일(start == end)을 모두 판정한다."""
    h = hour % 24
    s = start_hour % 24
    e = end_hour % 24
    if s == e:
        return True
    if s < e:
        return s <= h < e
    return h >= s or h < e


def category_names(categories: Sequence[CategorySpec]) -> Tuple[str, ...]:
    return tuple(c.name for c in categories if c.name.strip())


def format_category_prompt_block(categories: Sequence[CategorySpec]) -> str:
    """허용 게시판 목록과 관리자가 작성한 분류 가이드를 프롬프트 블록으로 포맷한다."""
    names = [c.name for c in categories if c.name.strip()]
    if not names:
        return "- 허용 게시판 없음"
    lines = [f"- 허용 값: {names}"]
    for spec in categories:
        if spec.guide.strip():
            lines.append(f"  * {spec.name}: {spec.guide.strip()}")
    return "\n".join(lines)


def resolve_roundup_themes(config: CommunityRuntimeConfig) -> Tuple[RoundupThemeSpec, ...]:
    """허용된 AI 게시판에 맞춰 묶음 테마의 대상 게시판을 검증·폴백한다."""
    allowed = category_names(config.ai_categories)
    if not allowed:
        return ()
    fallback = allowed[0]
    resolved: List[RoundupThemeSpec] = []
    for t in config.policy.roundup_themes:
        if not t.keywords:
            continue
        board = t.board_category if t.board_category in allowed else fallback
        resolved.append(
            RoundupThemeSpec(
                theme=t.theme,
                board_category=board,
                keywords=t.keywords,
                default_rag_query=t.default_rag_query,
            )
        )
    return tuple(resolved)


def _clamp_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, n))


def _parse_categories(raw: Any) -> Tuple[CategorySpec, ...]:
    if not isinstance(raw, list):
        return ()
    specs: List[CategorySpec] = []
    seen = set()
    for item in raw:
        if isinstance(item, dict):
            name = str(item.get("name") or "").strip()
            guide = str(item.get("guide") or "").strip()
        elif isinstance(item, str):
            name = item.strip()
            guide = ""
        else:
            continue
        if not name or name in seen:
            continue
        seen.add(name)
        specs.append(CategorySpec(name=name, guide=guide))
    return tuple(specs)


def _parse_roundup_themes(raw: Any) -> Tuple[RoundupThemeSpec, ...]:
    if not isinstance(raw, list):
        return DEFAULT_ROUNDUP_THEMES
    themes: List[RoundupThemeSpec] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        theme = str(item.get("theme") or "").strip()
        board = str(item.get("boardCategory") or item.get("board_category") or "").strip()
        raw_kw = item.get("keywords")
        keywords = tuple(
            str(k).strip()
            for k in (raw_kw if isinstance(raw_kw, list) else [])
            if str(k).strip()
        )
        rag = str(item.get("defaultRagQuery") or item.get("default_rag_query") or "").strip()
        if theme and board and keywords:
            themes.append(RoundupThemeSpec(theme=theme, board_category=board, keywords=keywords, default_rag_query=rag))
    return tuple(themes)


def _default_policy() -> CommunityPolicy:
    return CommunityPolicy(
        daily_post_limit=int(settings.COMMUNITY_BOT_DAILY_POST_LIMIT),
    )


def parse_runtime_config_payload(payload: Dict[str, Any]) -> CommunityRuntimeConfig:
    raw_flags = payload.get("flags") if isinstance(payload.get("flags"), dict) else {}
    flags = {
        "postEnabled": bool(raw_flags.get("postEnabled", False)),
        "replyEnabled": bool(raw_flags.get("replyEnabled", False)),
        "aiPostEnabled": bool(raw_flags.get("aiPostEnabled", False)),
    }

    if "botCategories" in payload:
        bot_categories = _parse_categories(payload.get("botCategories"))
    else:
        bot_categories = tuple(CategorySpec(name) for name in ALLOWED_CATEGORIES)

    if "aiCategories" in payload:
        ai_categories = _parse_categories(payload.get("aiCategories"))
    else:
        ai_categories = tuple(CategorySpec(name) for name in ALLOWED_CATEGORIES)

    raw_policy = payload.get("policy") if isinstance(payload.get("policy"), dict) else {}
    default_limit = int(settings.COMMUNITY_BOT_DAILY_POST_LIMIT)
    post_thresh = _clamp_int(raw_policy.get("aiPostScoreThreshold"), 75, 50, 95)
    push_thresh = max(post_thresh, _clamp_int(raw_policy.get("aiPushScoreThreshold"), 88, 50, 100))

    policy = CommunityPolicy(
        daily_post_limit=_clamp_int(raw_policy.get("dailyPostLimit"), default_limit, 0, 50),
        active_start_hour=_clamp_int(raw_policy.get("activeStartHour"), 8, 0, 23),
        active_end_hour=_clamp_int(raw_policy.get("activeEndHour"), 2, 0, 23),
        campus_fact_ratio=_clamp_int(raw_policy.get("campusFactRatio"), 35, 0, 100),
        ai_daily_post_limit=_clamp_int(raw_policy.get("aiDailyPostLimit"), 4, 0, 20),
        ai_min_gap_minutes=_clamp_int(raw_policy.get("aiMinGapMinutes"), 120, 0, 720),
        ai_post_score_threshold=post_thresh,
        ai_push_score_threshold=push_thresh,
        ai_active_start_hour=_clamp_int(raw_policy.get("aiActiveStartHour"), 8, 0, 23),
        ai_active_end_hour=_clamp_int(raw_policy.get("aiActiveEndHour"), 22, 0, 23),
        roundup_themes=_parse_roundup_themes(raw_policy.get("roundupThemes")),
    )
    return CommunityRuntimeConfig(
        flags=flags,
        bot_categories=bot_categories,
        ai_categories=ai_categories,
        policy=policy,
    )


async def load_runtime_config(client: Any) -> CommunityRuntimeConfig:
    """INTIP /internal/community/config 조회. 실패/404 시 /flags + 기본값으로 폴백."""
    get_cfg = getattr(client, "get_runtime_config", None)
    if callable(get_cfg):
        try:
            raw = await get_cfg()
            if isinstance(raw, dict):
                return parse_runtime_config_payload(raw)
        except Exception as exc:
            logger.debug(f"[COMMUNITY_BOT] runtime config fallback ({type(exc).__name__})")

    flags = {"postEnabled": False, "replyEnabled": False, "aiPostEnabled": False}
    try:
        fetched = await client.get_feature_flags()
        if isinstance(fetched, dict):
            flags = {
                "postEnabled": bool(fetched.get("postEnabled", False)),
                "replyEnabled": bool(fetched.get("replyEnabled", False)),
                "aiPostEnabled": bool(fetched.get("aiPostEnabled", False)),
            }
    except Exception as exc:
        logger.warning(f"[COMMUNITY_BOT] fallback get_feature_flags failed ({type(exc).__name__})")

    return CommunityRuntimeConfig(
        flags=flags,
        bot_categories=tuple(CategorySpec(name) for name in ALLOWED_CATEGORIES),
        ai_categories=tuple(CategorySpec(name) for name in ALLOWED_CATEGORIES),
        policy=_default_policy(),
    )
