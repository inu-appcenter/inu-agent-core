"""LLM 후보 제안에 대한 도메인 무관 결정론적 검증 및 고정 메타데이터 주입."""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from typing import Any, Dict, List, Optional, Sequence

from app.core.logging import logger
from app.verify.corpus import CorpusPage
from app.verify.schema_validator import validate_against_schema
from app.verify.schemas import VerifyEvidence, VerifyJobRequest, VerifyProposal

_WS_RE = re.compile(r"\s+")
_PIPE_WS_RE = re.compile(r"\s*\|\s*")
_MIN_QUOTE_LEN = 4
_ALLOWED_MODES = {
    "VERIFY": {"UPDATE", "ARCHIVE"},
    "DISCOVER": {"CREATE"},
    "BOTH": {"CREATE", "UPDATE", "ARCHIVE"},
}


def _normalize_text(text: str) -> str:
    s = unicodedata.normalize("NFC", text or "")
    s = _WS_RE.sub(" ", s).strip().lower()
    s = _PIPE_WS_RE.sub(" | ", s)
    return s


def is_quote_in_body(quote: str, body_text: str) -> bool:
    norm_quote = _normalize_text(quote)
    if len(norm_quote) < _MIN_QUOTE_LEN:
        return False
    norm_body = _normalize_text(body_text)
    return norm_quote in norm_body


def _is_noop_update(previous_value: Dict[str, Any], proposed_value: Dict[str, Any]) -> bool:
    """proposedValue의 모든 키가 previousValue의 동일 키 값과 같으면 무변경 제안으로 판단한다."""
    if not proposed_value:
        return True
    for k, v in proposed_value.items():
        if previous_value.get(k) != v:
            return False
    return True


def _build_dedup_key(
    domain: str,
    action: str,
    target_id: Optional[str],
    proposed_value: Optional[Dict[str, Any]],
    content_hash: str,
) -> str:
    if target_id:
        identity = str(target_id)
    else:
        identity = json.dumps(proposed_value or {}, sort_keys=True, ensure_ascii=False)
    raw = f"{domain}:{action}:{identity}:{content_hash}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def validate_candidates(
    candidates: Sequence[Dict[str, Any]],
    pages: Sequence[CorpusPage],
    req: VerifyJobRequest,
) -> List[VerifyProposal]:
    """후보 제안을 스키마·모드·원문 인용·중복 기준으로 검증하고 고정 메타데이터를 강제 주입한다."""
    if not pages:
        return []

    items_by_id: Dict[str, Dict[str, Any]] = {}
    for item in req.currentItems:
        if isinstance(item, dict) and item.get(req.idField) is not None:
            key = str(item[req.idField])
            if key in items_by_id:
                logger.warning(f"[VERIFY] job={req.jobId} duplicate currentItem id={key}")
            items_by_id[key] = item

    allowed_actions = _ALLOWED_MODES.get(req.mode, {"CREATE", "UPDATE", "ARCHIVE"})
    seen_dedup: set[str] = set()
    verified: List[VerifyProposal] = []

    for cand in candidates:
        action = str(cand.get("action") or "").upper().strip()
        if action not in allowed_actions:
            logger.debug(f"[VERIFY] job={req.jobId} drop action={action} not allowed in mode={req.mode}")
            continue

        if "pageIndex" not in cand:
            logger.debug(f"[VERIFY] job={req.jobId} drop missing pageIndex")
            continue
        raw_page_idx = cand.get("pageIndex")
        if not isinstance(raw_page_idx, int) or isinstance(raw_page_idx, bool) or not (0 <= raw_page_idx < len(pages)):
            logger.debug(f"[VERIFY] job={req.jobId} drop invalid pageIndex={raw_page_idx!r}")
            continue
        page = pages[raw_page_idx]

        raw_target_id = cand.get("targetId")
        target_id = str(raw_target_id).strip() if raw_target_id is not None and str(raw_target_id).strip() else None

        if action == "CREATE":
            target_id = None
            previous_value = None
        else:
            if not target_id or target_id not in items_by_id:
                logger.debug(f"[VERIFY] job={req.jobId} drop {action} with unknown targetId={target_id!r}")
                continue
            previous_value = items_by_id[target_id]

        proposed_value: Optional[Dict[str, Any]] = None
        if action != "ARCHIVE":
            raw_proposed = cand.get("proposedValue")
            schema_errors = validate_against_schema(raw_proposed, req.itemSchema)
            if schema_errors:
                logger.info(f"[VERIFY] job={req.jobId} drop {action} schema mismatch: {schema_errors[:3]}")
                continue
            proposed_value = raw_proposed
            if action == "UPDATE" and previous_value is not None and _is_noop_update(previous_value, proposed_value):
                logger.debug(f"[VERIFY] job={req.jobId} drop noop UPDATE targetId={target_id}")
                continue

        quote = str(cand.get("quote") or "").strip()
        quote_ok = is_quote_in_body(quote, page.body_text)
        # LLM이 pageIndex를 잘못 적었더라도 다른 수집 페이지 본문에 정확히 일치하면 해당 페이지로 근거를 교정한다.
        if not quote_ok and quote:
            for other in pages:
                if other.id == page.id:
                    continue
                if is_quote_in_body(quote, other.body_text):
                    page = other
                    quote_ok = True
                    break
        if not quote_ok and req.strictQuote:
            logger.info(f"[VERIFY] job={req.jobId} drop unverified quote in strictQuote mode")
            continue

        raw_conf = str(cand.get("confidence") or "MEDIUM").upper().strip()
        confidence = raw_conf if raw_conf in {"HIGH", "MEDIUM", "LOW"} else "MEDIUM"
        if not quote_ok:
            confidence = "LOW"

        # sourceUrl / crawledAt / contentHash는 LLM 출력이 아니라 실제 DB CrawlPage 값으로 강제한다.
        evidence = VerifyEvidence(
            sourceUrl=page.canonical_url,
            crawledAt=page.crawled_at.isoformat() if page.crawled_at else None,
            contentHash=page.content_hash,
            quote=quote,
            quoteVerified=quote_ok,
        )

        dedup_key = _build_dedup_key(req.domain, action, target_id, proposed_value, page.content_hash)
        if dedup_key in seen_dedup:
            continue
        seen_dedup.add(dedup_key)

        reason = str(cand.get("reason") or "").strip()[:500] or f"{action} 제안"
        raw_uncertainty = cand.get("uncertaintyNote")
        uncertainty_note: Optional[str] = None
        if isinstance(raw_uncertainty, str):
            cleaned_uncertainty = raw_uncertainty.strip()[:500]
            uncertainty_note = cleaned_uncertainty if cleaned_uncertainty else None

        verified.append(
            VerifyProposal(
                action=action,  # type: ignore[arg-type]
                targetId=target_id,
                previousValue=previous_value,
                proposedValue=proposed_value,
                evidence=evidence,
                reason=reason,
                uncertaintyNote=uncertainty_note,
                confidence=confidence,  # type: ignore[arg-type]
                dedupKey=dedup_key,
            )
        )

    return verified
