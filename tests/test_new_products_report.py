import asyncio
from datetime import datetime, timedelta

import pytest

from app.services import new_products_report as npr

RETAIL_XML = """<?xml version="1.0" encoding="utf-8"?>
<yml_catalog><shop><offers>
{offers}
</offers></shop></yml_catalog>"""


def _retail_offer(article, color="Чорний", available="true"):
    variable = "_".join(article.split("_")[:2])
    return (
        f'<offer id="{article}" group_id="1" available="{available}">'
        f"<article>{article}</article>"
        f"<name_ua>Жіночий лонгслів Aksan {article.split('_')[0]} 44(M) {color}</name_ua>"
        f'<param name="Variable">{variable}</param><param name="Колір">{color}</param>'
        "</offer>"
    )


def _opt_offer(offer_id, article, color="Сірий"):
    model = article.split("_")[0]
    return (
        f'<offer id="{offer_id}" available="false"><article>{article}</article>'
        f"<name>Костюм {model} Полар фліс, колір {color}, 48(XL)</name>"
        f'<param name="Колір">{color}</param></offer>'
    )


def _xml(*offers):
    return RETAIL_XML.format(offers="\n".join(offers)).encode("utf-8")


@pytest.fixture
def state_file(tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    monkeypatch.setattr(npr, "state_path", lambda: path)
    return path


def test_parse_retail_and_opt_offers():
    retail = npr.parse_feed(_xml(_retail_offer("26.3082_milky_48(XL)", "Молочний")), "retail")
    assert retail[0].model == "26.3082"
    assert retail[0].variant == "26.3082_milky"
    assert retail[0].color == "Молочний"
    assert retail[0].name == "Жіночий лонгслів"

    opt = npr.parse_feed(_xml(_opt_offer("uuid-1", "24.2413 б_Chorniy_48(XL)_opt", "Чорний")), "opt")
    assert opt[0].model == "24.2413 б"
    assert opt[0].model_key == "24.2413"
    assert opt[0].variant == "24.2413 б_Chorniy_48(XL)_opt"
    assert opt[0].name == "Костюм Полар фліс"
    assert opt[0].available is False


def test_first_snapshot_is_baseline_and_later_offers_are_new(state_file):
    state = npr.load_state()
    t0 = datetime(2026, 12, 6, 16, 55, tzinfo=npr.KYIV)
    old = npr.parse_feed(_xml(_retail_offer("1.1_black_42")), "retail")
    npr.record_offers(state, "retail", old, t0)
    assert npr.new_offers_since(state, "retail", old, None) == []

    t1 = t0 + timedelta(hours=5)
    feed = npr.parse_feed(_xml(_retail_offer("1.1_black_42"), _retail_offer("2.2_red_44")), "retail")
    npr.record_offers(state, "retail", feed, t1)
    new = npr.new_offers_since(state, "retail", feed, t0)
    assert [o.id for o in new] == ["2.2_red_44"]
    # after the next report window it is no longer new
    assert npr.new_offers_since(state, "retail", feed, t1) == []


def test_offer_that_disappears_and_returns_is_not_new_again(state_file):
    state = npr.load_state()
    t0 = datetime(2026, 12, 6, 10, 0, tzinfo=npr.KYIV)
    npr.record_offers(state, "opt", npr.parse_feed(_xml(_opt_offer("a", "1.1_x_opt")), "opt"), t0)
    npr.record_offers(state, "opt", [], t0 + timedelta(hours=3))
    back = npr.parse_feed(_xml(_opt_offer("a", "1.1_x_opt")), "opt")
    npr.record_offers(state, "opt", back, t0 + timedelta(days=1))
    assert npr.new_offers_since(state, "opt", back, t0) == []


def test_report_lists_one_sku_per_line_per_feed():
    retail = npr.parse_feed(_xml(
        _retail_offer("26.3082_milky_40(XS)", "Молочний"),
        _retail_offer("26.3082_milky_44(M)", "Молочний"),
        _retail_offer("26.3082_pink_44(M)", "Рожевий"),
    ), "retail")
    opt = npr.parse_feed(_xml(_opt_offer("u1", "26.9999_Siriy_48(XL)_opt")), "opt")
    text = "\n".join(npr.build_report({"retail": retail, "opt": opt}, {}))
    assert text == (
        "Роздріб нові картки:\n26.3082_milky\n26.3082_pink\n\n"
        "Гурт нові картки:\n26.9999_Siriy_48(XL)_opt"
    )


def test_report_shows_empty_feed_and_hides_url_in_errors():
    err = "Client error '404' for url 'https://x.salesdrive.me/export.yml?publicKey=SECRET'"
    text = "\n".join(npr.build_report({"retail": []}, {"opt": err}))
    assert "Роздріб нові картки:\nнемає" in text
    assert "Гурт нові картки:\n⚠️ фід не завантажився" in text
    assert "SECRET" not in text


def test_split_message_respects_limit():
    text = "\n".join(f"line {i} " + "x" * 50 for i in range(300))
    chunks = npr.split_message(text, limit=1000)
    assert len(chunks) > 1
    assert all(len(c) <= 1000 for c in chunks)
    assert "\n".join(chunks) == text


def test_is_due_once_per_day_after_report_time(monkeypatch):
    monkeypatch.setattr(npr.settings, "NEW_PRODUCTS_REPORT_TIME", "16:55")
    before = datetime(2026, 12, 7, 16, 54, tzinfo=npr.KYIV)
    after = datetime(2026, 12, 7, 18, 0, tzinfo=npr.KYIV)
    assert not npr.is_due({}, before)
    assert npr.is_due({"last_report_date": "2026-12-06"}, after)
    assert not npr.is_due({"last_report_date": "2026-12-07"}, after)


def test_make_report_records_and_commit_moves_window(state_file, monkeypatch):
    feeds = {
        "retail": [_retail_offer("1.1_black_42")],
        "opt": [_opt_offer("u1", "1.1_Chorniy_opt")],
    }
    monkeypatch.setattr(npr, "fetch_feed", lambda feed: npr.parse_feed(_xml(*feeds[feed]), feed))

    asyncio.run(_seed(monkeypatch))
    feeds["retail"].append(_retail_offer("2.2_red_44"))

    messages, now, ok = asyncio.run(npr.make_report())
    assert ok
    assert "2.2_red" in "\n".join(messages)

    asyncio.run(npr.commit_report(now))
    messages, _, _ = asyncio.run(npr.make_report())
    assert "2.2_red" not in "\n".join(messages)


async def _seed(monkeypatch):
    monkeypatch.setattr(npr, "feed_url", lambda feed: "https://example.test/feed.yml")
    await npr.seed_baseline()
