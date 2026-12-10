"""Test de la cap la coadă: botul adevărat (python-telegram-bot, rețea, handlere, mini-aplicația)
vorbește cu un server Bot API simulat. Doar Claude e înlocuit (răspuns fix, fără cheie)."""

import asyncio
import json
import re
import socket
import tempfile
import time

import aiohttp
from aiohttp import web

import lcboutique.bot as botmod
from lcboutique.bot import LCBoutiqueBot
from lcboutique.config import Config
from lcboutique.models import Analysis, Product, SupplierPrice
from test_webapp import init_data

TOKEN = "123:e2e"
BOT_ID, AUNT = 123, 555
SOURCE, TARGET = -100111, -100222
BOT_USER = {"id": BOT_ID, "is_bot": True, "first_name": "LCBoutique Bot", "username": "lcb_test_bot",
            "can_join_groups": True, "can_read_all_group_messages": True, "supports_inline_queries": False}
AUNT_USER = {"id": AUNT, "is_bot": False, "first_name": "Liuba"}
SOURCE_CHAT = {"id": SOURCE, "type": "supergroup", "title": "Bot Lucru"}
TARGET_CHAT = {"id": TARGET, "type": "supergroup", "title": "LC_boutique.new", "is_forum": True}


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FakeTelegram:
    """Un server Bot API minimal: ține minte toate apelurile și răspunde ca Telegram."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.updates: list[dict] = []
        self.update_id = 0
        self.message_id = 1000
        self.threads = {50: "Costume", 60: "Rochițe"}
        self.description = ""
        self.messages: dict[int, dict] = {}

    # ---- ajutoare ----
    def push(self, message: dict):
        self.update_id += 1
        self.updates.append({"update_id": self.update_id, "message": message})

    def user_message(self, chat, text=None, **extra):
        self.message_id += 1
        msg = {"message_id": self.message_id, "date": int(time.time()), "chat": chat, "from": AUNT_USER, **extra}
        if text is not None:
            msg["text"] = text
            if text.startswith("/"):
                msg["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
        self.push(msg)
        self.messages[msg["message_id"]] = msg
        return msg

    def called(self, method):
        return [p for m, p in self.calls if m == method]

    def _bot_message(self, params, **content):
        self.message_id += 1
        chat_id = int(params["chat_id"])
        chat = TARGET_CHAT if chat_id == TARGET else SOURCE_CHAT if chat_id == SOURCE else {
            "id": chat_id, "type": "private", "first_name": "Liuba"}
        msg = {"message_id": self.message_id, "date": int(time.time()), "chat": chat, "from": BOT_USER, **content}
        if params.get("message_thread_id"):
            msg["message_thread_id"] = int(params["message_thread_id"])
            msg["is_topic_message"] = True
        self.messages[msg["message_id"]] = msg
        return msg

    def _photo(self, file_id):
        return [{"file_id": file_id, "file_unique_id": file_id + "u", "width": 1280, "height": 1280}]

    # ---- serverul ----
    async def handle(self, request: web.Request):
        method = request.match_info["method"]
        params = dict(await request.post()) if request.can_read_body else {}
        params = {k: (v if isinstance(v, str) else v) for k, v in params.items()}
        if request.content_type == "application/json":
            params = await request.json()
        self.calls.append((method, params))
        ok = lambda result: web.json_response({"ok": True, "result": result})  # noqa: E731
        fail = lambda text: web.json_response({"ok": False, "error_code": 400, "description": text}, status=400)  # noqa: E731

        thread = params.get("message_thread_id")
        if thread and int(thread) not in self.threads:
            return fail("Bad Request: message thread not found")

        if method == "getMe":
            return ok(BOT_USER)
        if method == "getUpdates":
            updates, self.updates = self.updates, []
            if not updates:
                await asyncio.sleep(0.05)
            return ok(updates)
        if method == "getMyDescription":
            return ok({"description": self.description})
        if method == "setMyDescription":
            self.description = params.get("description", "")
            return ok(True)
        if method == "getChat":
            chat = TARGET_CHAT if int(params["chat_id"]) == TARGET else SOURCE_CHAT
            return ok({**chat, "accent_color_id": 0, "max_reaction_count": 11})
        if method == "getChatMember":
            user = BOT_USER if int(params["user_id"]) == BOT_ID else AUNT_USER
            return ok({"status": "administrator", "user": user, "can_be_edited": False, "is_anonymous": False,
                       "can_manage_chat": True, "can_delete_messages": True, "can_manage_video_chats": True,
                       "can_restrict_members": True, "can_promote_members": False, "can_change_info": True,
                       "can_invite_users": True, "can_post_stories": False, "can_edit_stories": False,
                       "can_delete_stories": False, "can_pin_messages": True})
        if method == "getChatAdministrators":
            return ok([{"status": "creator", "user": AUNT_USER, "is_anonymous": False}])
        if method == "getFile":
            return ok({"file_id": params["file_id"], "file_unique_id": "u", "file_size": 3, "file_path": "p/x.jpg"})
        if method == "sendMessage":
            return ok(self._bot_message(params, text=params["text"]))
        if method == "sendPhoto":
            return ok(self._bot_message(params, photo=self._photo(params["photo"]), caption=params.get("caption")))
        if method == "sendMediaGroup":
            media = json.loads(params["media"]) if isinstance(params["media"], str) else params["media"]
            group = f"mg{self.message_id}"
            out = []
            for item in media:
                content = {"media_group_id": group, "photo": self._photo(item["media"])}
                if item.get("caption"):
                    content["caption"] = item["caption"]
                out.append(self._bot_message(params, **content))
            return ok(out)
        if method in ("editMessageCaption", "editMessageText"):
            msg = self.messages.get(int(params["message_id"]))
            if msg is None:
                return fail("Bad Request: message to edit not found")
            key = "caption" if method == "editMessageCaption" else "text"
            msg[key] = params.get(key)
            return ok(msg)
        return ok(True)  # setChatMenuButton, pinChatMessage, deleteMessages, deleteMessage ...

    async def file(self, request):
        return web.Response(body=b"jpg")


def analysis_for(text, photos):
    code = re.search(r"арт\. (\d+)", text).group(1)
    return Analysis(products=[Product(
        category="costume", title="Costum din două piese", code=code, sizes="S-M, L-XL", material="",
        composition="", colors=["bej", "negru"], description="", details=[], measurements=[],
        prices=[SupplierPrice(kind="drop", amount=900, currency="UAH")], profit_lei=150, photo_indices=[],
    )], notes="")


async def until(check, timeout=8.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if check():
            return True
        await asyncio.sleep(0.05)
    raise AssertionError("condiția nu s-a îndeplinit la timp")


async def scenario(monkeypatch):
    tg = FakeTelegram()
    api = web.Application(client_max_size=10 * 1024 * 1024)
    api.router.add_route("*", f"/bot{TOKEN}/{{method}}", tg.handle)
    api.router.add_get(f"/file/bot{TOKEN}/{{path:.*}}", tg.file)
    runner = web.AppRunner(api)
    await runner.setup()
    api_port = free_port()
    await web.TCPSite(runner, "127.0.0.1", api_port).start()

    real_builder = botmod.Application.builder

    class PatchedApplication:
        @staticmethod
        def builder():
            return (real_builder().base_url(f"http://127.0.0.1:{api_port}/bot")
                    .base_file_url(f"http://127.0.0.1:{api_port}/file/bot"))

    monkeypatch.setattr(botmod, "Application", PatchedApplication)
    monkeypatch.setattr(botmod, "PAUSE_BETWEEN_POSTS", 0)

    web_port = free_port()
    cfg = Config(telegram_token=TOKEN, source_chat_id=SOURCE, target_chat_id=TARGET, report_chat_id=SOURCE,
                 album_wait=0.2, photos_wait=1.0, pair_wait=1.0, publish_delay=0.3, data_dir=tempfile.mkdtemp(),
                 webapp_port=web_port, public_url="https://lc.example")
    bot = LCBoutiqueBot(cfg)

    async def fake_analyze(text, photos):
        assert photos, "pozele trebuie descărcate și trimise la analiză"
        return analysis_for(text, photos)

    async def fake_check():
        return True, "funcționează."

    bot.analyzer.analyze, bot.analyzer.check = fake_analyze, fake_check
    app = bot.app
    await app.initialize()
    await bot._on_startup(app)
    await app.start()
    await app.updater.start_polling(poll_interval=0.0, timeout=0)

    reports = lambda: [p["text"] for p in tg.called("sendMessage") if int(p["chat_id"]) == SOURCE]  # noqa: E731
    try:
        # pornirea: buton de meniu, raport de verificare, butonul fixat pentru mătușa
        await until(lambda: any("Botul a pornit" in t for t in reports()))
        assert tg.called("setChatMenuButton")
        await until(lambda: tg.called("pinChatMessage"))

        # topicurile se învață din grupul de vânzare (mesaj scris într-un topic)
        for thread, name in tg.threads.items():
            created = {"message_id": thread, "date": 1, "chat": TARGET_CHAT, "from": AUNT_USER,
                       "forum_topic_created": {"name": name, "icon_color": 0}}
            tg.user_message(TARGET_CHAT, "salut", message_thread_id=thread, is_topic_message=True,
                            reply_to_message=created)
        await until(lambda: bot.topics.thread_for("costume") == 50 and bot.topics.thread_for("rochite") == 60)
        assert "topicuri:" in tg.description  # salvat în Telegram, rămâne după redeploy

        # 1) un produs: album de 3 poze + textul ca mesaj separat
        for i in range(3):
            tg.user_message(SOURCE_CHAT, media_group_id="alb1", photo=tg._photo(f"ph{i}"))
        tg.user_message(SOURCE_CHAT, "Костюм арт. 905 дроп 900 грн, тел. +380501234567")
        await until(lambda: any(t.startswith("✅ Publicat") for t in reports()))
        group = tg.called("sendMediaGroup")[-1]
        assert int(group["message_thread_id"]) == 50
        media = json.loads(group["media"]) if isinstance(group["media"], str) else group["media"]
        assert [m["media"] for m in media] == ["ph0", "ph1", "ph2"]
        caption = media[0]["caption"]
        assert "905" in caption and "lei" in caption and "Comandă aici" in caption and "+380" not in caption
        assert bot.storage.count() == 1 and bot.storage.queue_count() == 0

        # 2) același cod încă o dată: nu se publică dublu
        tg.user_message(SOURCE_CHAT, media_group_id="alb2", photo=tg._photo("dup"))
        tg.user_message(SOURCE_CHAT, "Костюм арт. 905 дроп 900 грн")
        await until(lambda: any("a fost deja publicat" in t for t in reports()))
        assert bot.storage.count() == 1

        # 3) /pret 750 ca răspuns la confirmarea ✅
        confirm = next(p for p in tg.called("sendMessage") if p["text"].startswith("✅ Publicat"))
        confirm_msg = next(m for m in tg.messages.values() if m.get("text") == confirm["text"])
        tg.user_message(SOURCE_CHAT, "/pret 750", reply_to_message=confirm_msg)
        await until(lambda: any("750 lei" in (p.get("caption") or "") for p in tg.called("editMessageCaption")))
        await until(lambda: any("Prețul a fost schimbat: 750" in t for t in reports()))

        # 4) topicul „Costume" a fost șters din grup: produsul ajunge în General, nu se blochează
        del tg.threads[50]
        tg.user_message(SOURCE_CHAT, photo=tg._photo("solo"), caption="Костюм арт. 906 дроп 900 грн")
        await until(lambda: any("nu mai există" in t for t in reports()))
        await until(lambda: bot.storage.count() == 2)
        last = tg.called("sendPhoto")[-1]
        assert not last.get("message_thread_id") and bot.topics.thread_for("costume") is None
        assert bot.storage.queue_count() == 0

        # 5) mini-aplicația: listă, editare preț + reducere, setări program
        headers = {"X-Init-Data": init_data(AUNT, token=TOKEN)}
        base = f"http://127.0.0.1:{web_port}"
        async with aiohttp.ClientSession() as http:
            async with http.get(base + "/") as r:
                assert r.status == 200 and "<html" in (await r.text()).lower()
            async with http.get(base + "/api/posts") as r:
                assert r.status == 401  # fără Telegram nu intră nimeni
            async with http.get(base + "/api/meta", headers=headers) as r:
                meta = await r.json()
                assert meta["total"] == 2
            async with http.get(base + "/api/posts", headers=headers) as r:
                posts = await r.json()
            first = next(p for p in posts if p["code"] == "905") if "code" in posts[0] else posts[-1]
            async with http.get(f"{base}/api/posts/{first['id']}", headers=headers) as r:
                full = await r.json()
            body = {"product": full["product"], "price_lei": 690, "category": "costume", "old_price": 790}
            async with http.put(f"{base}/api/posts/{first['id']}", json=body, headers=headers) as r:
                assert r.status == 200, await r.text()
            assert any("<s>790 lei</s>" in (p.get("caption") or "") and "690 lei" in p["caption"]
                       for p in tg.called("editMessageCaption"))
            schedule = {"schedule": {"mode": "programat", "slots": [{"time": "13:00", "count": 10}]}}
            async with http.put(base + "/api/settings", json=schedule, headers=headers) as r:
                assert r.status == 200, await r.text()
            assert bot.schedule.scheduled and bot.schedule.slots == (("13:00", 10),)

        # 6) în mod programat produsul nou așteaptă ora, apoi se publică
        tg.user_message(SOURCE_CHAT, photo=tg._photo("later"), caption="Сукня арт. 907 дроп 900 грн")
        await until(lambda: any(t.startswith("🕒 Programat") for t in reports()))
        assert bot.storage.queue_count() == 1
        async with aiohttp.ClientSession() as http:
            async with http.post(f"http://127.0.0.1:{web_port}/api/queue/publish-all", headers=headers) as r:
                assert r.status == 200, await r.text()
        await until(lambda: bot.storage.queue_count() == 0)

        # 7) /test și butonul aplicației în privat
        tg.user_message(SOURCE_CHAT, "/test")
        await until(lambda: any("Rezultatul verificării" in t for t in reports()))
        private = {"id": AUNT, "type": "private", "first_name": "Liuba"}
        tg.user_message(private, "salut")
        await until(lambda: any(int(p["chat_id"]) == AUNT and "aplicația" in p["text"]
                                for p in tg.called("sendMessage")))
        errors = [t for t in reports() if "Eroare neașteptată" in t]
        assert not errors
    finally:
        await app.updater.stop()
        await app.stop()
        await bot._on_shutdown(app)
        await app.shutdown()
        for task in list(bot._tasks):
            task.cancel()
        await runner.cleanup()
    return tg, bot


def test_end_to_end(monkeypatch):
    asyncio.run(scenario(monkeypatch))
