#!/usr/bin/env python3
"""Aggregates public service alerts from Coimbra transit operators into avisos.json."""
from __future__ import annotations

import argparse
import datetime as dt
import html
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import sys
import time
from typing import Iterable
from urllib.parse import urlparse
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo

ALLOWED_DOMAINS = frozenset({
    "smtuc.pt",
    "www.smtuc.pt",
    "sit-regiaodecoimbra.pt",
    "www.sit-regiaodecoimbra.pt",
    "metromondego.pt",
    "www.metromondego.pt",
})

DEFAULT_FALLBACK_URL = "https://jmcsimoes11-afk.github.io/mini-repositorio/avisos.json"
SIT_DETOURS_API_URL = "https://desvios.itbusway.eu/api?operador=2"
SIT_WP_POST_CONTENT_URL_TEMPLATE = (
    "https://sit-regiaodecoimbra.pt/wp-json/wp/v2/posts/{post_id}?_fields=id,content"
)
SIT_SHORTLINK_URL_TEMPLATE = "https://sit-regiaodecoimbra.pt/?p={post_id}"
SIT_PUBLIC_DETOUR_URL_TEMPLATE = "https://desvios.itbusway.eu/p/{slug}"
LISBON_TZ = ZoneInfo("Europe/Lisbon")
MAX_DETOURS_API_BYTES = 2 * 1024 * 1024
MAX_DETOUR_HTML_BYTES = 4 * 1024 * 1024
MAX_UNMATCHED_SIT_DETOUR_CHECKS = 10

_PUBLIC_DETOUR_SLUG_RE = re.compile(
    r"https://desvios\.itbusway\.eu/p/(desvio_[A-Za-z0-9_-]+)"
)
_DATE_PAYLOAD_RE = re.compile(r"window\.GTFS_DESVIO_DATE_PAYLOAD\s*=\s*\{")
_VIEW_META_RE = re.compile(r"window\.GTFS_DESVIO_VIEW_META\s*=\s*\{")
_SNAPSHOT_META_RE = re.compile(r'"meta"\s*:\s*\{')

# Mirrors Android SitDetoursParser.STOP_WORDS and token splitting so promoted upcoming
# detours never falsely collide with unrelated active detours sharing a line.
_ANDROID_DETOUR_STOP_WORDS = frozenset({
    "desvio", "desvios", "partir", "coimbra", "sit", "linha", "linhas", "paragem", "paragens",
    "alteracao", "alteracoes", "alteração", "alterações", "percurso", "percursos", "aviso", "avisos",
    "trabalhos", "obras", "novembro", "outubro", "dezembro", "janeiro", "fevereiro", "março",
    "abril", "maio", "junho", "julho", "agosto", "setembro",
})
_ANDROID_TOKEN_SPLIT_RE = re.compile(r"[^\w]+")
_ANDROID_ROUTE_CODE_RE = re.compile(r"^L?\d{1,3}[A-Z]{0,2}$", re.IGNORECASE)

SOURCES = (
    (
        "SMTUC",
        "https://www.smtuc.pt/wp-json/wp/v2/posts?_fields=id,date_gmt,modified_gmt,link,title,excerpt&per_page=20",
        45,
        False,
    ),
    (
        "SIT",
        "https://sit-regiaodecoimbra.pt/wp-json/wp/v2/posts?_fields=id,date_gmt,modified_gmt,link,title,excerpt&per_page=20",
        180,
        True,
    ),
)

USER_AGENT = "MobilidadeCoimbraAlerts/1.1 (+https://github.com/jmcsimoes11-afk/mini-repositorio)"
MAX_SUMMARY_CHARS = 280
MAX_ALERTS = 50
DEFAULT_MAX_AGE_DAYS = 45
FETCH_TIMEOUT_SECONDS = 25
FETCH_RETRIES = 3


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self._parts.append(data)

    def text(self) -> str:
        raw = "".join(self._parts)
        cleaned = re.sub(r"\s+", " ", html.unescape(raw)).strip()
        cleaned = re.sub(r"\s*\[\s*…\s*\]\s*$", "…", cleaned)
        return cleaned


def strip_html(value: str) -> str:
    if not value:
        return ""
    extractor = _TextExtractor()
    extractor.feed(value)
    extractor.close()
    return extractor.text()


def validate_official_url(url: str) -> str | None:
    if not url:
        return None
    parsed = urlparse(url.strip())
    if parsed.scheme != "https":
        return None
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_DOMAINS:
        return None
    return url.strip()


def classify_category(title: str, summary: str) -> str:
    text = f"{title} {summary}".casefold()
    if any(k in text for k in ("greve", "paralisação", "paralizacao", "pré-aviso", "pre-aviso")):
        return "STRIKE"
    if any(
        k in text
        for k in (
            "desvio",
            "alteração de percurso",
            "alteracao de percurso",
            "alteração percurso",
            "alteracao percurso",
            "alteração paragem",
            "alteracao paragem",
            "percurso alternativo",
            "corte",
            "cortada",
            "cortado",
            "suprimida",
            "suprimido",
            "interrompida",
            "interrompido",
            "condicionamento",
            "constrangimento",
            "suspensa",
            "suspenso",
        )
    ):
        return "DISRUPTION"
    if any(k in text for k in ("horário", "horario", "cais de embarque", "frequência", "frequencia")):
        return "SCHEDULE"
    return "INFO"


_LINE_LIST_RE = re.compile(
    r"(?:\b[Ll]inhas?\b|\bL(?=\d))\s*([0-9A-Za-z]+(?:\s*(?:,|;|/|\be\b)\s*(?:L)?[0-9A-Za-z]+)*)"
)
_NAMED_LINE_RE = re.compile(r"\b[Ll]inha\s+(Azul|Verde|Vermelha|Amarela|Bot[âa]nico)\b")
_LINE_TOKEN_RE = re.compile(r"^(?:L)?(\d{1,3}[A-Z]{0,2})$", re.IGNORECASE)


def extract_affected_lines(title: str, summary: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    text = f"{title} {summary}"

    for match in _NAMED_LINE_RE.finditer(text):
        token = f"Linha {match.group(1).capitalize()}"
        key = token.casefold()
        if key not in seen:
            seen.add(key)
            found.append(token)

    for match in _LINE_LIST_RE.finditer(text):
        group = match.group(1)
        for part in re.split(r"\s*(?:,|;|/|\be\b)\s*", group):
            m_tok = _LINE_TOKEN_RE.match(part.strip())
            if m_tok:
                code = m_tok.group(1).upper()
                if code not in seen:
                    seen.add(code)
                    found.append(code)
    return found


def parse_wp_gmt_timestamp(raw: str) -> dt.datetime | None:
    if not raw:
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1]
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def truncate_summary(text: str, limit: int = MAX_SUMMARY_CHARS) -> str:
    if len(text) <= limit:
        return text
    cut = text[: limit - 1].rsplit(" ", 1)[0].rstrip(" ,.;:")
    return (cut or text[: limit - 1]) + "…"


def is_avisos_url(url: str) -> bool:
    path = (urlparse(url).path or "").lower()
    return "/avisos/" in path


def is_sit_detour_notice_url(url: str) -> bool:
    if not url:
        return False
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    if host not in ("sit-regiaodecoimbra.pt", "www.sit-regiaodecoimbra.pt"):
        return False
    return "/avisos/desvio/" in (parsed.path or "").lower()


def normalize_url_key(url: str | None) -> str | None:
    if not url:
        return None
    parsed = urlparse(url.strip())
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if scheme not in ("http", "https") or not host:
        return None
    if host.startswith("www."):
        host = host[4:]
    path = (parsed.path or "/").rstrip("/") or "/"
    return f"{scheme}://{host}{path}"


def _parse_optional_bool(value: object) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return int(value) != 0
    if isinstance(value, str):
        norm = value.strip().lower()
        if norm in ("1", "true", "yes"):
            return True
        if norm in ("0", "false", "no"):
            return False
    return None


def parse_lisbon_timestamp(
    raw: object,
    *,
    end_of_day_if_date_only: bool = False,
) -> dt.datetime | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        try:
            day = dt.date.fromisoformat(text)
        except ValueError:
            return None
        clock = dt.time(23, 59, 59) if end_of_day_if_date_only else dt.time(0, 0, 0)
        return dt.datetime.combine(day, clock, tzinfo=LISBON_TZ).astimezone(dt.timezone.utc)
    iso = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = dt.datetime.fromisoformat(iso)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=LISBON_TZ)
    return parsed.astimezone(dt.timezone.utc)


def extract_public_detour_slug(text: str | None) -> str | None:
    if not text:
        return None
    match = _PUBLIC_DETOUR_SLUG_RE.search(text)
    return match.group(1) if match else None


def _decode_json_object_at(text: str, start_brace_index: int) -> dict | None:
    decoder = json.JSONDecoder()
    try:
        obj, _ = decoder.raw_decode(text, start_brace_index)
    except (ValueError, json.JSONDecodeError):
        return None
    return obj if isinstance(obj, dict) else None


def parse_public_detour_metadata(html_text: str) -> dict | None:
    if not html_text:
        return None
    meta: dict | None = None
    for match in _SNAPSHOT_META_RE.finditer(html_text):
        brace_index = match.end() - 1
        candidate = _decode_json_object_at(html_text, brace_index)
        if candidate and (
            "estado" in candidate
            or "data_inicio" in candidate
            or "id_desvio" in candidate
        ):
            meta = dict(candidate)
            break

    date_payload: dict | None = None
    payload_match = _DATE_PAYLOAD_RE.search(html_text)
    if payload_match:
        date_payload = _decode_json_object_at(html_text, payload_match.end() - 1)

    view_meta: dict | None = None
    view_match = _VIEW_META_RE.search(html_text)
    if view_match:
        view_meta = _decode_json_object_at(html_text, view_match.end() - 1)

    if meta is None and date_payload is None:
        return None

    merged = dict(meta or {})
    if date_payload:
        for key in (
            "fim_tipo",
            "fim_motivo",
            "fim_indeterminado",
            "data_inicio",
            "data_fim",
            "date_blocks_json",
            "horario_inicio",
            "horario_fim",
            "so_dias_uteis",
        ):
            if merged.get(key) in (None, "") and key in date_payload:
                merged[key] = date_payload[key]
    if view_meta:
        merged["_view_meta"] = view_meta
    return merged


def _android_significant_tokens(text: str | None) -> set[str]:
    if not text:
        return set()
    tokens: set[str] = set()
    for part in _ANDROID_TOKEN_SPLIT_RE.split(text.lower()):
        if len(part) >= 4 and part not in _ANDROID_DETOUR_STOP_WORDS and not _ANDROID_ROUTE_CODE_RE.match(part):
            tokens.add(part)
    return tokens


def build_upcoming_detour_summary(meta: dict | None, fallback_summary: str) -> str:
    if not isinstance(meta, dict):
        return fallback_summary
    view_meta = meta.get("_view_meta") if isinstance(meta.get("_view_meta"), dict) else {}
    dates_raw = str(view_meta.get("dates") or "").strip()
    dates_clean = " · ".join(line.strip() for line in dates_raw.splitlines() if line.strip())
    reason = str(view_meta.get("reason") or meta.get("motivo_desvio") or "").strip()
    alt_route = str(
        view_meta.get("alternativeText") or meta.get("percurso_alternativo_text") or ""
    ).strip()
    parts = [p for p in (dates_clean, reason, alt_route) if p]
    if not parts:
        return fallback_summary
    return truncate_summary(" · ".join(parts))


def _collides_with_active_detour(
    title: str,
    summary: str,
    affected_lines: Iterable[str],
    active_detour_signatures: list[tuple[set[str], set[str]]],
) -> bool:
    news_lines = {str(line).strip().upper() for line in affected_lines if str(line).strip()}
    if not news_lines:
        return False
    news_tokens = _android_significant_tokens(title) | _android_significant_tokens(summary)
    if not news_tokens:
        return False
    for detour_lines, detour_tokens in active_detour_signatures:
        if (news_lines & detour_lines) and (news_tokens & detour_tokens):
            return True
    return False


def parse_schedule_blocks(meta: dict | None) -> list[tuple[dt.datetime, dt.datetime | None]]:
    if not isinstance(meta, dict):
        return []
    raw_blocks = meta.get("date_blocks_json")
    blocks: list[dict] = []
    if isinstance(raw_blocks, str) and raw_blocks.strip():
        try:
            decoded = json.loads(raw_blocks)
            if isinstance(decoded, list):
                blocks = [b for b in decoded if isinstance(b, dict)]
        except (ValueError, json.JSONDecodeError):
            blocks = []
    elif isinstance(raw_blocks, list):
        blocks = [b for b in raw_blocks if isinstance(b, dict)]

    parsed_blocks: list[tuple[dt.datetime, dt.datetime | None]] = []
    for block in blocks:
        block_start = parse_lisbon_timestamp(block.get("inicio"), end_of_day_if_date_only=False)
        block_end = parse_lisbon_timestamp(block.get("fim"), end_of_day_if_date_only=True)
        if block_start is not None:
            parsed_blocks.append((block_start, block_end))
    parsed_blocks.sort(key=lambda pair: pair[0])
    return parsed_blocks


def extract_upcoming_detour_metadata(meta: dict | None, slug: str) -> dict:
    if not isinstance(meta, dict):
        return {"status": "UPCOMING", "detourSlug": slug}
    result: dict = {"status": "UPCOMING", "detourSlug": slug}
    raw_id = meta.get("id_desvio")
    if isinstance(raw_id, int) and raw_id > 0:
        result["detourId"] = raw_id
    elif isinstance(raw_id, str) and raw_id.strip().isdigit() and int(raw_id.strip()) > 0:
        result["detourId"] = int(raw_id.strip())

    blocks = parse_schedule_blocks(meta)
    if blocks:
        serialized_blocks: list[dict] = []
        for start_ts, end_ts in blocks:
            entry = {"startsAt": start_ts.strftime("%Y-%m-%dT%H:%M:%SZ")}
            if end_ts is not None:
                entry["endsAt"] = end_ts.strftime("%Y-%m-%dT%H:%M:%SZ")
            serialized_blocks.append(entry)
        result["scheduleBlocks"] = serialized_blocks

    starts_at = parse_lisbon_timestamp(meta.get("data_inicio"), end_of_day_if_date_only=False)
    if starts_at is None and blocks:
        starts_at = blocks[0][0]
    if starts_at is not None:
        result["startsAt"] = starts_at.strftime("%Y-%m-%dT%H:%M:%SZ")

    is_indeterminate = (
        _parse_optional_bool(meta.get("fim_indeterminado")) is True
        or str(meta.get("fim_tipo") or "").strip().lower() == "ate_conclusao"
    )
    if not is_indeterminate:
        ends_at = parse_lisbon_timestamp(meta.get("data_fim"), end_of_day_if_date_only=True)
        if ends_at is None and blocks:
            block_ends = [end_ts for _, end_ts in blocks if end_ts is not None]
            if block_ends:
                ends_at = max(block_ends)
        if ends_at is not None:
            result["endsAt"] = ends_at.strftime("%Y-%m-%dT%H:%M:%SZ")
    return result


def is_upcoming_detour(meta: dict | None, now: dt.datetime) -> bool:
    if not isinstance(meta, dict):
        return False
    estado = str(meta.get("estado") or "").strip().lower()
    if estado != "active":
        return False
    if _parse_optional_bool(meta.get("share_enabled")) is False:
        return False

    current = now.astimezone(dt.timezone.utc)
    blocks = parse_schedule_blocks(meta)
    if blocks:
        for block_start, block_end in blocks:
            if block_start > current and (block_end is None or block_end > current):
                return True
        return False

    starts_at = parse_lisbon_timestamp(meta.get("data_inicio"), end_of_day_if_date_only=False)
    ends_at = parse_lisbon_timestamp(meta.get("data_fim"), end_of_day_if_date_only=True)
    is_indeterminate = (
        _parse_optional_bool(meta.get("fim_indeterminado")) is True
        or str(meta.get("fim_tipo") or "").strip().lower() == "ate_conclusao"
    )
    if starts_at is not None and starts_at > current:
        return is_indeterminate or ends_at is None or ends_at > current
    return False


def parse_wp_posts(
    operator: str,
    posts: Iterable[dict],
    now: dt.datetime,
    max_age_days: int = DEFAULT_MAX_AGE_DAYS,
    prefer_avisos_path: bool = False,
) -> list[dict]:
    cutoff = now - dt.timedelta(days=max_age_days)
    alerts: list[dict] = []
    for post in posts:
        if not isinstance(post, dict):
            continue
        post_id = post.get("id")
        url = validate_official_url(str(post.get("link") or ""))
        published = parse_wp_gmt_timestamp(str(post.get("date_gmt") or ""))
        modified = parse_wp_gmt_timestamp(str(post.get("modified_gmt") or ""))
        effective_ts = max(published, modified) if (published and modified) else (published or modified)
        title_raw = (post.get("title") or {}).get("rendered", "")
        excerpt_raw = (post.get("excerpt") or {}).get("rendered", "")
        title = strip_html(str(title_raw))
        summary = truncate_summary(strip_html(str(excerpt_raw)))
        if not post_id or not url or not effective_ts or not title:
            continue
        if effective_ts < cutoff:
            continue
        category = classify_category(title, summary)
        lines = extract_affected_lines(title, summary)
        alerts.append(
            {
                "id": f"{operator.lower()}-{post_id}",
                "operator": operator,
                "category": category,
                "title": title,
                "summary": summary,
                "url": url,
                "publishedAt": effective_ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "affectedLines": lines,
                "active": True,
            }
        )
    if prefer_avisos_path:
        avisos_only = [item for item in alerts if is_avisos_url(item["url"])]
        if avisos_only:
            return avisos_only
    return alerts


def fetch_text(
    url: str,
    timeout: int = FETCH_TIMEOUT_SECONDS,
    retries: int = FETCH_RETRIES,
    max_bytes: int = 512 * 1024,
    accept: str = "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
) -> str:
    last_exc: Exception | None = None
    for attempt in range(1, max(1, retries) + 1):
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": accept,
                    "Accept-Language": "pt-PT,pt;q=0.9",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read(max_bytes).decode("utf-8", errors="replace")
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            last_exc = exc
            if attempt < retries:
                time.sleep(attempt * 2)
    assert last_exc is not None
    raise last_exc


def fetch_json_object(
    url: str,
    timeout: int = FETCH_TIMEOUT_SECONDS,
    retries: int = FETCH_RETRIES,
    max_bytes: int = 512 * 1024,
) -> object:
    last_exc: Exception | None = None
    for attempt in range(1, max(1, retries) + 1):
        try:
            raw = fetch_text(
                url,
                timeout=timeout,
                retries=1,
                max_bytes=max_bytes,
                accept="application/json",
            )
            return json.loads(raw)
        except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError) as exc:
            last_exc = exc
            if attempt < retries:
                time.sleep(attempt * 2)
    assert last_exc is not None
    raise last_exc


def fetch_active_sit_detours_index(
    api_url: str = SIT_DETOURS_API_URL,
) -> tuple[set[str], set[str], list[tuple[set[str], set[str]]]] | None:
    try:
        data = fetch_json_object(api_url, timeout=15, retries=2, max_bytes=MAX_DETOURS_API_BYTES)
    except Exception as exc:
        print(f"[warn] Could not fetch SIT detours API {api_url}: {exc}", file=sys.stderr)
        return None
    if not isinstance(data, dict) or data.get("ok") is not True or not isinstance(data.get("desvios"), list):
        return None
    active_urls: set[str] = set()
    active_slugs: set[str] = set()
    active_signatures: list[tuple[set[str], set[str]]] = []
    for detour in data["desvios"]:
        if not isinstance(detour, dict):
            continue
        state = str(detour.get("estado") or "active").strip().lower()
        if state and state != "active":
            continue
        if _parse_optional_bool(detour.get("share_enabled")) is False:
            continue
        for field in ("link_consulta", "link_consulta_padrao"):
            raw_link = detour.get(field)
            if isinstance(raw_link, str):
                norm = normalize_url_key(raw_link)
                if norm:
                    active_urls.add(norm)
                slug = extract_public_detour_slug(raw_link)
                if slug:
                    active_slugs.add(slug)
        routes = detour.get("rotas_afetadas")
        detour_lines: set[str] = set()
        if isinstance(routes, list):
            for route in routes:
                if isinstance(route, dict):
                    rid = str(route.get("route_id") or "").strip().upper()
                    if rid:
                        detour_lines.add(rid)
        detour_tokens = (
            _android_significant_tokens(str(detour.get("titulo") or ""))
            | _android_significant_tokens(str(detour.get("zona_afetada") or ""))
            | _android_significant_tokens(str(detour.get("motivo") or ""))
        )
        if detour_lines and detour_tokens:
            active_signatures.append((detour_lines, detour_tokens))
    return active_urls, active_slugs, active_signatures


def _extract_sit_post_id(alert_id: str) -> int | None:
    if not alert_id.startswith("sit-"):
        return None
    raw = alert_id[4:]
    return int(raw) if raw.isdigit() else None


def promote_upcoming_sit_detours(
    alerts: list[dict],
    now: dt.datetime,
    detours_api_url: str | None = SIT_DETOURS_API_URL,
) -> list[dict]:
    if not alerts or not detours_api_url:
        return alerts
    has_sit_detour_candidates = any(
        a.get("operator") == "SIT"
        and a.get("category") not in ("STRIKE", "SCHEDULE")
        and is_sit_detour_notice_url(str(a.get("url") or ""))
        for a in alerts
    )
    if not has_sit_detour_candidates:
        return alerts

    active_index = fetch_active_sit_detours_index(detours_api_url)
    if active_index is None:
        return alerts
    active_urls, active_slugs, active_signatures = active_index

    checked = 0
    for alert in alerts:
        if checked >= MAX_UNMATCHED_SIT_DETOUR_CHECKS:
            break
        if alert.get("operator") != "SIT":
            continue
        if alert.get("category") in ("STRIKE", "SCHEDULE"):
            continue
        url = str(alert.get("url") or "")
        if not is_sit_detour_notice_url(url):
            continue
        norm_url = normalize_url_key(url)
        if norm_url and norm_url in active_urls:
            continue
        post_id = _extract_sit_post_id(str(alert.get("id") or ""))
        if post_id is None:
            continue

        checked += 1
        try:
            post_data = fetch_json_object(
                SIT_WP_POST_CONTENT_URL_TEMPLATE.format(post_id=post_id),
                timeout=15,
                retries=2,
            )
        except Exception as exc:
            print(f"[warn] Could not fetch SIT post {post_id} content: {exc}", file=sys.stderr)
            continue
        if not isinstance(post_data, dict):
            continue
        content_html = str((post_data.get("content") or {}).get("rendered") or "")
        slug = extract_public_detour_slug(content_html)
        if not slug or slug in active_slugs:
            continue

        public_detour_url = SIT_PUBLIC_DETOUR_URL_TEMPLATE.format(slug=slug)
        try:
            detour_html = fetch_text(
                public_detour_url,
                timeout=20,
                retries=2,
                max_bytes=MAX_DETOUR_HTML_BYTES,
            )
        except Exception as exc:
            print(f"[warn] Could not fetch SIT detour page {public_detour_url}: {exc}", file=sys.stderr)
            continue

        meta = parse_public_detour_metadata(detour_html)
        if is_upcoming_detour(meta, now):
            shortlink = validate_official_url(SIT_SHORTLINK_URL_TEMPLATE.format(post_id=post_id))
            if shortlink:
                alert["url"] = shortlink
                alert.update(extract_upcoming_detour_metadata(meta, slug))
                structured_summary = build_upcoming_detour_summary(
                    meta,
                    str(alert.get("summary") or ""),
                )
                alert["summary"] = structured_summary
                if _collides_with_active_detour(
                    str(alert.get("title") or ""),
                    structured_summary,
                    alert.get("affectedLines") or (),
                    active_signatures,
                ):
                    # Installed Android versions deduplicate DISRUPTION notices on any shared
                    # line + single token (e.g. "2026" or "zona"). Falling back to SCHEDULE
                    # prevents false suppression by an unrelated active detour.
                    alert["category"] = "SCHEDULE"
                print(
                    f"[info] Promoted upcoming SIT detour sit-{post_id} ({slug}) via shortlink",
                    file=sys.stderr,
                )
    return alerts


def fetch_json(url: str, timeout: int = FETCH_TIMEOUT_SECONDS, retries: int = FETCH_RETRIES) -> list[dict]:
    data = fetch_json_object(url, timeout=timeout, retries=retries)
    if not isinstance(data, list):
        raise ValueError(f"Expected JSON array from {url}")
    return data


def load_fallback_alerts_by_operator(fallback_url: str | None) -> dict[str, list[dict]]:
    if not fallback_url:
        return {}
    try:
        data = fetch_json_object(fallback_url, timeout=15, retries=2)
    except Exception as exc:
        print(f"[warn] Could not load fallback feed {fallback_url}: {exc}", file=sys.stderr)
        return {}
    if not isinstance(data, dict) or not isinstance(data.get("alerts"), list):
        return {}
    grouped: dict[str, list[dict]] = {}
    for item in data["alerts"]:
        if not isinstance(item, dict):
            continue
        op = str(item.get("operator") or "").upper()
        url = validate_official_url(str(item.get("url") or ""))
        if not op or not url or not item.get("id") or not item.get("title"):
            continue
        grouped.setdefault(op, []).append(item)
    return grouped


def build_feed(
    now: dt.datetime | None = None,
    max_age_days: int | None = None,
    fallback_url: str | None = DEFAULT_FALLBACK_URL,
    detours_api_url: str | None = SIT_DETOURS_API_URL,
) -> dict:
    current = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    collected: list[dict] = []
    seen_ids: set[str] = set()
    failed_operators: list[str] = []

    for operator, url, default_days, prefer_avisos_path in SOURCES:
        effective_days = max_age_days if max_age_days is not None else default_days
        try:
            posts = fetch_json(url)
            parsed_items = parse_wp_posts(
                operator,
                posts,
                current,
                max_age_days=effective_days,
                prefer_avisos_path=prefer_avisos_path,
            )
            if operator == "SIT":
                parsed_items = promote_upcoming_sit_detours(
                    parsed_items,
                    current,
                    detours_api_url=detours_api_url,
                )
            for item in parsed_items:
                if item["id"] not in seen_ids:
                    seen_ids.add(item["id"])
                    collected.append(item)
        except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError) as exc:
            print(f"[warn] Failed to fetch {operator}: {exc}", file=sys.stderr)
            failed_operators.append(operator)

    if failed_operators and fallback_url:
        fallback_by_op = load_fallback_alerts_by_operator(fallback_url)
        for operator in failed_operators:
            preserved = fallback_by_op.get(operator, [])
            if preserved:
                print(
                    f"[info] Preserved {len(preserved)} previous {operator} alerts from fallback feed",
                    file=sys.stderr,
                )
            for item in preserved:
                if item["id"] not in seen_ids:
                    seen_ids.add(item["id"])
                    collected.append(item)

    collected.sort(key=lambda a: (a["publishedAt"], a["id"]), reverse=True)
    return {
        "version": 1,
        "generatedAt": current.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "alerts": collected[:MAX_ALERTS],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate avisos.json for Mobilidade Coimbra")
    parser.add_argument("--output", type=Path, required=True, help="Output JSON path")
    parser.add_argument("--max-age-days", type=int, default=None)
    parser.add_argument("--fallback-url", type=str, default=DEFAULT_FALLBACK_URL)
    args = parser.parse_args(argv)

    feed = build_feed(max_age_days=args.max_age_days, fallback_url=args.fallback_url)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(feed, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    print(f"Wrote {len(feed['alerts'])} alerts to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
