from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import textwrap
import threading
import time
import webbrowser
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from pypdf import PdfReader

try:
    from openai import OpenAI
except ImportError:
    OpenAI = None

RSS_URL = "https://www.magyarkozlony.hu/feed"
USER_AGENT = "MagyarKozlonyFigyelo/1.0 (+https://www.magyarkozlony.hu/feed)"
try:
    TIMEZONE = ZoneInfo("Europe/Budapest")
except Exception:
    TIMEZONE = timezone(timedelta(hours=2))
SCRIPT_DIR = Path(__file__).resolve().parent
DATA_DIR = SCRIPT_DIR / "data"
PDF_DIR = DATA_DIR / "pdf"
OUTPUT_DIR = SCRIPT_DIR / "output"
STATE_FILE = DATA_DIR / "state.json"
DEFAULT_MODEL = os.getenv("OPENAI_MODEL", "gpt-5")
_DASHBOARD_CACHE: dict[str, Any] = {"generated_at": None, "payload": None}

MONTH_NAMES = {
    1: "január",
    2: "február",
    3: "március",
    4: "április",
    5: "május",
    6: "június",
    7: "július",
    8: "augusztus",
    9: "szeptember",
    10: "október",
    11: "november",
    12: "december",
}

TOPIC_MAP = [
    (
        ["oktatás", "egyetem", "egyetemi", "iskola", "hallgató", "rektor"],
        ["egyetemek", "hallgatók", "oktatási intézmények"],
        "oktatási szabályok",
    ),
    (
        ["kamat", "hitel", "jelzálog", "bank", "árrésstop", "üzemanyag"],
        ["hitelfelvevők", "bankok", "kereskedők", "autósok"],
        "pénzügyi és árképzési szabályok",
    ),
    (
        ["gyógyszer", "tb", "társadalombiztosítás", "neak", "egészség", "beteg"],
        ["betegek", "kórházak", "orvosok", "gyógyszergyártók"],
        "egészségügyi és társadalombiztosítási szabályok",
    ),
    (
        ["adó", "jövedéki", "vám", "járulék", "költségvetés"],
        ["adózók", "vállalkozások", "könyvelők"],
        "adózási és pénzügyi szabályok",
    ),
    (
        ["energia", "villamos", "gáz", "üzemanyag"],
        ["fogyasztók", "energiaszolgáltatók", "kereskedők"],
        "energetikai szabályok",
    ),
]


@dataclass
class FeedEntry:
    title: str
    link: str
    guid: str
    pdf_url: str
    journal_type: str
    year: int
    serial: str
    published_at: datetime


@dataclass
class TocEntry:
    lookup_key: str
    act_id: str
    title: str
    page: int | None
    category: str


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    PDF_DIR.mkdir(parents=True, exist_ok=True)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)


def fetch_bytes(url: str, timeout: int = 45) -> bytes:
    request = Request(url, headers={"User-Agent": USER_AGENT})
    with urlopen(request, timeout=timeout) as response:
        return response.read()


def load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"seen_guids": []}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {"seen_guids": []}


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def fetch_feed(limit: int, journal_type: str = "Magyar Közlöny") -> list[FeedEntry]:
    raw = fetch_bytes(RSS_URL)
    root = ET.fromstring(raw)
    ns = {"mag": "https://magyarkozlony.hu/rss"}
    entries: list[FeedEntry] = []
    for item in root.findall("./channel/item"):
        item_type = (item.findtext("mag:type", default="", namespaces=ns) or "").strip()
        if journal_type and item_type != journal_type:
            continue
        enclosure = item.find("enclosure")
        if enclosure is None or not enclosure.get("url"):
            continue
        published_raw = (item.findtext("pubDate") or "").strip()
        published_at = parsedate_to_datetime(published_raw).astimezone(TIMEZONE)
        year_text = (item.findtext("mag:year", default="0", namespaces=ns) or "0").strip()
        serial = (item.findtext("mag:serial", default="", namespaces=ns) or "").strip()
        entries.append(
            FeedEntry(
                title=(item.findtext("title") or "").strip(),
                link=(item.findtext("link") or "").strip(),
                guid=(item.findtext("guid") or "").strip(),
                pdf_url=enclosure.get("url", "").strip(),
                journal_type=item_type,
                year=int(year_text or "0"),
                serial=serial,
                published_at=published_at,
            )
        )
    return entries[:limit]


def normalize_spaces(text: str) -> str:
    text = text.replace("\r", "")
    text = text.replace("\u00a0", " ")
    return re.sub(r"[ \t]+", " ", text)


def normalize_for_json(text: str) -> str:
    return normalize_spaces(text).replace("\n", " ").strip()


def tidy_text_fragment(text: str, max_len: int | None = None) -> str:
    clean = normalize_for_json(text)
    clean = re.sub(r"^\[\d+\]\s*", "", clean)
    clean = re.sub(r"\s+\[\d+\]\s*", " ", clean)
    clean = clean.strip(" \"„”")
    if max_len and len(clean) > max_len:
        clean = clean[:max_len].rsplit(" ", 1)[0].rstrip(" ,;:") + "..."
    return clean


def format_hu_date(dt: datetime) -> str:
    return f"{dt.year}. {MONTH_NAMES[dt.month]} {dt.day}."


def slug_for_entry(entry: FeedEntry) -> str:
    return f"{entry.year}-{entry.serial}"


def detect_category(act_id: str) -> str:
    lowered = act_id.lower()
    if "törvény" in lowered:
        return "törvény"
    if "határozat" in lowered:
        return "határozat"
    if "utasítás" in lowered:
        return "utasítás"
    if "rendelet" in lowered:
        return "rendelet"
    return "egyéb"


def build_lookup_key(act_id: str) -> str:
    numbered = re.match(r"^(\d+/\d{4}\.\s*\([^)]+\))", act_id)
    if numbered:
        return numbered.group(1)
    return act_id


def parse_toc_entries(first_page_text: str) -> list[TocEntry]:
    lines = [normalize_spaces(line).strip() for line in first_page_text.splitlines()]
    collecting = False
    current: list[str] = []
    items: list[TocEntry] = []
    for line in lines:
        if not line:
            continue
        if "Tartalomjegyzék" in line:
            collecting = True
            current = []
            continue
        if not collecting:
            continue
        if re.match(r"^\d{4}\s+M A G Y A R", line):
            break
        if re.match(r"^(?:\d+/\d{4}\.|(?:19|20)\d{2}\.\s*évi\s+[IVXLCDM]+\.)", line):
            if current:
                parsed = parse_toc_item(" ".join(current))
                if parsed:
                    items.append(parsed)
            current = [line]
            if re.search(r"\d{3,5}$", line):
                parsed = parse_toc_item(" ".join(current))
                if parsed:
                    items.append(parsed)
                current = []
            continue
        if current:
            current.append(line)
            if re.search(r"\d{3,5}$", line):
                parsed = parse_toc_item(" ".join(current))
                if parsed:
                    items.append(parsed)
                current = []
    if current:
        parsed = parse_toc_item(" ".join(current))
        if parsed:
            items.append(parsed)
    return items


def parse_toc_item(raw_item: str) -> TocEntry | None:
    clean = normalize_spaces(raw_item).strip()
    page_match = re.search(r"\s(\d{3,5})$", clean)
    if not page_match:
        return None
    page = int(page_match.group(1))
    body = clean[: page_match.start()].strip()
    law_match = re.match(
        r"^(?P<act_id>(?:19|20)\d{2}\.\s*évi\s+[IVXLCDM]+\.\s*törvény)\s+(?P<title>.+)$",
        body,
        re.IGNORECASE,
    )
    if law_match:
        act_id = law_match.group("act_id").strip()
        title = law_match.group("title").strip()
        return TocEntry(
            lookup_key=build_lookup_key(act_id),
            act_id=act_id,
            title=title,
            page=page,
            category=detect_category(act_id),
        )
    other_match = re.match(
        r"^(?P<act_id>\d+/\d{4}\.\s*\([^)]+\)\s*.*?(?:rendelet|határozat|utasítás))\s+(?P<title>.+)$",
        body,
        re.IGNORECASE,
    )
    if not other_match:
        return None
    act_id = other_match.group("act_id").strip()
    title = other_match.group("title").strip()
    return TocEntry(
        lookup_key=build_lookup_key(act_id),
        act_id=act_id,
        title=title,
        page=page,
        category=detect_category(act_id),
    )


def locate_sections(full_text: str, toc_entries: list[TocEntry]) -> list[tuple[TocEntry, str]]:
    positions: list[tuple[int, TocEntry]] = []
    for entry in toc_entries:
        pattern = re.escape(entry.lookup_key)
        matches = [match.start() for match in re.finditer(pattern, full_text)]
        if not matches:
            continue
        start = matches[1] if len(matches) >= 2 else matches[0]
        positions.append((start, entry))
    positions.sort(key=lambda item: item[0])
    sections: list[tuple[TocEntry, str]] = []
    for index, (start, entry) in enumerate(positions):
        end = positions[index + 1][0] if index + 1 < len(positions) else len(full_text)
        section = full_text[start:end].strip()
        if section:
            sections.append((entry, section))
    return sections


def clean_section_text(text: str) -> str:
    cleaned_lines = []
    for raw_line in text.splitlines():
        line = normalize_spaces(raw_line).strip()
        if not line:
            continue
        if re.match(r"^\d{3,5}\s+M A G Y A R", line):
            continue
        if re.match(r"^M A G Y A R\s+K Ö Z L Ö N Y", line):
            continue
        cleaned_lines.append(line)
    return "\n".join(cleaned_lines)


def extract_content_body(text: str) -> str:
    lines = clean_section_text(text).splitlines()
    body: list[str] = []
    content_started = False
    for raw_line in lines:
        line = normalize_spaces(raw_line).strip()
        if not line:
            continue
        if not content_started:
            heading_like = bool(
                re.match(r"^(?:\d+/\d{4}\.|(?:19|20)\d{2}\.\s*évi|[IVXLCDM]+\.\s)", line)
                or re.match(r"^A [A-ZÁÉÍÓÖŐÚÜŰa-záéíóöőúüű-]+miniszter\b", line)
                or re.match(r"^A Kormány\b", line)
                or re.search(r"(?:rendelete|határozata|utasítása)$", line)
            )
            if heading_like:
                continue
            if re.match(r"^\[\d+\]", line):
                content_started = True
            elif re.match(r"^\d+\.\s*§", line):
                content_started = True
            elif re.match(r"^(Ez a|E törvény|Az Alaptörvény|Az |A )", line):
                content_started = True
            else:
                continue
        body.append(line)
    return "\n".join(body) if body else clean_section_text(text)


def split_sentences(text: str) -> list[str]:
    compact = normalize_for_json(text)
    parts = re.split(r"(?<=[.!?])\s+(?=[A-ZÁÉÍÓÖŐÚÜŰ0-9„])", compact)
    return [part.strip() for part in parts if part.strip()]


def extract_intro_sentence(text: str) -> str:
    body = extract_content_body(text)
    lines = [normalize_spaces(line).strip() for line in body.splitlines() if normalize_spaces(line).strip()]
    if lines:
        collected: list[str] = []
        for line in lines[:6]:
            collected.append(line)
            joined = " ".join(collected)
            if len(joined) >= 60 and re.search(r"[.!?]$", line) and not re.search(r"\b(?:Dr|ifj|id)\.$", line):
                return tidy_text_fragment(joined, 420)
        return tidy_text_fragment(" ".join(lines[:3]), 420)
    sentences = split_sentences(body[:3000])
    preferred_patterns = [
        r"^(Ez a|E törvény|A törvény|A rendelet|Az alábbi módosítás)",
        r"célja",
        r"szolgálja",
    ]
    for pattern in preferred_patterns:
        for sentence in sentences:
            if re.search(pattern, sentence, re.IGNORECASE):
                return tidy_text_fragment(sentence, 420)
    for sentence in sentences:
        if len(sentence) > 40:
            return tidy_text_fragment(sentence, 420)
    return ""


def dedupe_preserve_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        key = item.casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(item)
    return result


def extract_change_points(section_text: str) -> list[str]:
    cleaned = extract_content_body(section_text)
    lines = [normalize_spaces(line).strip() for line in cleaned.splitlines()]
    collected: list[str] = []
    line_patterns = [
        r"hatályát veszti",
        r"egészül ki",
        r"egészülnek ki",
        r"módosul",
        r"helyébe .* lép",
        r"helyébe .* kerül",
        r"kell alkalmazni",
        r"megállapítja",
        r"nem alkalmazható",
        r"felváltja",
    ]
    for line in lines:
        lowered = line.casefold()
        if len(line) < 25:
            continue
        if any(re.search(pattern, lowered, re.IGNORECASE) for pattern in line_patterns):
            collected.append(tidy_text_fragment(line, 260))
    if not collected:
        for sentence in split_sentences(cleaned[:5000]):
            lowered = sentence.casefold()
            if any(re.search(pattern, lowered, re.IGNORECASE) for pattern in line_patterns):
                collected.append(tidy_text_fragment(sentence, 260))
    if not collected:
        for sentence in split_sentences(cleaned[:1800]):
            if len(sentence) >= 50:
                collected.append(tidy_text_fragment(sentence, 260))
            if len(collected) == 3:
                break
    return dedupe_preserve_order(collected)[:5]


def infer_topic_and_audience(title: str, text: str) -> tuple[str, list[str]]:
    haystack = f"{title} {text[:4000]}".casefold()
    for keywords, audience, topic in TOPIC_MAP:
        if any(keyword in haystack for keyword in keywords):
            return topic, audience
    return "általános jogszabályi változások", ["érintett állampolgárok", "vállalkozások", "intézmények"]


def extract_effective_date(section_text: str, issue_date: datetime) -> str:
    sentences = split_sentences(extract_content_body(section_text)[:5000])
    for sentence in sentences:
        if "lép hatályba" in sentence.casefold() or "kell alkalmazni" in sentence.casefold():
            resolved = resolve_relative_date(sentence, issue_date)
            return tidy_text_fragment(resolved or sentence, 420)
    for sentence in sentences:
        if "hatályát veszti" in sentence.casefold():
            return tidy_text_fragment(sentence, 420)
    return "A hatálybalépés nem volt egyértelműen felismerhető az automatikus kivonatból."


def resolve_relative_date(sentence: str, issue_date: datetime) -> str | None:
    lowered = sentence.casefold()
    if "kihirdetését követő napon" in lowered or "kihirdetését követő napon" in lowered:
        absolute = issue_date + timedelta(days=1)
        return f"{sentence} Ez a közlöny {format_hu_date(issue_date)} jelent meg, így a becsült hatálybalépés: {format_hu_date(absolute)}."
    if "kihirdetés napján" in lowered or "kihirdetése napján" in lowered:
        return f"{sentence} Ez a közlöny {format_hu_date(issue_date)} jelent meg, így a becsült hatálybalépés: {format_hu_date(issue_date)}."
    return None


def pick_source_excerpt(section_text: str) -> str:
    candidates = extract_change_points(section_text)
    if candidates:
        return candidates[0]
    intro = extract_intro_sentence(section_text)
    if intro:
        return intro
    compact = tidy_text_fragment(extract_content_body(section_text))
    return compact[:280] + ("..." if len(compact) > 280 else "")


def build_simple_explanation(title: str, topic: str, audience: list[str], change_points: list[str]) -> str:
    first_change = change_points[0] if change_points else title
    affected = ", ".join(audience[:3])
    first_change_clean = tidy_text_fragment(first_change, 220).rstrip(".")
    return (
        f"Egyszerűen: ez a jogszabály a(z) {topic} körét érinti. "
        f"Leginkább {affected} számára fontos, mert {first_change_clean[:220]}."
    )


def build_fallback_analysis(entry: TocEntry, section_text: str, issue_date: datetime) -> dict[str, Any]:
    topic, audience = infer_topic_and_audience(entry.title, section_text)
    intro = extract_intro_sentence(section_text)
    change_points = extract_change_points(section_text)
    effective_date = extract_effective_date(section_text, issue_date)
    summary = intro or f"A jogszabály fő tárgya: {entry.title}."
    explanation_seed = change_points[0] if change_points else entry.title
    if entry.category == "határozat" and len(change_points) > 1:
        explanation_seed = change_points[1]
    if explanation_seed.endswith("Dr.") and len(change_points) > 1:
        explanation_seed = change_points[1]
    warnings: list[str] = []
    checks = [
        f"forrásszöveg hossza: {len(section_text)} karakter",
        f"azonosított módosítási pontok: {len(change_points)}",
        "hatálybalépési mondat felismerve" if "nem volt egyértelműen" not in effective_date else "hatálybalépés nem egyértelmű",
    ]
    if len(section_text) < 500:
        warnings.append("Rövid forrásszöveg: az automatikus elemzés pontatlanabb lehet.")
    if not change_points:
        warnings.append("Nem sikerült tipikus módosító fordulatot találni, ezért a kivonat inkább tartalmi összefoglaló.")
    if "nem volt egyértelműen" in effective_date:
        warnings.append("A hatálybalépés pontos időpontja nem volt gépileg egyértelmű.")
    return {
        "summary": summary,
        "simple_explanation": build_simple_explanation(entry.title, topic, audience, [explanation_seed]),
        "affected_groups": audience,
        "effective_date": effective_date,
        "change_points": change_points,
        "checks": checks,
        "warnings": warnings,
        "source_excerpt": pick_source_excerpt(section_text),
        "topic": topic,
        "ai_used": False,
    }


def strip_code_fence(text: str) -> str:
    fenced = text.strip()
    fenced = re.sub(r"^```(?:json)?\s*", "", fenced)
    fenced = re.sub(r"\s*```$", "", fenced)
    return fenced.strip()


def maybe_run_openai(section_text: str, entry: TocEntry, fallback: dict[str, Any], model: str) -> dict[str, Any]:
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key or OpenAI is None:
        return fallback
    client = OpenAI(api_key=api_key)
    truncated = section_text[:14000]
    prompt = textwrap.dedent(
        f"""
        Elemezd az alábbi magyar jogszabályszöveget.
        Fontos szabályok:
        - Csak a forrásszöveg alapján állíts valamit.
        - Ne adj jogi tanácsot, hanem közérthető értelmezést.
        - Ha valami nem biztos, azt írd a "bizonytalansagok" mezőbe.
        - Tiszta JSON-t adj vissza, markdown és kódkok nélkül.

        Elvárt JSON:
        {{
          "osszefoglalo": "1-2 mondat",
          "lenyegi_valtozasok": ["2-5 bullet rövid mondatként"],
          "egyszeru_magyarazat": "köznyelvi összefoglaló",
          "kire_hathat": ["érintett csoportok"],
          "hatalybalepes": "ha nincs egyértelmű adat, ezt jelezd",
          "bizonytalansagok": ["opcionális lista"]
        }}

        Jogszabály azonosító: {entry.act_id}
        Hivatalos cím: {entry.title}

        Forrásszöveg:
        {truncated}
        """
    ).strip()
    try:
        response = client.responses.create(model=model, input=prompt)
        payload = json.loads(strip_code_fence(response.output_text))
    except Exception as exc:
        fallback = dict(fallback)
        fallback["warnings"] = list(fallback["warnings"]) + [f"OpenAI elemzés sikertelen: {exc}"]
        return fallback
    ai_change_points = [
        normalize_for_json(item)
        for item in payload.get("lenyegi_valtozasok", [])
        if normalize_for_json(str(item))
    ]
    ai_groups = [
        normalize_for_json(item)
        for item in payload.get("kire_hathat", [])
        if normalize_for_json(str(item))
    ]
    ai_warnings = [
        normalize_for_json(item)
        for item in payload.get("bizonytalansagok", [])
        if normalize_for_json(str(item))
    ]
    checks = list(fallback["checks"])
    checks.append(f"OpenAI modell használva: {model}")
    if len(truncated) < len(section_text):
        checks.append("OpenAI bemenet rövidítve a stabil futás érdekében")
    return {
        "summary": normalize_for_json(payload.get("osszefoglalo") or fallback["summary"]),
        "simple_explanation": normalize_for_json(payload.get("egyszeru_magyarazat") or fallback["simple_explanation"]),
        "affected_groups": ai_groups or fallback["affected_groups"],
        "effective_date": normalize_for_json(payload.get("hatalybalepes") or fallback["effective_date"]),
        "change_points": ai_change_points or fallback["change_points"],
        "checks": checks,
        "warnings": dedupe_preserve_order(list(fallback["warnings"]) + ai_warnings),
        "source_excerpt": fallback["source_excerpt"],
        "topic": fallback["topic"],
        "ai_used": True,
    }


def download_pdf(entry: FeedEntry, destination: Path) -> None:
    destination.write_bytes(fetch_bytes(entry.pdf_url))


def extract_pdf_text(pdf_path: Path) -> tuple[str, list[str]]:
    reader = PdfReader(str(pdf_path))
    page_texts: list[str] = []
    for page in reader.pages:
        page_texts.append(page.extract_text() or "")
    return "\n\n".join(page_texts), page_texts


def build_issue_summary(analyses: list[dict[str, Any]]) -> str:
    if not analyses:
        return "Nem sikerült jogszabályokat kinyerni a közlönyből."
    topics = dedupe_preserve_order([analysis["topic"] for analysis in analyses])
    categories = dedupe_preserve_order([analysis["category"] for analysis in analyses])
    return (
        f"A közlönyben {len(analyses)} automatikusan feldolgozott jogszabály szerepel. "
        f"Fő témák: {', '.join(topics[:3])}. "
        f"Típusok: {', '.join(categories)}."
    )


def render_markdown_report(entry: FeedEntry, issue_data: dict[str, Any]) -> str:
    lines = [
        f"# {entry.title} - automatikus összefoglaló",
        "",
        f"- Megjelenés: {format_hu_date(entry.published_at)}",
        f"- Forrásoldal: {entry.link}",
        f"- PDF: {entry.pdf_url}",
        f"- AI mód: {'OpenAI' if issue_data['issue_checks']['ai_enabled'] else 'szabályalapú tartalék mód'}",
        "",
        "## Rövid kép",
        "",
        issue_data["issue_summary"],
        "",
        "## Ellenőrzések",
        "",
    ]
    for check in issue_data["issue_checks"]["checks"]:
        lines.append(f"- {check}")
    if issue_data["issue_checks"]["warnings"]:
        lines.append("")
        lines.append("## Figyelmeztetések")
        lines.append("")
        for warning in issue_data["issue_checks"]["warnings"]:
            lines.append(f"- {warning}")
    for analysis in issue_data["analyses"]:
        lines.extend(
            [
                "",
                f"## {analysis['act_id']}",
                "",
                f"**Cím:** {analysis['title']}",
                "",
                f"**Rövid összefoglaló:** {analysis['summary']}",
                "",
                f"**Egyszerű magyarázat:** {analysis['simple_explanation']}",
                "",
                f"**Kire hathat:** {', '.join(analysis['affected_groups'])}",
                "",
                f"**Hatálybalépés / alkalmazás:** {analysis['effective_date']}",
                "",
                "**Lényegi változások:**",
            ]
        )
        for point in analysis["change_points"]:
            lines.append(f"- {point}")
        lines.extend(["", "**Ellenőrzések:**"])
        for check in analysis["checks"]:
            lines.append(f"- {check}")
        if analysis["warnings"]:
            lines.append("")
            lines.append("**Bizonytalanságok / figyelmeztetések:**")
            for warning in analysis["warnings"]:
                lines.append(f"- {warning}")
        lines.extend(["", "**Forráskivonat:**", "", f"> {analysis['source_excerpt']}"])
    lines.extend(
        [
            "",
            "## Jogi megjegyzés",
            "",
            "Ez egy automatikus, gépi összefoglaló és egyszerűsítés. Hivatalos értelmezéshez és döntés-előkészítéshez mindig nézd meg a teljes közlöny-szöveget is.",
        ]
    )
    return "\n".join(lines).strip() + "\n"


def write_outputs(entry: FeedEntry, issue_data: dict[str, Any]) -> tuple[Path, Path]:
    slug = slug_for_entry(entry)
    markdown_path = OUTPUT_DIR / f"{slug}.md"
    json_path = OUTPUT_DIR / f"{slug}.json"
    markdown_path.write_text(render_markdown_report(entry, issue_data), encoding="utf-8")
    json_path.write_text(json.dumps(issue_data, ensure_ascii=False, indent=2), encoding="utf-8")
    return markdown_path, json_path


def process_issue(entry: FeedEntry, args: argparse.Namespace) -> dict[str, Any]:
    slug = slug_for_entry(entry)
    pdf_path = PDF_DIR / f"{slug}.pdf"
    if not pdf_path.exists() or args.redownload:
        download_pdf(entry, pdf_path)
    full_text, page_texts = extract_pdf_text(pdf_path)
    toc_entries = parse_toc_entries(page_texts[0] if page_texts else "")
    sections = locate_sections(full_text, toc_entries)
    analyses: list[dict[str, Any]] = []
    for toc_entry, section_text in sections[: args.max_acts]:
        fallback = build_fallback_analysis(toc_entry, section_text, entry.published_at)
        analysis = maybe_run_openai(section_text, toc_entry, fallback, args.model) if not args.no_ai else fallback
        analyses.append(
            {
                "act_id": toc_entry.act_id,
                "title": toc_entry.title,
                "category": toc_entry.category,
                **analysis,
            }
        )
    issue_checks = {
        "ai_enabled": bool(os.getenv("OPENAI_API_KEY")) and not args.no_ai and OpenAI is not None,
        "checks": [
            "RSS feed elérhető volt",
            f"PDF letöltve: {pdf_path.name}",
            f"PDF oldalszám: {len(page_texts)}",
            f"kinyert karakterek száma: {len(full_text)}",
            f"tartalomjegyzékből felismert elemek: {len(toc_entries)}",
            f"szegmensekre bontott jogszabályok: {len(sections)}",
            f"feldolgozott jogszabályok: {len(analyses)}",
        ],
        "warnings": [],
    }
    if not toc_entries:
        issue_checks["warnings"].append("A tartalomjegyzék felismerése nem sikerült, ezért lehet, hogy hiányos a kivonat.")
    if not sections:
        issue_checks["warnings"].append("A jogszabály-szegmentálás sikertelen volt.")
    if not analyses:
        issue_checks["warnings"].append("Nem készült részletes jogszabály-összefoglaló.")
    issue_data = {
        "issue": {
            "title": entry.title,
            "guid": entry.guid,
            "link": entry.link,
            "pdf_url": entry.pdf_url,
            "published_at": entry.published_at.isoformat(),
            "year": entry.year,
            "serial": entry.serial,
        },
        "issue_summary": build_issue_summary(analyses),
        "issue_checks": issue_checks,
        "analyses": analyses,
    }
    markdown_path, json_path = write_outputs(entry, issue_data)
    issue_data["files"] = {
        "markdown_report": str(markdown_path),
        "json_report": str(json_path),
        "pdf_cache": str(pdf_path),
    }
    return issue_data


def print_console_summary(issue_data: dict[str, Any]) -> None:
    issue = issue_data["issue"]
    print(f"\n=== {issue['title']} ===")
    print(issue_data["issue_summary"])
    print("Jelentések:")
    print(f"- Markdown: {issue_data['files']['markdown_report']}")
    print(f"- JSON: {issue_data['files']['json_report']}")
    print("")
    for analysis in issue_data["analyses"]:
        print(f"[{analysis['act_id']}] {analysis['title']}")
        print(f"  Osszefoglalo: {analysis['summary']}")
        print(f"  Egyszeruen: {analysis['simple_explanation']}")
        print(f"  Hatalybalepes: {analysis['effective_date']}")
        if analysis["change_points"]:
            print("  Valtozasok:")
            for point in analysis["change_points"]:
                print(f"   - {point}")
        if analysis["warnings"]:
            print("  Figyelmeztetes:")
            for warning in analysis["warnings"]:
                print(f"   - {warning}")
        print("")


def run_scan(args: argparse.Namespace) -> int:
    entries = fetch_feed(limit=args.limit)
    if args.only_new:
        state = load_state(STATE_FILE)
        seen = set(state.get("seen_guids", []))
        entries = [entry for entry in entries if entry.guid not in seen]
    if not entries:
        print("Nincs uj feldolgozhato Magyar Kozlony bejegyzes.")
        return 0
    state = load_state(STATE_FILE)
    seen_guids = set(state.get("seen_guids", []))
    for entry in entries:
        issue_data = process_issue(entry, args)
        print_console_summary(issue_data)
        seen_guids.add(entry.guid)
    state["seen_guids"] = sorted(seen_guids)
    save_state(STATE_FILE, state)
    return 0


def run_watch(args: argparse.Namespace) -> int:
    print(f"Figyeles elinditva. Polling intervallum: {args.interval} masodperc.")
    while True:
        try:
            scan_args = argparse.Namespace(
                limit=args.limit,
                max_acts=args.max_acts,
                no_ai=args.no_ai,
                model=args.model,
                redownload=args.redownload,
                only_new=True,
            )
            run_scan(scan_args)
            time.sleep(args.interval)
        except KeyboardInterrupt:
            print("\nLeallitas felhasznaloi megszakitassal.")
            return 0
        except (HTTPError, URLError, TimeoutError) as exc:
            print(f"Halozati hiba: {exc}")
            time.sleep(args.interval)


def relative_day_label(target_date: datetime.date, today: datetime.date) -> str:
    diff = (target_date - today).days
    if diff == 0:
        return "Ma"
    if diff == 1:
        return "Holnap"
    if diff == -1:
        return "Tegnap"
    if diff < 0:
        return f"{abs(diff)} nappal ezelőtt"
    return f"{diff} nap múlva"


def compact_date_label(target_date: datetime.date) -> str:
    return f"{target_date.year}. {MONTH_NAMES[target_date.month]} {target_date.day}."


def format_iso_datetime_label(value: str) -> str:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return value
    localized = parsed.astimezone(TIMEZONE)
    return f"{compact_date_label(localized.date())} {localized.strftime('%H:%M')}"


def is_blue_theme_text(*parts: Any) -> bool:
    haystack = " ".join(str(part or "") for part in parts).casefold()
    keywords = (
        "adó",
        "adóügyi",
        "adózási",
        "pénzügy",
        "pénzügyi",
        "hitel",
        "bank",
        "járulék",
        "vám",
        "költségvetés",
        "vállalkoz",
        "cég",
        "gazdaság",
    )
    return any(keyword in haystack for keyword in keywords)


def analysis_uses_blue_theme(analysis: dict[str, Any]) -> bool:
    return is_blue_theme_text(
        analysis.get("topic", ""),
        analysis.get("title", ""),
        analysis.get("summary", ""),
        analysis.get("simple_explanation", ""),
    )


def issue_uses_blue_theme(issue_data: dict[str, Any]) -> bool:
    if any(analysis_uses_blue_theme(analysis) for analysis in issue_data.get("analyses", [])):
        return True
    issue = issue_data.get("issue", {})
    return is_blue_theme_text(issue.get("title", ""), issue_data.get("issue_summary", ""))


def build_dashboard_runtime_args(
    *,
    days_back: int = 10,
    days_forward: int = 1,
    feed_limit: int = 40,
    max_acts: int = 5,
    no_ai: bool = False,
    model: str = DEFAULT_MODEL,
    redownload: bool = False,
    cache_seconds: int = 600,
    auto_refresh_seconds: int = 300,
) -> argparse.Namespace:
    return argparse.Namespace(
        days_back=days_back,
        days_forward=days_forward,
        feed_limit=feed_limit,
        max_acts=max_acts,
        no_ai=no_ai,
        model=model,
        redownload=redownload,
        cache_seconds=cache_seconds,
        auto_refresh_seconds=auto_refresh_seconds,
    )


def sort_dashboard_windows(windows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        windows,
        key=lambda window: (
            0 if window["offset_days"] <= 0 else 1,
            abs(window["offset_days"]) if window["offset_days"] <= 0 else window["offset_days"],
        ),
    )


def build_dashboard_windows(
    args: argparse.Namespace,
    days_back: int = 10,
    days_forward: int = 1,
    feed_limit: int = 40,
) -> dict[str, Any]:
    today = datetime.now(TIMEZONE).date()
    start_date = today - timedelta(days=days_back)
    end_date = today + timedelta(days=days_forward)
    entries = fetch_feed(limit=feed_limit)
    entries_by_date: dict[Any, list[FeedEntry]] = {}
    for entry in entries:
        published_date = entry.published_at.astimezone(TIMEZONE).date()
        if start_date <= published_date <= end_date:
            entries_by_date.setdefault(published_date, []).append(entry)

    windows: list[dict[str, Any]] = []
    current_date = start_date
    while current_date <= end_date:
        day_entries = sorted(
            entries_by_date.get(current_date, []),
            key=lambda item: item.published_at,
            reverse=True,
        )
        processed_entries: list[dict[str, Any]] = []
        for entry in day_entries:
            try:
                issue_data = process_issue(entry, args)
                processed_entries.append(issue_data)
            except Exception as exc:
                processed_entries.append(
                    {
                        "issue": {
                            "title": entry.title,
                            "link": entry.link,
                            "pdf_url": entry.pdf_url,
                            "published_at": entry.published_at.isoformat(),
                        },
                        "issue_summary": "A közlöny letöltése vagy feldolgozása közben hiba történt.",
                        "issue_checks": {
                            "ai_enabled": False,
                            "checks": [],
                            "warnings": [str(exc)],
                        },
                        "analyses": [],
                    }
                )
        windows.append(
            {
                "date": current_date.isoformat(),
                "date_label": compact_date_label(current_date),
                "relative_label": relative_day_label(current_date, today),
                "offset_days": (current_date - today).days,
                "is_today": current_date == today,
                "is_tomorrow": current_date == today + timedelta(days=1),
                "entries": processed_entries,
            }
        )
        current_date += timedelta(days=1)

    windows = sort_dashboard_windows(windows)

    generated_at = datetime.now(TIMEZONE)
    return {
        "generated_at": generated_at.isoformat(),
        "generated_at_label": f"{compact_date_label(generated_at.date())} {generated_at.strftime('%H:%M')}",
        "today": today.isoformat(),
        "windows": windows,
    }


def get_dashboard_payload(args: argparse.Namespace, force_refresh: bool = False) -> dict[str, Any]:
    cached_at = _DASHBOARD_CACHE.get("generated_at")
    cached_payload = _DASHBOARD_CACHE.get("payload")
    if (
        not force_refresh
        and cached_at is not None
        and cached_payload is not None
        and time.time() - cached_at < args.cache_seconds
    ):
        return cached_payload
    payload = build_dashboard_windows(
        args=args,
        days_back=args.days_back,
        days_forward=args.days_forward,
        feed_limit=args.feed_limit,
    )
    _DASHBOARD_CACHE["generated_at"] = time.time()
    _DASHBOARD_CACHE["payload"] = payload
    return payload


def render_dashboard_html(payload: dict[str, Any]) -> str:
    total_issues = sum(len(window["entries"]) for window in payload["windows"])
    total_days_with_issue = sum(1 for window in payload["windows"] if window["entries"])
    cards: list[str] = []
    for window in payload["windows"]:
        if window["entries"]:
            issue_blocks: list[str] = []
            for issue_data in window["entries"]:
                issue = issue_data["issue"]
                analyses = issue_data["analyses"]
                analysis_items = []
                for analysis in analyses[:5]:
                    analysis_items.append(
                        f"""
                        <li>
                          <strong>{html.escape(analysis['act_id'])}</strong> - {html.escape(analysis['title'])}<br>
                          <span class="muted">{html.escape(analysis['simple_explanation'])}</span><br>
                          <span class="mini">Hatály / alkalmazás: {html.escape(analysis['effective_date'])}</span>
                        </li>
                        """
                    )
                warnings_html = ""
                warnings = issue_data["issue_checks"].get("warnings", [])
                if warnings:
                    warnings_html = (
                        '<div class="notice warn"><strong>Figyelmeztetés:</strong> '
                        + html.escape(" | ".join(warnings[:3]))
                        + "</div>"
                    )
                issue_blocks.append(
                    f"""
                    <div class="issue-card">
                      <div class="issue-top">
                        <div>
                          <div class="issue-title">{html.escape(issue['title'])}</div>
                          <div class="issue-meta">{html.escape(issue.get('published_at', ''))}</div>
                        </div>
                        <a class="source-link" href="{html.escape(issue['link'])}" target="_blank" rel="noreferrer">Forrás</a>
                      </div>
                      <p>{html.escape(issue_data['issue_summary'])}</p>
                      {warnings_html}
                      <div class="section-head">Részletes összefoglaló</div>
                      <ul class="act-list">
                        {''.join(analysis_items) or '<li>Nincs részletesen felismerhető jogszabály.</li>'}
                      </ul>
                    </div>
                    """
                )
            content = "".join(issue_blocks)
        else:
            future_note = ""
            if window["is_tomorrow"]:
                future_note = (
                    "<p class='muted'>Ha holnap megjelenik új Magyar Közlöny, itt automatikusan meg fog jelenni a következő megnyitáskor vagy frissítéskor.</p>"
                )
            content = (
                "<div class='empty-state'>"
                "<strong>Nincs ehhez a dátumhoz talált Magyar Közlöny a feedben.</strong>"
                f"{future_note}"
                "</div>"
            )
        cards.append(
            f"""
            <section class="day-card{' today' if window['is_today'] else ''}{' tomorrow' if window['is_tomorrow'] else ''}">
              <div class="day-head">
                <div>
                  <div class="day-kicker">{html.escape(window['relative_label'])}</div>
                  <h2>{html.escape(window['date_label'])}</h2>
                </div>
                <div class="count-pill">{len(window['entries'])} közlöny</div>
              </div>
              {content}
            </section>
            """
        )

    return f"""<!DOCTYPE html>
<html lang="hu">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Magyar Közlöny Dashboard</title>
  <style>
    :root {{
      --bg: #f3efe6;
      --paper: #fffdf8;
      --ink: #1f2937;
      --muted: #5b6470;
      --line: #ddd3c2;
      --accent: #9a3412;
      --accent-soft: #fde7d8;
      --today: #ecfdf5;
      --tomorrow: #eff6ff;
      --shadow: 0 18px 40px rgba(31, 41, 55, 0.08);
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: Georgia, "Times New Roman", serif;
      color: var(--ink);
      background:
        radial-gradient(circle at top right, rgba(154, 52, 18, 0.09), transparent 20%),
        radial-gradient(circle at bottom left, rgba(180, 83, 9, 0.07), transparent 24%),
        var(--bg);
    }}
    .wrap {{ max-width: 1280px; margin: 0 auto; padding: 26px 18px 40px; }}
    .hero, .stat, .day-card {{
      background: var(--paper);
      border: 1px solid var(--line);
      border-radius: 22px;
      box-shadow: var(--shadow);
    }}
    .hero {{ padding: 28px; margin-bottom: 20px; }}
    .eyebrow {{
      display: inline-block;
      padding: 6px 12px;
      border-radius: 999px;
      background: var(--accent-soft);
      color: var(--accent);
      font-size: 12px;
      font-weight: bold;
      letter-spacing: .06em;
      text-transform: uppercase;
    }}
    h1 {{ margin: 14px 0 10px; font-size: clamp(30px, 4vw, 50px); line-height: 1.1; }}
    h2 {{ margin: 0; font-size: 24px; line-height: 1.15; }}
    p {{ margin: 0 0 12px; }}
    .lead {{ max-width: 900px; color: var(--muted); font-size: 18px; }}
    .toolbar {{
      margin-top: 18px;
      display: flex;
      gap: 12px;
      flex-wrap: wrap;
      align-items: center;
    }}
    .button {{
      display: inline-block;
      padding: 10px 14px;
      border-radius: 999px;
      text-decoration: none;
      background: var(--accent);
      color: #fff;
      font-weight: bold;
    }}
    .button.secondary {{
      background: #fff;
      color: var(--ink);
      border: 1px solid var(--line);
    }}
    .muted {{ color: var(--muted); }}
    .stats {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
      gap: 16px;
      margin-bottom: 20px;
    }}
    .stat {{ padding: 18px 20px; }}
    .stat .value {{ font-size: 30px; font-weight: bold; margin-bottom: 6px; }}
    .days {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(300px, 1fr));
      gap: 16px;
    }}
    .day-card {{ padding: 20px; }}
    .day-card.today {{ background: linear-gradient(180deg, var(--today), var(--paper)); }}
    .day-card.tomorrow {{ background: linear-gradient(180deg, var(--tomorrow), var(--paper)); }}
    .day-head {{
      display: flex;
      justify-content: space-between;
      gap: 10px;
      align-items: flex-start;
      margin-bottom: 14px;
    }}
    .day-kicker {{
      font-size: 12px;
      font-weight: bold;
      letter-spacing: .06em;
      text-transform: uppercase;
      color: var(--accent);
      margin-bottom: 6px;
    }}
    .count-pill {{
      border: 1px solid var(--line);
      border-radius: 999px;
      padding: 7px 10px;
      font-size: 13px;
      background: #fff;
      white-space: nowrap;
    }}
    .issue-card {{
      border-top: 1px solid var(--line);
      padding-top: 14px;
      margin-top: 14px;
    }}
    .issue-top {{
      display: flex;
      justify-content: space-between;
      gap: 12px;
      align-items: flex-start;
      margin-bottom: 10px;
    }}
    .issue-title {{ font-size: 18px; font-weight: bold; }}
    .issue-meta {{ font-size: 13px; color: var(--muted); }}
    .source-link {{
      color: var(--accent);
      text-decoration: none;
      font-size: 14px;
      font-weight: bold;
    }}
    .section-head {{
      font-size: 13px;
      font-weight: bold;
      letter-spacing: .04em;
      text-transform: uppercase;
      color: var(--accent);
      margin: 14px 0 8px;
    }}
    .notice {{
      border-radius: 14px;
      padding: 10px 12px;
      font-size: 14px;
      margin: 10px 0;
    }}
    .notice.warn {{
      background: #fff4e5;
      border: 1px solid #f5d0a9;
      color: #92400e;
    }}
    .act-list {{ margin: 0 0 0 18px; padding: 0; }}
    .act-list li + li {{ margin-top: 10px; }}
    .mini {{ font-size: 13px; color: var(--muted); }}
    .empty-state {{
      border-top: 1px solid var(--line);
      padding-top: 14px;
      color: var(--muted);
    }}
    @media (max-width: 720px) {{
      .issue-top, .day-head {{
        flex-direction: column;
      }}
    }}
  </style>
</head>
<body>
  <div class="wrap">
    <section class="hero">
      <div class="eyebrow">Magyar Közlöny élő böngészős nézet</div>
      <h1>Elmúlt 7 nap, ma és holnap egy helyen</h1>
      <p class="lead">
        Minden dátum külön ablakban jelenik meg. Megnyitáskor a rendszer újra megnézi a Magyar Közlöny feedjét, és a talált számokat ugyanúgy elemzi és összefoglalja. Ha holnap nyitod meg, a holnap megjelenő közlöny a saját napi ablakában ugyanígy meg fog jelenni.
      </p>
      <div class="toolbar">
        <a class="button" href="/?refresh=1">Frissítés most</a>
        <a class="button secondary" href="https://www.magyarkozlony.hu/" target="_blank" rel="noreferrer">Forrás megnyitása</a>
        <span class="muted">Utolsó generálás: {html.escape(payload['generated_at_label'])}</span>
      </div>
    </section>

    <section class="stats">
      <div class="stat">
        <div class="value">{len(payload['windows'])}</div>
        <div class="muted">dátumablak</div>
      </div>
      <div class="stat">
        <div class="value">{total_days_with_issue}</div>
        <div class="muted">nap, ahol találtunk közlönyt</div>
      </div>
      <div class="stat">
        <div class="value">{total_issues}</div>
        <div class="muted">feldolgozott közlönyszám</div>
      </div>
    </section>

    <section class="days">
      {''.join(cards)}
    </section>
  </div>
</body>
</html>
"""


def render_dashboard_html_modern(payload: dict[str, Any], auto_refresh_seconds: int) -> str:
    total_issues = sum(len(window["entries"]) for window in payload["windows"])
    total_days_with_issue = sum(1 for window in payload["windows"] if window["entries"])
    total_acts = sum(len(issue_data["analyses"]) for window in payload["windows"] for issue_data in window["entries"])
    cards: list[str] = []
    for window in payload["windows"]:
        total_day_acts = sum(len(issue_data["analyses"]) for issue_data in window["entries"])
        warning_count = sum(len(issue_data["issue_checks"].get("warnings", [])) for issue_data in window["entries"])
        if window["entries"]:
            issue_blocks: list[str] = []
            for issue_data in window["entries"]:
                issue = issue_data["issue"]
                analyses = issue_data["analyses"]
                issue_theme_class = " finance-theme" if issue_uses_blue_theme(issue_data) else ""
                analysis_items = []
                for analysis in analyses[:5]:
                    category_label = analysis.get("category", "jogszabály")
                    analysis_theme_class = " finance-theme" if analysis_uses_blue_theme(analysis) else ""
                    warning_badge = ""
                    if analysis.get("warnings"):
                        warning_badge = '<span class="analysis-chip chip-warn">bizonytalan pontok</span>'
                    analysis_items.append(
                        f"""
                        <li class="analysis-item{analysis_theme_class}">
                          <div class="analysis-top">
                            <span class="analysis-id">{html.escape(analysis['act_id'])}</span>
                            <div class="analysis-chips">
                              <span class="analysis-chip">{html.escape(category_label)}</span>
                              {warning_badge}
                            </div>
                          </div>
                          <div class="analysis-title">{html.escape(analysis['title'])}</div>
                          <div class="analysis-copy">{html.escape(analysis['simple_explanation'])}</div>
                          <div class="analysis-meta">Hatály / alkalmazás: {html.escape(analysis['effective_date'])}</div>
                        </li>
                        """
                    )
                warnings_html = ""
                warnings = issue_data["issue_checks"].get("warnings", [])
                if warnings:
                    warnings_html = (
                        '<div class="notice warn"><strong>Figyelmeztetés:</strong> '
                        + html.escape(" | ".join(warnings[:3]))
                        + "</div>"
                    )
                ai_label = "OpenAI elemzés" if issue_data["issue_checks"].get("ai_enabled") else "Szabályalapú elemzés"
                issue_blocks.append(
                    f"""
                    <div class="issue-card{issue_theme_class}">
                      <div class="issue-top">
                        <div>
                          <div class="issue-title">{html.escape(issue['title'])}</div>
                          <div class="issue-meta">{html.escape(format_iso_datetime_label(issue.get('published_at', '')))}</div>
                        </div>
                        <div class="issue-actions">
                          <span class="mode-pill">{html.escape(ai_label)}</span>
                          <a class="source-link" href="{html.escape(issue['link'])}" target="_blank" rel="noreferrer">Forrás</a>
                        </div>
                      </div>
                      <p class="issue-summary">{html.escape(issue_data['issue_summary'])}</p>
                      {warnings_html}
                      <div class="section-head">Részletes összefoglaló</div>
                      <ul class="act-list">
                        {''.join(analysis_items) or '<li class="analysis-item">Nincs részletesen felismerhető jogszabály.</li>'}
                      </ul>
                    </div>
                    """
                )
            content = "".join(issue_blocks)
        else:
            future_note = ""
            if window["is_tomorrow"]:
                future_note = (
                    "<p class='muted'>Ha holnap megjelenik új Magyar Közlöny, itt automatikusan meg fog jelenni a következő megnyitáskor vagy frissítéskor.</p>"
                )
            content = (
                "<div class='empty-state'>"
                "<strong>Nincs ehhez a dátumhoz talált Magyar Közlöny a feedben.</strong>"
                f"{future_note}"
                "</div>"
            )
        window_type = "Normál nap"
        if window["is_today"]:
            window_type = "Mai ablak"
        elif window["is_tomorrow"]:
            window_type = "Holnapi ablak"
        cards.append(
            f"""
            <section class="day-card{' today' if window['is_today'] else ''}{' tomorrow' if window['is_tomorrow'] else ''}">
              <div class="day-accent"></div>
              <div class="day-head">
                <div class="day-title">
                  <div class="day-kicker">{html.escape(window['relative_label'])}</div>
                  <h2>{html.escape(window['date_label'])}</h2>
                  <div class="day-type">{html.escape(window_type)}</div>
                </div>
                <div class="day-stats">
                  <div class="count-pill">{len(window['entries'])} közlöny</div>
                  <div class="count-pill subtle">{total_day_acts} jogszabály</div>
                  <div class="count-pill subtle">{warning_count} figyelmeztetés</div>
                </div>
              </div>
              {content}
            </section>
            """
        )

    return f"""<!DOCTYPE html>
<html lang="hu">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Magyar Közlöny Dashboard</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Fraunces:opsz,wght@9..144,600;9..144,700&family=Manrope:wght@400;500;600;700;800&display=swap" rel="stylesheet">
  <style>
    :root {{
      --bg: #f3ede0;
      --paper: rgba(255, 252, 247, 0.86);
      --ink: #16202a;
      --muted: #5d6975;
      --line: rgba(160, 121, 83, 0.18);
      --accent: #ac4319;
      --accent-2: #f59e0b;
      --finance: #1d4ed8;
      --finance-deep: #1e3a8a;
      --finance-soft: rgba(59, 130, 246, 0.10);
      --finance-line: rgba(59, 130, 246, 0.24);
      --shadow: 0 18px 44px rgba(16, 24, 40, 0.09);
      --shadow-soft: 0 10px 24px rgba(16, 24, 40, 0.06);
      --today: rgba(223, 255, 238, 0.76);
      --tomorrow: rgba(232, 241, 255, 0.84);
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      min-height: 100vh;
      font-family: "Manrope", "Segoe UI", sans-serif;
      color: var(--ink);
      background:
        linear-gradient(125deg, rgba(255, 255, 255, 0.5), transparent 35%),
        radial-gradient(circle at top right, rgba(172, 67, 25, 0.14), transparent 18%),
        radial-gradient(circle at bottom left, rgba(245, 158, 11, 0.12), transparent 24%),
        var(--bg);
    }}
    body::before {{
      content: "";
      position: fixed;
      inset: 0;
      pointer-events: none;
      background-image:
        linear-gradient(rgba(172, 67, 25, 0.04) 1px, transparent 1px),
        linear-gradient(90deg, rgba(172, 67, 25, 0.04) 1px, transparent 1px);
      background-size: 34px 34px;
      mask-image: radial-gradient(circle at center, black 40%, transparent 82%);
      opacity: 0.4;
    }}
    .wrap {{
      max-width: 1400px;
      margin: 0 auto;
      padding: 28px 18px 44px;
      position: relative;
    }}
    .hero, .stat, .day-card {{
      background: var(--paper);
      border: 1px solid var(--line);
      border-radius: 28px;
      box-shadow: var(--shadow);
      backdrop-filter: blur(14px);
      -webkit-backdrop-filter: blur(14px);
    }}
    .hero {{
      position: relative;
      overflow: hidden;
      padding: 34px;
      margin-bottom: 24px;
    }}
    .hero::after {{
      content: "";
      position: absolute;
      width: 280px;
      height: 280px;
      top: -120px;
      right: -90px;
      border-radius: 50%;
      background: radial-gradient(circle, rgba(245, 158, 11, 0.24), transparent 68%);
      pointer-events: none;
    }}
    .eyebrow {{
      display: inline-block;
      padding: 7px 14px;
      border-radius: 999px;
      background: linear-gradient(90deg, rgba(172, 67, 25, 0.14), rgba(245, 158, 11, 0.14));
      color: var(--accent);
      font-size: 12px;
      font-weight: 800;
      letter-spacing: .08em;
      text-transform: uppercase;
    }}
    h1 {{
      margin: 16px 0 12px;
      font-family: "Fraunces", Georgia, serif;
      font-size: clamp(36px, 4.9vw, 64px);
      line-height: .98;
      letter-spacing: -.03em;
      max-width: 920px;
    }}
    h2 {{
      margin: 0;
      font-family: "Fraunces", Georgia, serif;
      font-size: 28px;
      line-height: 1.02;
      letter-spacing: -.02em;
    }}
    p {{ margin: 0 0 12px; }}
    .lead {{
      max-width: 860px;
      color: var(--muted);
      font-size: 18px;
      line-height: 1.75;
      position: relative;
      z-index: 1;
    }}
    .hero-band {{
      display: flex;
      flex-wrap: wrap;
      gap: 10px;
      margin-top: 18px;
      position: relative;
      z-index: 1;
    }}
    .band-chip {{
      padding: 9px 13px;
      border-radius: 999px;
      background: rgba(255, 255, 255, 0.72);
      border: 1px solid var(--line);
      box-shadow: var(--shadow-soft);
      font-size: 13px;
      font-weight: 700;
    }}
    .toolbar {{
      display: flex;
      flex-wrap: wrap;
      gap: 12px;
      align-items: center;
      margin-top: 22px;
      position: relative;
      z-index: 1;
    }}
    .button {{
      display: inline-block;
      padding: 11px 16px;
      border-radius: 999px;
      text-decoration: none;
      background: linear-gradient(135deg, var(--accent), #cf5f24);
      color: #fff;
      font-weight: 800;
      box-shadow: 0 10px 24px rgba(172, 67, 25, 0.22);
    }}
    .button.secondary {{
      background: rgba(255, 255, 255, 0.82);
      color: var(--ink);
      border: 1px solid var(--line);
      box-shadow: none;
    }}
    .muted {{ color: var(--muted); }}
    .auto-refresh-indicator {{
      display: inline-flex;
      align-items: center;
      gap: 8px;
      padding: 9px 13px;
      border-radius: 999px;
      background: rgba(255, 255, 255, 0.78);
      border: 1px solid var(--line);
      box-shadow: var(--shadow-soft);
      font-size: 13px;
      font-weight: 700;
      color: var(--muted);
    }}
    .auto-refresh-dot {{
      width: 10px;
      height: 10px;
      border-radius: 50%;
      background: #16a34a;
      box-shadow: 0 0 0 6px rgba(22, 163, 74, 0.12);
      flex: 0 0 auto;
    }}
    .stats {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(230px, 1fr));
      gap: 18px;
      margin-bottom: 24px;
    }}
    .stat {{
      position: relative;
      overflow: hidden;
      padding: 20px 22px;
    }}
    .stat::after {{
      content: "";
      position: absolute;
      inset: auto -40px -60px auto;
      width: 160px;
      height: 160px;
      background: radial-gradient(circle, rgba(245, 158, 11, 0.14), transparent 70%);
      pointer-events: none;
    }}
    .stat .label {{
      font-size: 12px;
      font-weight: 800;
      letter-spacing: .08em;
      text-transform: uppercase;
      color: var(--muted);
      margin-bottom: 10px;
    }}
    .stat .value {{
      font-family: "Fraunces", Georgia, serif;
      font-size: 36px;
      line-height: 1;
      font-weight: 700;
      margin-bottom: 8px;
    }}
    .days {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(340px, 1fr));
      gap: 18px;
    }}
    .day-card {{
      position: relative;
      overflow: hidden;
      padding: 24px;
      background: linear-gradient(180deg, rgba(255,255,255,0.72), rgba(255,252,247,0.92));
    }}
    .day-card.today {{
      background: linear-gradient(180deg, var(--today), rgba(255,252,247,0.95));
    }}
    .day-card.tomorrow {{
      background: linear-gradient(180deg, var(--tomorrow), rgba(255,252,247,0.95));
    }}
    .day-accent {{
      position: absolute;
      inset: 0 auto 0 0;
      width: 7px;
      background: linear-gradient(180deg, var(--accent), var(--accent-2));
      border-radius: 28px 0 0 28px;
    }}
    .day-head {{
      display: flex;
      justify-content: space-between;
      gap: 14px;
      align-items: flex-start;
      margin-bottom: 16px;
      padding-left: 8px;
    }}
    .day-title {{
      max-width: 70%;
    }}
    .day-kicker {{
      font-size: 12px;
      font-weight: 800;
      letter-spacing: .08em;
      text-transform: uppercase;
      color: var(--accent);
      margin-bottom: 8px;
    }}
    .day-type {{
      display: inline-block;
      margin-top: 10px;
      font-size: 13px;
      font-weight: 700;
      color: var(--muted);
    }}
    .day-stats {{
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      justify-content: flex-end;
    }}
    .count-pill {{
      border: 1px solid var(--line);
      border-radius: 999px;
      padding: 8px 11px;
      font-size: 13px;
      font-weight: 700;
      background: rgba(255, 255, 255, 0.82);
      white-space: nowrap;
      box-shadow: var(--shadow-soft);
    }}
    .count-pill.subtle {{
      color: var(--muted);
    }}
    .issue-card {{
      border-top: 1px solid rgba(160, 121, 83, 0.18);
      padding-top: 16px;
      margin-top: 16px;
    }}
    .issue-card.finance-theme {{
      border-top-color: var(--finance-line);
    }}
    .issue-top {{
      display: flex;
      justify-content: space-between;
      gap: 14px;
      align-items: flex-start;
      margin-bottom: 12px;
    }}
    .issue-actions {{
      display: flex;
      flex-direction: column;
      align-items: flex-end;
      gap: 8px;
    }}
    .issue-title {{
      font-size: 19px;
      font-weight: 800;
      line-height: 1.35;
      max-width: 48ch;
    }}
    .issue-meta {{
      font-size: 13px;
      color: var(--muted);
    }}
    .mode-pill {{
      display: inline-block;
      padding: 6px 10px;
      border-radius: 999px;
      background: rgba(22, 32, 42, 0.06);
      border: 1px solid rgba(22, 32, 42, 0.08);
      font-size: 12px;
      font-weight: 800;
      color: var(--muted);
    }}
    .source-link {{
      color: var(--accent);
      text-decoration: none;
      font-size: 14px;
      font-weight: 800;
    }}
    .issue-card.finance-theme .issue-title,
    .issue-card.finance-theme .issue-summary,
    .issue-card.finance-theme .section-head,
    .issue-card.finance-theme .source-link {{
      color: var(--finance-deep);
    }}
    .issue-card.finance-theme .mode-pill {{
      color: var(--finance-deep);
      border-color: var(--finance-line);
      background: var(--finance-soft);
    }}
    .issue-summary {{
      font-size: 15px;
      line-height: 1.75;
    }}
    .section-head {{
      font-size: 13px;
      font-weight: 800;
      letter-spacing: .08em;
      text-transform: uppercase;
      color: var(--accent);
      margin: 16px 0 10px;
    }}
    .notice {{
      border-radius: 16px;
      padding: 11px 13px;
      font-size: 14px;
      margin: 10px 0;
    }}
    .notice.warn {{
      background: rgba(255, 244, 229, 0.85);
      border: 1px solid #f5d0a9;
      color: #92400e;
    }}
    .act-list {{
      list-style: none;
      margin: 0;
      padding: 0;
      display: grid;
      gap: 12px;
    }}
    .analysis-item {{
      border: 1px solid rgba(160, 121, 83, 0.16);
      background: rgba(255, 255, 255, 0.68);
      border-radius: 18px;
      padding: 14px;
      box-shadow: var(--shadow-soft);
    }}
    .analysis-item.finance-theme {{
      border-color: var(--finance-line);
      background: linear-gradient(180deg, var(--finance-soft), rgba(255, 255, 255, 0.78));
    }}
    .analysis-top {{
      display: flex;
      justify-content: space-between;
      gap: 10px;
      align-items: center;
      margin-bottom: 8px;
    }}
    .analysis-id {{
      font-size: 13px;
      font-weight: 800;
      color: var(--accent);
    }}
    .analysis-item.finance-theme .analysis-id,
    .analysis-item.finance-theme .analysis-title,
    .analysis-item.finance-theme .analysis-copy,
    .analysis-item.finance-theme .analysis-meta {{
      color: var(--finance-deep);
    }}
    .analysis-chips {{
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
      justify-content: flex-end;
    }}
    .analysis-chip {{
      display: inline-block;
      padding: 5px 8px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 800;
      background: rgba(172, 67, 25, 0.08);
      color: var(--accent);
    }}
    .analysis-item.finance-theme .analysis-chip {{
      background: var(--finance-soft);
      color: var(--finance-deep);
    }}
    .analysis-chip.chip-warn {{
      background: rgba(217, 119, 6, 0.12);
      color: #9a5d08;
    }}
    .analysis-title {{
      font-size: 15px;
      font-weight: 800;
      line-height: 1.45;
      margin-bottom: 8px;
    }}
    .analysis-copy {{
      font-size: 14px;
      line-height: 1.7;
      color: var(--muted);
      margin-bottom: 8px;
    }}
    .analysis-meta {{
      font-size: 13px;
      line-height: 1.6;
      color: var(--ink);
    }}
    .empty-state {{
      border: 1px dashed rgba(160, 121, 83, 0.34);
      background: rgba(255, 255, 255, 0.55);
      border-radius: 20px;
      padding: 18px;
      color: var(--muted);
    }}
    @media (max-width: 720px) {{
      .issue-top, .day-head {{
        flex-direction: column;
      }}
      .issue-actions {{
        align-items: flex-start;
      }}
      .day-title {{
        max-width: none;
      }}
      .day-stats {{
        justify-content: flex-start;
      }}
      .analysis-top {{
        flex-direction: column;
        align-items: flex-start;
      }}
    }}
  </style>
</head>
<body>
  <div class="wrap">
    <section class="hero">
      <div class="eyebrow">Magyar Közlöny élő böngészős nézet</div>
      <h1>Elmúlt 10 nap, ma és holnap külön ablakokban</h1>
      <p class="lead">
        Minden dátum saját kártyaablakot kap. Megnyitáskor a rendszer újra lekéri a Magyar Közlöny feedjét, majd a talált számokat automatikusan elemzi és összefoglalja. Ha holnap nyitod meg, a holnap megjelenő közlöny a saját napi ablakában ugyanígy meg fog jelenni.
      </p>
      <div class="hero-band">
        <span class="band-chip">10 nap visszanézés</span>
        <span class="band-chip">mai nap kiemelve</span>
        <span class="band-chip">holnapi hely fenntartva</span>
        <span class="band-chip">automatikus friss feed-ellenőrzés</span>
      </div>
      <div class="toolbar">
        <a class="button" href="/?refresh=1">Frissítés most</a>
        <a class="button secondary" href="https://www.magyarkozlony.hu/" target="_blank" rel="noreferrer">Forrás megnyitása</a>
        <span class="auto-refresh-indicator"><span class="auto-refresh-dot"></span><span id="auto-refresh-label">Automatikus frissítés {auto_refresh_seconds} mp múlva</span></span>
        <span class="muted">Utolsó generálás: {html.escape(payload['generated_at_label'])}</span>
      </div>
    </section>

    <section class="stats">
      <div class="stat">
        <div class="label">Időablakok</div>
        <div class="value">{len(payload['windows'])}</div>
        <div class="muted">dátumkártya látható egyszerre</div>
      </div>
      <div class="stat">
        <div class="label">Aktív napok</div>
        <div class="value">{total_days_with_issue}</div>
        <div class="muted">nap, ahol találtunk közlönyt</div>
      </div>
      <div class="stat">
        <div class="label">Közlönyszámok</div>
        <div class="value">{total_issues}</div>
        <div class="muted">feldolgozott hivatalos lap</div>
      </div>
      <div class="stat">
        <div class="label">Jogszabályok</div>
        <div class="value">{total_acts}</div>
        <div class="muted">kiemelt és röviden egyszerűsített elem</div>
      </div>
    </section>

    <section class="days">
      {''.join(cards)}
    </section>
  </div>
  <script>
    (() => {{
      const refreshSeconds = {auto_refresh_seconds};
      const label = document.getElementById("auto-refresh-label");
      if (!refreshSeconds || refreshSeconds <= 0) {{
        if (label) {{
          label.textContent = "Automatikus frissítés kikapcsolva";
        }}
        return;
      }}

      const formatRemaining = (seconds) => {{
        const mins = Math.floor(seconds / 60);
        const secs = seconds % 60;
        if (mins > 0) {{
          return `${{mins}}p ${{String(secs).padStart(2, "0")}}mp`;
        }}
        return `${{secs}} mp`;
      }};

      let remaining = refreshSeconds;
      const updateLabel = () => {{
        if (!label) {{
          return;
        }}
        label.textContent = `Automatikus frissítés ${{formatRemaining(remaining)}} múlva`;
      }};

      updateLabel();
      window.setInterval(() => {{
        remaining -= 1;
        if (remaining <= 0) {{
          const nextUrl = new URL(window.location.href);
          nextUrl.searchParams.set("refresh", "1");
          nextUrl.searchParams.set("_ts", Date.now().toString());
          window.location.replace(nextUrl.toString());
          return;
        }}
        updateLabel();
      }}, 1000);
    }})();
  </script>
</body>
</html>
"""


def run_dashboard_server(args: argparse.Namespace) -> int:
    dashboard_args = build_dashboard_runtime_args(
        days_back=args.days_back,
        days_forward=args.days_forward,
        feed_limit=args.feed_limit,
        max_acts=args.max_acts,
        no_ai=args.no_ai,
        model=args.model,
        redownload=args.redownload,
        cache_seconds=args.cache_seconds,
        auto_refresh_seconds=args.auto_refresh_seconds,
    )

    class DashboardHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path != "/":
                self.send_error(404, "Nincs ilyen oldal.")
                return
            query = parse_qs(parsed.query)
            try:
                payload = get_dashboard_payload(dashboard_args, force_refresh="refresh" in query)
                page = render_dashboard_html_modern(payload, dashboard_args.auto_refresh_seconds).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(page)))
                self.end_headers()
                self.wfile.write(page)
            except Exception as exc:
                body = (
                    "<html><body><h1>Hiba történt</h1><p>"
                    + html.escape(str(exc))
                    + "</p></body></html>"
                ).encode("utf-8")
                self.send_response(500)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        def log_message(self, fmt: str, *args: Any) -> None:
            print(f"[dashboard] {self.address_string()} - {fmt % args}")

    server = ThreadingHTTPServer((args.host, args.port), DashboardHandler)
    url = f"http://{args.host}:{args.port}/"
    print(f"Dashboard indul: {url}")
    print("A böngésző megnyílik. A leállításhoz zárd be ezt az ablakot vagy nyomj Ctrl+C.")
    if args.open_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nLeállítás felhasználói megszakítással.")
    finally:
        server.server_close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Magyar Kozlony figyelo es automatikus osszefoglalo.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    scan = subparsers.add_parser("scan", help="A legfrissebb kozlonyok feldolgozasa.")
    scan.add_argument("--limit", type=int, default=1, help="Hany RSS bejegyzest dolgozzon fel.")
    scan.add_argument("--max-acts", type=int, default=10, help="Kozlonyonkent legfeljebb ennyi jogszabaly reszletes elemzese.")
    scan.add_argument("--no-ai", action="store_true", help="OpenAI nelkul, csak szabalyalapu modban fusson.")
    scan.add_argument("--model", default=DEFAULT_MODEL, help="OpenAI modell neve, ha van API kulcs.")
    scan.add_argument("--redownload", action="store_true", help="Mindig toltse le ujra a PDF-et.")
    scan.add_argument("--only-new", action="store_true", help="Csak a korabban nem latott RSS elemeket dolgozza fel.")

    watch = subparsers.add_parser("watch", help="Folyamatos figyeles.")
    watch.add_argument("--interval", type=int, default=900, help="Polling intervallum masodpercben.")
    watch.add_argument("--limit", type=int, default=3, help="Ennyi friss RSS elemet nezzen koronkent.")
    watch.add_argument("--max-acts", type=int, default=10, help="Kozlonyonkent legfeljebb ennyi jogszabaly reszletes elemzese.")
    watch.add_argument("--no-ai", action="store_true", help="OpenAI nelkul, csak szabalyalapu modban fusson.")
    watch.add_argument("--model", default=DEFAULT_MODEL, help="OpenAI modell neve, ha van API kulcs.")
    watch.add_argument("--redownload", action="store_true", help="Mindig toltse le ujra a PDF-et.")

    dashboard = subparsers.add_parser("dashboard", help="Bongeszos, dinamikus 10 napos + holnapi nezet.")
    dashboard.add_argument("--host", default="127.0.0.1", help="A helyi webserver cime.")
    dashboard.add_argument("--port", type=int, default=8788, help="A helyi webserver portja.")
    dashboard.add_argument("--days-back", type=int, default=10, help="Ennyi korabbi nap jelenjen meg.")
    dashboard.add_argument("--days-forward", type=int, default=1, help="Ennyi jovo napi ablak jelenjen meg.")
    dashboard.add_argument("--feed-limit", type=int, default=40, help="Ennyi RSS elemet dolgozzon fel a dashboardhoz.")
    dashboard.add_argument("--max-acts", type=int, default=5, help="Kozlonyonkent legfeljebb ennyi jogszabaly reszletes megjelenitese.")
    dashboard.add_argument("--no-ai", action="store_true", help="OpenAI nelkul, csak szabalyalapu modban fusson.")
    dashboard.add_argument("--model", default=DEFAULT_MODEL, help="OpenAI modell neve, ha van API kulcs.")
    dashboard.add_argument("--redownload", action="store_true", help="Mindig toltse le ujra a PDF-eket.")
    dashboard.add_argument("--cache-seconds", type=int, default=600, help="Ennyi masodpercig cache-elje a dashboardot.")
    dashboard.add_argument("--auto-refresh-seconds", type=int, default=300, help="Ennyi masodpercenkent frissitse automatikusan a bongeszo nezetet.")
    dashboard.add_argument("--open-browser", action="store_true", help="Indulaskor nyissa meg automatikusan a bongeszot.")

    return parser


def main() -> int:
    ensure_dirs()
    parser = build_parser()
    args = parser.parse_args()
    try:
        if args.command == "scan":
            return run_scan(args)
        if args.command == "watch":
            return run_watch(args)
        if args.command == "dashboard":
            return run_dashboard_server(args)
        parser.error("Ismeretlen parancs.")
    except Exception as exc:
        print(f"Hiba tortent: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
