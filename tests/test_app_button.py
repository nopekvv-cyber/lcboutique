import asyncio
import tempfile
from types import SimpleNamespace

from telegram.error import Forbidden

from lcboutique.bot import APP_LABEL, LCBoutiqueBot
from lcboutique.config import Config

OWNER, HELPER, STRANGER, SILENT = 7, 8, 99, 11  # SILENT = admină care n-a scris niciodată botului


class FakeTelegram:
    id = 42
    username = "lcboutique_bot"

    def __init__(self):
        self.sent, self.pinned, self.menu = [], [], None

    async def send_message(self, chat_id, text, reply_markup=None, **kw):
        if chat_id == SILENT:
            raise Forbidden("bot can't initiate conversation with a user")
        self.sent.append((chat_id, text, reply_markup))
        return SimpleNamespace(message_id=100 + len(self.sent))

    async def pin_chat_message(self, chat_id, message_id, **kw):
        self.pinned.append((chat_id, message_id))

    async def get_chat_member(self, chat, user):
        return SimpleNamespace(status="member" if user in (OWNER, HELPER) else "left")

    async def get_chat_administrators(self, chat):
        users = [(OWNER, False), (SILENT, False), (42, True)]
        return [SimpleNamespace(user=SimpleNamespace(id=i, is_bot=b)) for i, b in users]


def make(url="https://lc.up.railway.app"):
    cfg = Config(telegram_token="1:a", source_chat_id=-100, target_chat_id=-200, report_chat_id=-100,
                 data_dir=tempfile.mkdtemp(), public_url=url)
    bot = LCBoutiqueBot(cfg)
    bot.app = SimpleNamespace(bot=FakeTelegram())
    return bot


def button_url(markup):
    button = markup.inline_keyboard[0][0]
    return button.text, button.web_app.url


def private_update(user, text):
    replies = []

    async def reply_text(t, reply_markup=None, **kw):
        replies.append((t, reply_markup))

    msg = SimpleNamespace(text=text, from_user=SimpleNamespace(id=user), reply_text=reply_text)
    return SimpleNamespace(effective_message=msg, effective_chat=SimpleNamespace(id=user, type="private")), replies


def test_start_sends_pinned_app_button():
    bot = make()
    update, _ = private_update(OWNER, "/start")
    asyncio.run(bot.on_app(update, None))
    chat, text, markup = bot.app.bot.sent[0]
    assert chat == OWNER and "aplicația LC boutique" in text
    assert button_url(markup) == (APP_LABEL, "https://lc.up.railway.app")
    assert bot.app.bot.pinned == [(OWNER, 101)]


def test_admins_get_the_button_once_after_start():
    bot = make()
    asyncio.run(bot._greet_editors())
    asyncio.run(bot._greet_editors())  # a doua pornire: nu mai trimite
    assert [c for c, _, _ in bot.app.bot.sent] == [OWNER]  # botul (42) sărit, SILENT nu poate primi
    # la o adresă nouă a aplicației, butonul se trimite din nou
    bot.cfg = bot.cfg.__class__(**{**bot.cfg.__dict__, "public_url": "https://nou.up.railway.app"})
    asyncio.run(bot._greet_editors())
    assert len(bot.app.bot.sent) == 2


def test_any_private_text_gets_the_button_only_for_editors():
    bot = make()
    update, replies = private_update(HELPER, "salut")
    asyncio.run(bot.on_private_text(update, None))
    assert button_url(replies[0][1])[0] == APP_LABEL
    update, replies = private_update(STRANGER, "salut")
    asyncio.run(bot.on_private_text(update, None))
    assert replies == []
