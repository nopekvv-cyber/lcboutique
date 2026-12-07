"""Coada de publicare, programul, duplicatele, reducerea și stocul epuizat."""

import asyncio
import json
import tempfile
from datetime import datetime
from types import SimpleNamespace

from aiohttp.test_utils import TestClient, TestServer

from lcboutique.bot import LCBoutiqueBot, Sent
from lcboutique.config import Config
from lcboutique.formatter import parse_post, render_post
from lcboutique.pipeline import Media, ReadyPost
from lcboutique.schedule import TZ, Schedule
from lcboutique.storage import new_post
from lcboutique.webapp import WebApp
from test_webapp import OWNER, TOKEN, init_data

PRODUCT = dict(
    category="rochite", title="Rochie midi", code="R-1", sizes="S-M", material="", composition="",
    colors=["negru"], description="", details=[], measurements=[], prices=[], profit_lei=150, photo_indices=[],
)


class FakeTelegram:
    id = 42

    def __init__(self):
        self.sent, self.edits = [], []

    async def get_chat_member(self, chat, user):
        return SimpleNamespace(status="member" if user == OWNER else "left")

    async def edit_message_caption(self, chat, message_id, caption, **kw):
        self.edits.append(caption)


def make_bot():
    cfg = Config(telegram_token=TOKEN, source_chat_id=-100, target_chat_id=-1002000, report_chat_id=-100,
                 data_dir=tempfile.mkdtemp(), publish_delay=0.05)
    bot = LCBoutiqueBot(cfg)
    bot.app = SimpleNamespace(bot=FakeTelegram())
    bot.reports = []

    async def report(chat_id, reply_to, text):
        bot.reports.append(text)

    async def send(text, media, category):
        bot.app.bot.sent.append((text, [m.file_id for m in media], category))
        n = 500 + len(bot.app.bot.sent)
        return Sent(n, True, [n], [], None)

    bot._report, bot._send = report, send
    return bot


def ready(code="R-1", title="Rochie midi", category="rochite"):
    from lcboutique.models import Product

    product = Product(**dict(PRODUCT, code=code, title=title, category=category))
    return ReadyPost(category=category, text="", media=[Media("photo", f"f-{code}")], summary=f"{title} — {code}",
                     product=product, price_lei=650, calc="calc", source_chat_id=-100, source_message_id=1)


def scheduled(bot, **kw):
    for key, value in Schedule(mode="programat", **kw).to_settings().items():
        bot.storage.set_setting(key, value)


# ---------- programul ----------

def test_schedule_slots_and_estimates():
    s = Schedule(mode="programat", start="09:00", end="12:00", interval=60, per_slot=2)
    now = datetime(2026, 12, 7, 10, 30, tzinfo=TZ)
    times = [t.strftime("%d %H:%M") for t in s.estimate(5, now)]
    assert times == ["07 11:00", "07 11:00", "07 12:00", "07 12:00", "08 09:00"]
    assert s.latest_slot(now).strftime("%H:%M") == "10:00"
    assert s.latest_slot(datetime(2026, 12, 7, 8, 0, tzinfo=TZ)).strftime("%d %H:%M") == "06 12:00"
    assert s.per_day == 8


def test_invalid_saved_schedule_falls_back_to_default():
    assert Schedule.from_settings({"schedule_mode": "programat", "schedule_interval": "x"}) == Schedule()


# ---------- coada ----------

def test_immediate_mode_publishes_queue_grouped_by_topic():
    bot = make_bot()

    async def run():
        await bot._enqueue(ready("D-1", "Rochie", "rochite"))
        await bot._enqueue(ready("G-1", "Geacă", "scurte_trenciuri"))
        await bot._publish_due()

    asyncio.run(run())
    assert [c for _, _, c in bot.app.bot.sent] == ["scurte_trenciuri", "rochite"]
    assert bot.storage.queue_count() == 0 and bot.storage.count() == 2
    assert sum("✅ Publicat" in r for r in bot.reports) == 2


def test_scheduled_mode_waits_for_slot_and_publishes_per_slot():
    bot = make_bot()
    scheduled(bot, start="09:00", end="21:00", interval=60, per_slot=2)

    async def run():
        for code in ("A", "B", "C"):
            await bot._enqueue(ready(code, f"Produs {code}"))
        await bot._publish_due()  # în mod programat nu publică nimic imediat
        assert bot.app.bot.sent == []
        await bot._scheduler_tick(datetime(2026, 12, 7, 10, 5, tzinfo=TZ))  # prima verificare: doar notează ora
        assert bot.app.bot.sent == []
        await bot._scheduler_tick(datetime(2026, 12, 7, 10, 40, tzinfo=TZ))  # aceeași oră: nimic
        await bot._scheduler_tick(datetime(2026, 12, 7, 11, 0, 10, tzinfo=TZ))  # ora 11: două produse
        assert [m for _, m, _ in bot.app.bot.sent] == [["f-A"], ["f-B"]]
        await bot._scheduler_tick(datetime(2026, 12, 7, 11, 30, tzinfo=TZ))
        assert len(bot.app.bot.sent) == 2
        await bot._scheduler_tick(datetime(2026, 12, 7, 12, 0, 5, tzinfo=TZ))
        assert len(bot.app.bot.sent) == 3 and bot.storage.queue_count() == 0

    asyncio.run(run())
    assert any(r.startswith("🕒 Programat") and "locul 3" in r for r in bot.reports)


def test_no_publishing_outside_hours_after_restart():
    bot = make_bot()
    scheduled(bot, start="09:00", end="10:00", interval=60, per_slot=1)

    async def run():
        await bot._enqueue(ready("A"))
        await bot._scheduler_tick(datetime(2026, 12, 7, 23, 0, tzinfo=TZ))  # noaptea: ultima oră a fost 10:00
        await bot._scheduler_tick(datetime(2026, 12, 8, 3, 0, tzinfo=TZ))
        assert bot.app.bot.sent == []
        await bot._scheduler_tick(datetime(2026, 12, 8, 9, 0, 30, tzinfo=TZ))
        assert len(bot.app.bot.sent) == 1

    asyncio.run(run())


def test_duplicate_code_is_not_queued_or_republished():
    bot = make_bot()

    async def run():
        await bot._enqueue(ready("905"))
        await bot._enqueue(ready("905 "))  # același cod, încă în coadă
        await bot._publish_due()
        await bot._enqueue(ready("905"))  # deja publicat

    asyncio.run(run())
    assert len(bot.app.bot.sent) == 1
    assert any("deja în coada" in r for r in bot.reports)
    assert any("a fost deja publicat" in r and "Ridică sus" in r for r in bot.reports)


def test_queue_survives_restart():
    bot = make_bot()
    asyncio.run(bot._enqueue(ready("Z")))
    again = LCBoutiqueBot(bot.cfg)
    assert [q.product["code"] for q in again.storage.list_queue()] == ["Z"]


# ---------- reducere și stoc ----------

def test_discount_and_sold_out_text():
    text = render_post(PRODUCT, 690, {"old_price": 790, "sold_out": True})
    assert text.startswith("❌ <b>STOC EPUIZAT</b>")
    assert "💰 Preț: <s>790 lei</s> <b>690 lei</b> 🔥 −13%" in text
    fields, price = parse_post(text)
    assert fields["title"] == "Rochie midi" and price == 690


def test_discount_lower_than_price_is_ignored():
    assert "<s>" not in render_post(PRODUCT, 690, {"old_price": 600})


# ---------- mini-aplicația ----------

async def call(bot, method, path, body=None):
    async with TestClient(TestServer(WebApp(bot).app)) as client:
        res = await client.request(method, path, headers={"X-Init-Data": init_data(OWNER)}, json=body)
        return res.status, await res.json()


def test_queue_api_list_edit_move_publish_delete():
    bot = make_bot()
    scheduled(bot, start="00:00", end="23:59", interval=60, per_slot=1)

    async def run():
        for code in ("A", "B", "C"):
            await bot._enqueue(ready(code, f"Produs {code}"))

    asyncio.run(run())
    status, queue = asyncio.run(call(bot, "GET", "/api/queue"))
    assert status == 200 and [q["code"] for q in queue] == ["A", "B", "C"]
    assert all(q["eta"] for q in queue) and queue[0]["place"] == 1

    c_id = queue[2]["id"]
    status, queue = asyncio.run(call(bot, "POST", f"/api/queue/{c_id}/move", {"where": "up"}))
    assert [q["code"] for q in queue] == ["A", "C", "B"]

    status, item = asyncio.run(call(bot, "PUT", f"/api/queue/{c_id}", {"price_lei": 590, "old_price": "690", "colors": ["roz"]}))
    assert status == 200 and item["price_lei"] == 590 and item["old_price"] == 690
    status, pv = asyncio.run(call(bot, "POST", f"/api/queue/{c_id}/preview", {"sold_out": True}))
    assert "STOC EPUIZAT" in pv["text"] and "<s>690 lei</s>" in pv["text"]

    status, result = asyncio.run(call(bot, "POST", f"/api/queue/{c_id}/publish"))
    assert status == 200 and bot.app.bot.sent[0][1] == ["f-C"]
    published = bot.storage.get_post(result["post_id"])
    assert published.price_lei == 590 and published.extra["old_price"] == 690
    assert "Culori: roz" in bot.app.bot.sent[0][0]

    a_id = queue[0]["id"]
    assert asyncio.run(call(bot, "DELETE", f"/api/queue/{a_id}"))[0] == 200
    assert [q.product["code"] for q in bot.storage.list_queue()] == ["B"]


def test_bad_discount_is_refused():
    bot = make_bot()
    asyncio.run(bot._enqueue(ready("A")))
    item = bot.storage.list_queue()[0]
    status, result = asyncio.run(call(bot, "PUT", f"/api/queue/{item.id}", {"price_lei": 700, "old_price": 650}))
    assert status == 400 and "mai mare" in result["error"]


def test_post_discount_and_sold_out_edit_telegram():
    bot = make_bot()
    post = bot.storage.add_post(new_post(
        category="rochite", product=dict(PRODUCT), price_lei=790, text_message_id=555, is_caption=True,
        message_ids=[555], media_group_ids=[], media=[{"kind": "photo", "file_id": "f", "preview_id": ""}], thread_id=None,
    ))
    status, summary = asyncio.run(call(bot, "PUT", f"/api/posts/{post.id}", {"price_lei": 690, "old_price": 790, "sold_out": True}))
    assert status == 200 and summary["old_price"] == 790 and summary["sold_out"]
    caption = bot.app.bot.edits[-1]
    assert caption.startswith("❌ <b>STOC EPUIZAT</b>") and "<s>790 lei</s>" in caption
    # fără reducere și din nou în stoc
    asyncio.run(call(bot, "PUT", f"/api/posts/{post.id}", {"old_price": "", "sold_out": False}))
    assert "STOC" not in bot.app.bot.edits[-1] and "<s>" not in bot.app.bot.edits[-1]


def test_schedule_settings_saved_and_validated():
    bot = make_bot()
    body = {"schedule": {"mode": "programat", "start": "10:00", "end": "20:00", "interval": 120, "per_slot": 3}}
    status, meta = asyncio.run(call(bot, "PUT", "/api/settings", body))
    assert status == 200 and meta["schedule"]["mode"] == "programat" and meta["schedule"]["per_day"] == 18
    assert bot.storage.get_settings().get("last_slot") or datetime.now(TZ).hour < 10
    bad = {"schedule": {"mode": "programat", "start": "21:00", "end": "09:00", "interval": 60, "per_slot": 1}}
    assert asyncio.run(call(bot, "PUT", "/api/settings", bad))[0] == 400
    assert asyncio.run(call(bot, "PUT", "/api/settings", {"schedule": {"start": "25:00"}}))[0] == 400


def test_meta_reports_queue_and_schedule():
    bot = make_bot()
    asyncio.run(bot._enqueue(ready("A")))
    status, meta = asyncio.run(call(bot, "GET", "/api/meta"))
    assert meta["queue"] == 1 and meta["schedule"]["mode"] == "imediat"
    assert json.dumps(meta)  # serializabil
