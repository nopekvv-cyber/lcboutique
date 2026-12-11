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


def scheduled(bot, slots):
    for key, value in Schedule.make("programat", slots).to_settings().items():
        bot.storage.set_setting(key, value)


# ---------- programul ----------

def test_schedule_custom_hours_and_counts():
    s = Schedule.make("programat", [{"time": "18:00", "count": 2}, ("13:00", 10), ("9:30", 1)])
    assert s.slots == (("09:30", 1), ("13:00", 10), ("18:00", 2)) and s.per_day == 13
    now = datetime(2026, 12, 7, 14, 0, tzinfo=TZ)
    times = [t.strftime("%d %H:%M") for t in s.estimate(5, now)]
    assert times == ["07 18:00", "07 18:00", "08 09:30", "08 13:00", "08 13:00"]
    assert s.latest_slot(now) == (datetime(2026, 12, 7, 13, 0, tzinfo=TZ), 10)
    assert s.latest_slot(datetime(2026, 12, 7, 8, 0, tzinfo=TZ))[0].strftime("%d %H:%M") == "06 18:00"


def test_same_hour_twice_adds_up_and_bad_values_are_refused():
    assert Schedule.make("programat", [("13:00", 4), ("13:00", 6)]).slots == (("13:00", 10),)
    for bad in ([("25:00", 1)], [("13:00", 0)], [("13:00", 999)], []):
        try:
            Schedule.make("programat", bad)
            raise AssertionError(bad)
        except ValueError:
            pass


def test_invalid_saved_schedule_falls_back_to_default():
    assert Schedule.from_settings({"schedule_mode": "programat", "schedule_slots": "x"}).slots == Schedule().slots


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
    scheduled(bot, [("10:00", 1), ("11:00", 2), ("12:00", 5)])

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
    scheduled(bot, [("09:00", 1), ("10:00", 1)])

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
    assert any("a fost deja publicat azi" in r for r in bot.reports)


def test_same_code_is_published_again_on_another_day():
    bot = make_bot()

    async def run():
        await bot._enqueue(ready("983"))
        await bot._publish_due()
        # postarea a fost ieri (înainte de miezul nopții, ora Moldovei)
        midnight = datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        bot.storage.db.execute("UPDATE posts SET created_at = ?", (midnight - 60,))
        bot.storage.db.commit()
        await bot._enqueue(ready("983"))
        await bot._publish_due()

    asyncio.run(run())
    assert len(bot.app.bot.sent) == 2 and bot.storage.count() == 2
    assert not any("deja" in r for r in bot.reports)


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
    scheduled(bot, [(f"{h:02d}:00", 1) for h in range(24)])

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
    slots = [{"time": "13:00", "count": 10}, {"time": "18:00", "count": 5}]
    status, meta = asyncio.run(call(bot, "PUT", "/api/settings", {"schedule": {"mode": "programat", "slots": slots}}))
    assert status == 200 and meta["schedule"]["mode"] == "programat" and meta["schedule"]["per_day"] == 15
    assert meta["schedule"]["slots"] == slots
    assert bot.storage.get_settings().get("last_slot") or datetime.now(TZ).hour < 13
    bad = {"schedule": {"mode": "programat", "slots": [{"time": "25:00", "count": 3}]}}
    assert asyncio.run(call(bot, "PUT", "/api/settings", bad))[0] == 400
    zero = {"schedule": {"mode": "programat", "slots": [{"time": "10:00", "count": 0}]}}
    assert asyncio.run(call(bot, "PUT", "/api/settings", zero))[0] == 400


def test_meta_reports_queue_and_schedule():
    bot = make_bot()
    asyncio.run(bot._enqueue(ready("A")))
    status, meta = asyncio.run(call(bot, "GET", "/api/meta"))
    assert meta["queue"] == 1 and meta["schedule"]["mode"] == "imediat"
    assert json.dumps(meta)  # serializabil


# ---------- topic șters ----------

def test_deleted_topic_falls_back_to_general_and_is_forgotten():
    from telegram.error import BadRequest

    bot = make_bot()
    bot.topics.assign("rochite", 77)
    calls = []

    async def send(text, media, category):
        thread = bot.topics.thread_for(category)
        calls.append(thread)
        if thread == 77:
            raise BadRequest("Message thread not found")
        return Sent(900 + len(calls), True, [900 + len(calls)], [], thread)

    async def persist():
        pass

    bot._send, bot._persist_topics = send, persist

    async def run():
        await bot._enqueue(ready("A"))
        await bot._enqueue(ready("B"))
        await bot._publish_due()

    asyncio.run(run())
    assert calls == [77, None, None]  # o singură încercare greșită, apoi General
    assert bot.storage.queue_count() == 0 and bot.storage.count() == 2
    assert bot.topics.thread_for("rochite") is None and 77 in bot._bad_threads()
    assert sum("nu mai există" in r and "/id" in r for r in bot.reports) == 1


def test_failed_item_does_not_block_queue_and_reports_once():
    from telegram.error import TelegramError

    bot = make_bot()
    scheduled(bot, [("10:00", 1), ("11:00", 1), ("12:00", 1)])

    async def send(text, media, category):
        if media[0].file_id == "f-BAD":
            raise TelegramError("boom")
        return Sent(901, True, [901], [], None)

    bot._send = send

    async def run():
        await bot._enqueue(ready("BAD"))
        await bot._enqueue(ready("OK"))
        await bot._scheduler_tick(datetime(2026, 12, 7, 10, 5, tzinfo=TZ))
        await bot._scheduler_tick(datetime(2026, 12, 7, 11, 0, 5, tzinfo=TZ))  # BAD eșuează → trece la final
        await bot._scheduler_tick(datetime(2026, 12, 7, 12, 0, 5, tzinfo=TZ))  # OK se publică

    asyncio.run(run())
    assert [q.product["code"] for q in bot.storage.list_queue()] == ["BAD"]
    assert bot.storage.list_queue()[0].extra["fails"] == 1
    assert bot.storage.count() == 1
    assert sum("Nu am putut publica" in r for r in bot.reports) == 1


def test_half_sent_product_is_cleaned_up_before_retry():
    from lcboutique.bot import LCBoutiqueBot as Real
    from telegram.error import TelegramError

    bot = make_bot()
    bot._send = Real._send.__get__(bot)  # publicarea adevărată, cu Telegram simulat
    deleted = []

    class Tg(FakeTelegram):
        groups = 0

        async def send_media_group(self, chat, items, **kw):
            Tg.groups += 1
            if Tg.groups == 2:
                raise TelegramError("network")
            return [SimpleNamespace(message_id=700 + i, media_group_id="g") for i in range(len(items))]

        async def delete_messages(self, chat, ids):
            deleted.extend(ids)

    bot.app = SimpleNamespace(bot=Tg())
    item = ready("BIG")
    item.media = [Media("photo", f"p{i}") for i in range(14)]

    async def run():
        await bot._enqueue(item)
        await bot._publish_due()

    import lcboutique.bot as botmod
    pause, botmod.PAUSE_BETWEEN_POSTS = botmod.PAUSE_BETWEEN_POSTS, 0
    try:
        asyncio.run(run())
    finally:
        botmod.PAUSE_BETWEEN_POSTS = pause
    assert deleted == list(range(700, 707))  # primul album, trimis deja, a fost șters
    assert bot.storage.queue_count() == 1 and bot.storage.count() == 0
