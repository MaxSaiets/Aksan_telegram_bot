"""
Daily "new products" report for the content group.

Neither SalesDrive YML feed (retail / wholesale) carries a creation date, so new
products are detected by snapshot diffing: every offer id ever seen is stored
append-only with the time it was first seen. The report lists offers first seen
since the previous report (so a product the wholesale feed only picked up on its
next 3-hourly refresh is still reported the following day).

State lives in data/new_products_state.json next to the local SQLite DB. Only the
polling process touches it (daily loop + group commands), guarded by one lock.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from config import settings
from app.utils.logger import get_logger

logger = get_logger(__name__)
# httpx logs every request URL at INFO; feed URLs carry SalesDrive keys.
logging.getLogger("httpx").setLevel(logging.WARNING)

KYIV = ZoneInfo("Europe/Kyiv")
BASELINE = "baseline"
TELEGRAM_LIMIT = 4000

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_MODEL_RE = re.compile(r"\d+(?:\.\d+)+")

FEEDS: dict[str, dict[str, str]] = {
    "retail": {"title": "Роздріб", "setting": "NEW_PRODUCTS_RETAIL_YML_URL"},
    "opt": {"title": "Гурт", "setting": "NEW_PRODUCTS_OPT_YML_URL"},
}

_lock = asyncio.Lock()


# ─── Feed parsing ─────────────────────────────────────────────────────────────

@dataclass
class Offer:
    id: str
    article: str
    model: str          # display model code, e.g. "26.3049 б"
    model_key: str      # normalized numeric code, e.g. "26.3049"
    variant: str        # SKU without size (retail) / article (wholesale)
    color: str
    name: str
    available: bool


def _model_key(text: str) -> str:
    match = _MODEL_RE.search(text or "")
    return match.group(0) if match else (text or "").strip()


def _short_name(name: str, model_key: str) -> str:
    """Product type without model/size noise: 'Костюм 26.3049 б Полар фліс, колір…' → 'Костюм Полар фліс'."""
    name = re.split(r",\s*колір|\s+Aksan\b", name or "", maxsplit=1)[0]
    if model_key:
        name = re.sub(re.escape(model_key) + r"\s*([бн]\b)?", " ", name)  # б/н = батал/норма
    name = re.sub(r"\s+", " ", name).strip(" ,-")
    return name[:70] + ("…" if len(name) > 70 else "")


def parse_feed(content: bytes, feed: str) -> list[Offer]:
    root = ET.fromstring(content)
    offers: list[Offer] = []
    for el in root.iter("offer"):
        offer_id = (el.get("id") or "").strip()
        if not offer_id:
            continue
        article = (el.findtext("article") or el.findtext("vendorCode") or offer_id).strip()
        params = {p.get("name"): (p.text or "").strip() for p in el.findall("param")}
        model = article.split("_")[0].strip() or article
        key = _model_key(model)
        if feed == "retail":
            variant = params.get("Variable") or "_".join(article.split("_")[:2])
        else:
            variant = article
        name = el.findtext("name_ua") or el.findtext("name") or ""
        offers.append(Offer(
            id=offer_id,
            article=article,
            model=model,
            model_key=key,
            variant=variant,
            color=params.get("Колір", ""),
            name=_short_name(name, key),
            available=(el.get("available") or "").lower() == "true",
        ))
    return offers


def feed_url(feed: str) -> str:
    return (getattr(settings, FEEDS[feed]["setting"], "") or "").strip()


def fetch_feed(feed: str) -> list[Offer]:
    url = feed_url(feed)
    if not url:
        raise RuntimeError(f"{FEEDS[feed]['setting']} не задано в .env")
    resp = httpx.get(url, timeout=120, follow_redirects=True)
    resp.raise_for_status()
    offers = parse_feed(resp.content, feed)
    if not offers:
        raise RuntimeError("фід порожній")
    return offers


# ─── State ────────────────────────────────────────────────────────────────────

def state_path() -> Path:
    db_path = Path(settings.LOCAL_DB_PATH)
    if not db_path.is_absolute():
        db_path = _PROJECT_ROOT / db_path
    return db_path.parent / "new_products_state.json"


def load_state() -> dict:
    path = state_path()
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.error("New products state unreadable (%s) — starting fresh", exc)
    return {"chat_id": "", "last_report_at": None, "last_report_date": None, "feeds": {}}


def save_state(state: dict) -> None:
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def target_chat_id(state: dict | None = None) -> str:
    explicit = (settings.NEW_PRODUCTS_CHAT_ID or "").strip()
    if explicit:
        return explicit
    return str((state or load_state()).get("chat_id") or "").strip()


def record_offers(state: dict, feed: str, offers: list[Offer], now: datetime) -> None:
    """Remember every offer id; the very first snapshot of a feed becomes the baseline."""
    seen = state.setdefault("feeds", {}).setdefault(feed, {})
    stamp = BASELINE if not seen else now.isoformat()
    for offer in offers:
        seen.setdefault(offer.id, stamp)


def new_offers_since(state: dict, feed: str, offers: list[Offer], since: datetime | None) -> list[Offer]:
    seen = state.get("feeds", {}).get(feed, {})
    result = []
    for offer in offers:
        first = seen.get(offer.id)
        if not first or first == BASELINE:
            continue
        if since is None or datetime.fromisoformat(first) > since:
            result.append(offer)
    return result


# ─── Formatting ───────────────────────────────────────────────────────────────

def _unique(values) -> list[str]:
    return list(dict.fromkeys(v for v in values if v))


def _safe_error(text: str) -> str:
    """Never leak feed URLs (they carry SalesDrive public keys) into chat."""
    return re.sub(r"https?://\S+", "<url>", text or "")[:150]


def build_report(
    new_by_feed: dict[str, list[Offer]],
    errors: dict[str, str],
) -> list[str]:
    """
    Plain-text report, one SKU per line (one card = one colour variant):

        Роздріб нові картки:
        26.3082_milky
        ...

        Гурт нові картки:
        26.3049_Chorniy_48(XL)_50(ХХL)_52(3XL)_opt
    """
    blocks = []
    for feed, meta in FEEDS.items():
        header = f"{meta['title']} нові картки:"
        if feed in errors:
            blocks.append(f"{header}\n⚠️ фід не завантажився ({_safe_error(errors[feed])})")
            continue
        skus = _unique(o.variant for o in new_by_feed.get(feed, []))
        blocks.append(header + "\n" + ("\n".join(skus) if skus else "немає"))
    return split_message("\n\n".join(blocks))


def split_message(text: str, limit: int = TELEGRAM_LIMIT) -> list[str]:
    chunks: list[str] = []
    current = ""
    for line in text.split("\n"):
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit and current:
            chunks.append(current)
            current = line[:limit]
        else:
            current = candidate[:limit]
    if current:
        chunks.append(current)
    return chunks


# ─── Orchestration ────────────────────────────────────────────────────────────

def collect(state: dict, now: datetime) -> tuple[dict[str, list[Offer]], dict[str, str]]:
    """Fetch both feeds, record new ids into state, return all offers per feed."""
    offers_by_feed: dict[str, list[Offer]] = {}
    errors: dict[str, str] = {}
    for feed in FEEDS:
        try:
            offers = fetch_feed(feed)
        except Exception as exc:
            logger.error("New products: %s feed failed: %s", feed, exc)
            errors[feed] = str(exc)[:200]
            continue
        record_offers(state, feed, offers, now)
        offers_by_feed[feed] = offers
    return offers_by_feed, errors


async def make_report() -> tuple[list[str], datetime, bool]:
    """
    Build the report of offers first seen since the last daily report.
    Records newly seen ids but does not advance last_report_at — call
    commit_report(now) after the messages were actually delivered.
    Returns (messages, now, ok) where ok=False means every feed failed.
    """
    async with _lock:
        state = load_state()
        now = datetime.now(KYIV)
        offers_by_feed, errors = await asyncio.to_thread(collect, state, now)
        since_raw = state.get("last_report_at")
        since = datetime.fromisoformat(since_raw) if since_raw else None
        new_by_feed = {
            feed: new_offers_since(state, feed, offers, since)
            for feed, offers in offers_by_feed.items()
        }
        messages = build_report(new_by_feed, errors)
        save_state(state)
        return messages, now, len(errors) < len(FEEDS)


async def commit_report(now: datetime) -> None:
    async with _lock:
        state = load_state()
        state["last_report_at"] = now.isoformat()
        state["last_report_date"] = now.date().isoformat()
        save_state(state)


async def seed_baseline() -> None:
    """On first start, snapshot the feeds so only later additions count as new."""
    async with _lock:
        state = load_state()
        missing = [f for f in FEEDS if not state.get("feeds", {}).get(f) and feed_url(f)]
        if not missing:
            return
        now = datetime.now(KYIV)
        for feed in missing:
            try:
                offers = await asyncio.to_thread(fetch_feed, feed)
            except Exception as exc:
                logger.error("New products baseline: %s feed failed: %s", feed, exc)
                continue
            record_offers(state, feed, offers, now)
            logger.info("New products baseline: %s — %d offers", feed, len(offers))
        if not state.get("last_report_at"):
            state["last_report_at"] = now.isoformat()
        save_state(state)


def set_target_chat(chat_id: int | str) -> None:
    state = load_state()
    state["chat_id"] = str(chat_id)
    save_state(state)


def report_time() -> time:
    try:
        hh, mm = (settings.NEW_PRODUCTS_REPORT_TIME or "16:55").split(":")
        return time(int(hh), int(mm))
    except ValueError:
        return time(16, 55)


def is_due(state: dict, now: datetime) -> bool:
    """Due once a day at/after report time (also catches up after a restart that same day)."""
    if now.time() < report_time():
        return False
    return state.get("last_report_date") != now.date().isoformat()


async def send_messages(bot, chat_id: str | int, messages: list[str]) -> None:
    for text in messages:
        await bot.send_message(
            chat_id=int(chat_id),
            text=text,
            disable_web_page_preview=True,
        )


async def daily_loop(bot) -> None:
    """Runs inside the polling process: seeds the baseline, then reports daily."""
    if not settings.NEW_PRODUCTS_ENABLED:
        logger.info("New products report disabled")
        return
    logger.info("New products report loop started (time %s Kyiv)", report_time().strftime("%H:%M"))
    try:
        await seed_baseline()
    except Exception as exc:
        logger.error("New products baseline failed: %s", exc)

    while True:
        try:
            now = datetime.now(KYIV)
            state = load_state()
            chat_id = target_chat_id(state)
            if chat_id and is_due(state, now):
                messages, report_now, ok = await make_report()
                if not ok:
                    raise RuntimeError("both feeds failed")
                await send_messages(bot, chat_id, messages)
                await commit_report(report_now)
                logger.info("New products report sent to %s", chat_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("New products report failed: %s", exc)
            await asyncio.sleep(600)  # retry later the same day
        await asyncio.sleep(60)
