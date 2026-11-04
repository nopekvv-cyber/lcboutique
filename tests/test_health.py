import asyncio
import tempfile
from types import SimpleNamespace

import httpx
import anthropic

from lcboutique.bot import LCBoutiqueBot
from lcboutique.config import Config
from lcboutique.health import format_report, run_checks
from lcboutique.models import TOPICS

ALL_TOPICS = ";".join(f"{k}={i + 10}" for i, k in enumerate(TOPICS))


class FakeTelegram:
    id = 42

    async def get_chat(self, chat_id):
        return SimpleNamespace(title={-100: "Bot Lucru", -200: "LC_boutique.new"}[chat_id])

    async def get_chat_member(self, chat_id, user_id):
        return SimpleNamespace(status="administrator", can_delete_messages=True)


def make(topics=ALL_TOPICS, public_url="https://lc.up.railway.app"):
    cfg = Config(telegram_token="1:a", source_chat_id=-100, target_chat_id=-200, report_chat_id=-100,
                 data_dir=tempfile.mkdtemp(), topics=topics, public_url=public_url)
    bot = LCBoutiqueBot(cfg)
    bot.app = SimpleNamespace(bot=FakeTelegram())
    bot._web_runner = object()
    return bot


def claude_ok(bot):
    async def check():
        return True, "cheia și creditul funcționează."
    bot.analyzer.check = check


def test_all_good_report(monkeypatch):
    bot = make()
    claude_ok(bot)
    monkeypatch.setattr("lcboutique.health.os.path.ismount", lambda p: True)
    report = format_report(asyncio.run(run_checks(bot)), "🔎 Verificare:")
    assert "Totul e în regulă ✅" in report and "⚠️" not in report
    assert "„Bot Lucru”" in report and "„LC_boutique.new”" in report


def test_bad_key_is_explained_in_romanian():
    bot = make()
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    error = anthropic.AuthenticationError("invalid x-api-key", response=httpx.Response(401, request=request), body=None)

    async def create(**kw):
        raise error

    bot.analyzer.client = SimpleNamespace(messages=SimpleNamespace(create=create))
    ok, text = asyncio.run(bot.analyzer.check())
    assert not ok and "ANTHROPIC_API_KEY" in text
    report = format_report([(ok, "Claude: " + text), (True, "Grupul privat: ok")], "🔎")
    assert "Produsele NU se pot publica" in report


def test_missing_topics_and_volume_are_listed(monkeypatch):
    bot = make(topics="rochite=5", public_url="")
    claude_ok(bot)
    monkeypatch.setattr("lcboutique.health.os.path.ismount", lambda p: False)
    results = asyncio.run(run_checks(bot))
    report = format_report(results, "🔎")
    assert "Maiouri" in report and "Generate Domain" in report and "Attach Volume" in report
    assert "Botul merge, dar sunt 3 lucruri" in report
