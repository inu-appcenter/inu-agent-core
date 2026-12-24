"""첨부파일(PDF, HWPX, HWP v5, DOCX) 온디맨드 텍스트 추출기.

에이전트가 browser_open/browser_click으로 공지 첨부파일을 열었을 때 링크만 안내하지 않고
핵심 본문을 읽어 표준 스냅샷 텍스트로 변환한다.
"""
from __future__ import annotations

from dataclasses import dataclass
import io
import re
import struct
from typing import Iterable, Optional
from urllib.parse import unquote, urlparse
import xml.etree.ElementTree as ET
import zipfile
import zlib

try:
    from pypdf import PdfReader  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover - optional in lightweight test envs
    PdfReader = None

try:
    import olefile  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover - optional in lightweight test envs
    olefile = None

MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
MAX_PDF_PAGES = 20
MAX_EXTRACTED_CHARS = 20_000
MAX_XML_UNCOMPRESSED_BYTES = 16 * 1024 * 1024
MAX_HWP_SECTION_BYTES = 16 * 1024 * 1024

_FILENAME_STAR_RE = re.compile(r"""filename\*\s*=\s*(?:[A-Za-z0-9_-]+''|)(?:"([^"]+)"|([^;]+))""", re.IGNORECASE)
_FILENAME_RE = re.compile(r"""filename\s*=\s*(?:"([^"]+)"|([^;]+))""", re.IGNORECASE)
_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_APPENDIX_RE = re.compile(
    r"\n\s*(?:붙\s*임|별\s*첨|별\s*지|【?\s*서식|\[\s*서식|\(\s*서식|서식\s*제?\s*\d|양식\s*제?\s*\d)"
)
_WHITESPACE_RE = re.compile(r"[ \t]+")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")
_SECTION_NUM_RE = re.compile(r"(\d+)")
_SUPPORTED_EXTS = ("pdf", "hwpx", "hwp", "docx")
_HWPTAG_PARA_TEXT = 67
# HWP 5.0 명세: 확장 제어(1..3, 11..12, 14..18, 21..23) 및 인라인 제어(4..9, 19..20) 모두 16바이트(8 WCHAR) 고정
_HWP_16B_CONTROLS = frozenset({
    1, 2, 3, 4, 5, 6, 7, 8, 9,
    11, 12, 14, 15, 16, 17, 18,
    19, 20, 21, 22, 23,
})


@dataclass(frozen=True)
class AttachmentExtractResult:
    filename: str
    kind: str
    text: str
    truncated: bool = False
    skipped_reason: str = ""


def _clean_filename(name: str) -> str:
    return _CTRL_CHARS_RE.sub(" ", name or "").strip()[:160]


def _numeric_section_key(name: str) -> tuple[int, str]:
    m = _SECTION_NUM_RE.search(name)
    return (int(m.group(1)) if m else 0, name)


def extract_filename_from_headers(url: str, content_disposition: str = "") -> str:
    """Content-Disposition 헤더(RFC 5987 filename* 우선) 또는 URL 경로에서 파일명을 추출한다."""
    if content_disposition:
        m_star = _FILENAME_STAR_RE.search(content_disposition)
        if m_star:
            raw_val = (m_star.group(1) or m_star.group(2) or "").strip()
            decoded = _clean_filename(unquote(raw_val))
            if decoded:
                return decoded
        m = _FILENAME_RE.search(content_disposition)
        if m:
            raw_val = (m.group(1) or m.group(2) or "").strip()
            # 일부 서버가 UTF-8 바이트를 latin-1로 내려보내는 경우 보정
            try:
                raw_val = raw_val.encode("latin-1").decode("utf-8")
            except (UnicodeEncodeError, UnicodeDecodeError):
                pass
            cleaned = _clean_filename(raw_val)
            if cleaned:
                return cleaned
    path_name = _clean_filename(unquote(urlparse(url).path.rsplit("/", 1)[-1]))
    return path_name or "attachment"


def detect_attachment_kind(filename: str, content_type: str = "") -> Optional[str]:
    """Content-Type과 확장자로 지원 첨부 포맷('pdf'|'hwpx'|'hwp'|'docx')을 판별한다.

    HTML 오류 페이지나 로그인 화면이 `.pdf`/`.hwp` URL로 200 응답될 수 있으므로 text/html은 제외한다.
    """
    ctype = (content_type or "").split(";", 1)[0].strip().lower()
    if ctype in ("text/html", "application/xhtml+xml"):
        return None
    if ctype == "application/pdf":
        return "pdf"
    if ctype in ("application/vnd.hancom.hwpx", "application/hwp+zip"):
        return "hwpx"
    if ctype in ("application/x-hwp", "application/haansofthwp", "application/vnd.hancom.hwp"):
        return "hwp"
    if ctype == "application/vnd.openxmlformats-officedocument.wordprocessingml.document":
        return "docx"

    low_name = (filename or "").lower().strip()
    for ext in _SUPPORTED_EXTS:
        if low_name.endswith(f".{ext}"):
            return ext
    return None


def _is_pii_roster_filename(filename: str) -> bool:
    return "명단" in re.sub(r"\s+", "", filename or "")


def _trim_form_appendix(text: str) -> str:
    """3,000자 이후 붙임/별지/서식 양식 꼬리를 잘라 핵심 안내 위주로 남긴다."""
    for m in _APPENDIX_RE.finditer(text or ""):
        if m.start() >= 3000:
            return text[: m.start()].rstrip()
    return text or ""


def _normalize_extracted_text(text: str, *, force_truncated: bool = False) -> tuple[str, bool]:
    cleaned = _trim_form_appendix((text or "").replace("\r\n", "\n").replace("\r", "\n"))
    lines = [_WHITESPACE_RE.sub(" ", ln).strip() for ln in cleaned.split("\n")]
    normalized = _MULTI_NEWLINE_RE.sub("\n\n", "\n".join(lines)).strip()
    if len(normalized) > MAX_EXTRACTED_CHARS:
        return normalized[:MAX_EXTRACTED_CHARS].rstrip(), True
    return normalized, force_truncated


def _extract_pdf(raw: bytes) -> tuple[str, bool]:
    if PdfReader is None:
        raise RuntimeError("PDF 파서(pypdf)가 설치되어 있지 않습니다.")
    reader = PdfReader(io.BytesIO(raw))
    if reader.is_encrypted:
        # 소유자 암호만 걸린 공식 공지 PDF는 빈 암호로 해제된다.
        reader.decrypt("")
    total_pages = len(reader.pages)
    parts: list[str] = []
    for page in reader.pages[:MAX_PDF_PAGES]:
        txt = page.extract_text() or ""
        if txt.strip():
            parts.append(txt.strip())
    return "\n\n".join(parts), total_pages > MAX_PDF_PAGES


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if "}" in tag else tag.lower()


def _safe_zip_read(zf: zipfile.ZipFile, info: zipfile.ZipInfo, budget: int) -> bytes:
    """ZIP 헤더의 file_size를 신뢰하지 않고 실제 압축 해제 바이트를 스트림 상한으로 읽는다."""
    if budget <= 0:
        raise ValueError("압축 해제 누적 크기 초과")
    with zf.open(info) as stream:
        data = stream.read(budget + 1)
    if len(data) > budget:
        raise ValueError(f"압축 해제 크기 초과: {info.filename}")
    return data


def _collect_xml_text(elem: ET.Element, out: list[str], *, in_cell: bool = False) -> None:
    tag = _local_tag(elem.tag)
    if tag == "t":
        if elem.text:
            out.append(elem.text)
        for child in elem:
            ctag = _local_tag(child.tag)
            if ctag == "tab":
                out.append("\t")
            elif ctag in ("linebreak", "br"):
                out.append(" " if in_cell else "\n")
            if child.tail:
                out.append(child.tail)
        return
    if tag == "tab":
        out.append("\t")
        return
    if tag == "br":
        out.append(" " if in_cell else "\n")
        return

    next_in_cell = in_cell or tag == "tc"
    for child in elem:
        _collect_xml_text(child, out, in_cell=next_in_cell)
    if tag == "tc":
        out.append(" | ")
    elif tag == "tr":
        out.append("\n")
    elif tag == "p" and not in_cell:
        out.append("\n")


def _extract_zip_xml_sections(raw: bytes, infos_selector) -> tuple[str, bool]:
    parts: list[str] = []
    remaining = MAX_XML_UNCOMPRESSED_BYTES
    char_count = 0
    truncated = False
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        infos: Iterable[zipfile.ZipInfo] = infos_selector(zf.infolist())
        for info in infos:
            xml_bytes = _safe_zip_read(zf, info, remaining)
            remaining -= len(xml_bytes)
            root = ET.fromstring(xml_bytes)
            buf: list[str] = []
            _collect_xml_text(root, buf)
            section_txt = "".join(buf)
            parts.append(section_txt)
            char_count += len(section_txt)
            if char_count >= MAX_EXTRACTED_CHARS * 2:
                truncated = True
                break
    return "".join(parts), truncated


def _extract_hwpx(raw: bytes) -> tuple[str, bool]:
    return _extract_zip_xml_sections(
        raw,
        lambda infos: sorted(
            (i for i in infos if re.fullmatch(r"Contents/section\d+\.xml", i.filename, re.IGNORECASE)),
            key=lambda i: _numeric_section_key(i.filename),
        ),
    )


def _extract_docx(raw: bytes) -> tuple[str, bool]:
    return _extract_zip_xml_sections(
        raw,
        lambda infos: [i for i in infos if i.filename.lower() == "word/document.xml"][:1],
    )


def _decode_hwp_para_text(payload: bytes) -> str:
    """HWP v5 HWPTAG_PARA_TEXT(tag 67) UTF-16LE 레코드에서 제어 문자를 건너뛰고 텍스트를 뽑는다."""
    out: list[str] = []
    i = 0
    n = len(payload)
    while i + 1 < n:
        code = struct.unpack_from("<H", payload, i)[0]
        if code in (0, 10, 13):
            if code in (10, 13):
                out.append("\n")
            i += 2
        elif code in _HWP_16B_CONTROLS:
            if code == 9:
                out.append("\t")
            i += 16
        elif 24 <= code <= 31:
            i += 2
        elif 0xD800 <= code <= 0xDBFF:
            if i + 3 < n:
                low = struct.unpack_from("<H", payload, i + 2)[0]
                if 0xDC00 <= low <= 0xDFFF:
                    out.append(chr(0x10000 + ((code - 0xD800) << 10) + (low - 0xDC00)))
                    i += 4
                    continue
            i += 2
        elif 0xDC00 <= code <= 0xDFFF:
            i += 2
        else:
            out.append(chr(code))
            i += 2
    return "".join(out)


def _parse_hwp_section(stream_bytes: bytes, compressed: bool, budget: int) -> tuple[str, int]:
    if compressed:
        decomp = zlib.decompressobj(-15)
        data = decomp.decompress(stream_bytes, budget + 1)
        if len(data) > budget or decomp.unconsumed_tail:
            raise ValueError("HWP 섹션 압축 해제 크기 초과")
    else:
        if len(stream_bytes) > budget:
            raise ValueError("HWP 섹션 크기 초과")
        data = stream_bytes

    lines: list[str] = []
    offset = 0
    total = len(data)
    while offset + 4 <= total:
        header = struct.unpack_from("<I", data, offset)[0]
        offset += 4
        tag_id = header & 0x3FF
        size = (header >> 20) & 0xFFF
        if size == 0xFFF:
            if offset + 4 > total:
                break
            size = struct.unpack_from("<I", data, offset)[0]
            offset += 4
        if offset + size > total:
            break
        if tag_id == _HWPTAG_PARA_TEXT:
            txt = _decode_hwp_para_text(data[offset : offset + size]).strip()
            if txt:
                lines.append(txt)
        offset += size
    return "\n".join(lines), len(data)


def _extract_hwp(raw: bytes) -> tuple[str, bool]:
    if olefile is None:
        raise RuntimeError("HWP 파서(olefile)가 설치되어 있지 않습니다.")
    with olefile.OleFileIO(io.BytesIO(raw)) as ole:
        compressed = True
        if ole.exists("FileHeader"):
            hdr = ole.openstream("FileHeader").read()
            if len(hdr) >= 40:
                flags = struct.unpack_from("<I", hdr, 36)[0]
                compressed = bool(flags & 0x1)

        sections = sorted(
            (entry for entry in ole.listdir() if len(entry) == 2 and entry[0] == "BodyText" and entry[1].startswith("Section")),
            key=lambda e: _numeric_section_key(e[1]),
        )
        parts: list[str] = []
        remaining = MAX_HWP_SECTION_BYTES
        char_count = 0
        truncated = False
        for entry in sections:
            try:
                txt, used = _parse_hwp_section(ole.openstream(entry).read(), compressed, remaining)
                remaining -= used
                if txt:
                    parts.append(txt)
                    char_count += len(txt)
                    if char_count >= MAX_EXTRACTED_CHARS * 2:
                        truncated = True
                        break
            except ValueError:
                truncated = True
                break
            except Exception:
                continue
        if parts:
            return "\n\n".join(parts), truncated

        # BodyText 파싱 실패 시 미리보기 텍스트(PrvText)로 폴백
        if ole.exists("PrvText"):
            prv = ole.openstream("PrvText").read(MAX_HWP_SECTION_BYTES)
            return prv.decode("utf-16le", errors="ignore"), False
    return "", False


def extract_attachment_text(
    raw: bytes,
    filename: str,
    content_type: str = "",
) -> AttachmentExtractResult:
    """첨부파일 바이트를 텍스트로 추출한다. 지원 불가·용량 초과·명단 파일은 skipped_reason을 채운다."""
    clean_name = _clean_filename(filename) or "attachment"
    kind = detect_attachment_kind(clean_name, content_type)
    if kind is None:
        return AttachmentExtractResult(
            filename=clean_name,
            kind="",
            text="",
            skipped_reason=f"지원하지 않는 첨부 형식입니다 ({content_type or clean_name}).",
        )
    if _is_pii_roster_filename(clean_name):
        return AttachmentExtractResult(
            filename=clean_name,
            kind=kind,
            text="",
            skipped_reason="개인정보 보호를 위해 명단 파일은 내용을 읽지 않습니다. 파일 링크만 안내하세요.",
        )
    if not raw or len(raw) > MAX_ATTACHMENT_BYTES:
        return AttachmentExtractResult(
            filename=clean_name,
            kind=kind,
            text="",
            skipped_reason="첨부파일 크기가 제한(10MB)을 초과했거나 비어 있습니다. 파일 링크를 직접 확인하세요.",
        )

    try:
        if kind == "pdf":
            raw_text, extra_trunc = _extract_pdf(raw)
        elif kind == "hwpx":
            raw_text, extra_trunc = _extract_hwpx(raw)
        elif kind == "hwp":
            raw_text, extra_trunc = _extract_hwp(raw)
        else:
            raw_text, extra_trunc = _extract_docx(raw)
    except Exception as exc:
        return AttachmentExtractResult(
            filename=clean_name,
            kind=kind,
            text="",
            skipped_reason=f"첨부파일 본문 추출에 실패했습니다 ({type(exc).__name__}). 파일 링크를 직접 확인하세요.",
        )

    normalized, truncated = _normalize_extracted_text(raw_text, force_truncated=extra_trunc)
    if not normalized:
        return AttachmentExtractResult(
            filename=clean_name,
            kind=kind,
            text="",
            skipped_reason="텍스트가 없는 스캔 문서이거나 빈 파일입니다. 파일 링크를 직접 확인하세요.",
        )
    return AttachmentExtractResult(
        filename=clean_name,
        kind=kind,
        text=normalized,
        truncated=truncated,
    )
