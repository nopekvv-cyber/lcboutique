"""Botul Telegram: ascultă grupul sursă și publică pe canalul LC boutique."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime
from dataclasses import dataclass, field, replace
from pathlib import Path

from telegram import (
    LinkPreviewOptions,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    InputMediaVideo,
    MenuButtonWebApp,
    Message,
    ReplyParameters,
    Update,
    WebAppInfo,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest, RetryAfter, TelegramError
from telegram.ext import Application, ContextTypes, MessageHandler, filters

from .analyzer import AnalysisError, Analyzer
from .config import Config, PricingConfig
from .formatter import fits_caption, render_post, set_instagram_url, set_price
from .models import CATEGORY_ORDER, TOPICS
from .pipeline import Media, ReadyPost, build_posts
from .storage import Post as StoredPost
from .importer import legacy_post
from .schedule import TZ, Schedule, human_time
from .storage import Queued, Storage, new_post
from .topics import TopicStore, decode, encode, match_topic

log = logging.getLogger(__name__)

MAX_ALBUM = 10  # limita Telegram pentru un album
APP_LABEL = "🛍 Deschide aplicația"
APP_WELCOME = (
    "👋 Bună! Aici este aplicația LC boutique: produsele, prețurile, reducerile și programul de publicare.\n\n"
    "Apăsați butonul de mai jos (sau butonul „🛍 Deschide aplicația” de lângă locul unde scrieți)."
)
DUPLICATE_DAYS = 30  # același cod nu se republică automat în acest interval
SCHEDULER_TICK = 20  # secunde între verificările programului de publicare
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)  # fără previzualizarea linkului Instagram sub text
_POST_LINK = re.compile(r"t\.me/(?:c/\d+|\w+)/(\d+)")
_PRICE_CMD = re.compile(r"^/pre[tț](?:@\w+)?\s+(\d[\d ]*)\s*(?:lei)?\s*$", re.I)
PAUSE_BETWEEN_POSTS = 3.0  # evită limitele de trimitere ale Telegram
MAX_PHOTOS_FOR_ANALYSIS = 20  # câte poze vede Claude (se publică oricum toate)
PREVIEW_MAX_SIDE = 800  # rezoluția pozelor trimise la analiză (mai mică = mai ieftin)


@dataclass
class Sent:
    """Rezultatul publicării: mesajele trimise în grupul de vânzare."""

    text_message_id: int  # mesajul care conține textul (cu prețul)
    is_caption: bool  # textul e sub poze (caption) sau mesaj separat
    message_ids: list[int] = field(default_factory=list)
    media_group_ids: list[str] = field(default_factory=list)
    thread_id: int | None = None


@dataclass
class Unit:
    """O postare din grupul sursă: un album, o poză sau un text."""

    chat_id: int
    first_message_id: int
    photos: list[Media] = field(default_factory=list)
    videos: list[Media] = field(default_factory=list)
    texts: list[str] = field(default_factory=list)

    @property
    def has_media(self) -> bool:
        return bool(self.photos or self.videos)

    @property
    def has_text(self) -> bool:
        return any(t.strip() for t in self.texts)

    def add_message(self, msg: Message) -> None:
        if msg.photo:
            small = [p for p in msg.photo if max(getattr(p, "width", 0), getattr(p, "height", 0)) <= PREVIEW_MAX_SIDE]
            preview = (small[-1] if small else msg.photo[-1]).file_id
            self.photos.append(Media("photo", msg.photo[-1].file_id, preview))
        elif msg.video:
            self.videos.append(Media("video", msg.video.file_id))
        text = msg.caption or msg.text
        if text:
            self.texts.append(text)

    def merge(self, other: "Unit") -> None:
        self.first_message_id = min(self.first_message_id, other.first_message_id)
        self.photos += other.photos
        self.videos += other.videos
        self.texts += other.texts


class Timer:
    """Un apel întârziat care poate fi anulat/repornit."""

    def __init__(self) -> None:
        self._task: asyncio.Task | None = None

    def start(self, delay: float, coro_factory) -> None:
        self.cancel()

        async def runner() -> None:
            await asyncio.sleep(delay)
            self._task = None
            await coro_factory()

        self._task = asyncio.create_task(runner())

    def cancel(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
        self._task = None


class LCBoutiqueBot:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.analyzer = Analyzer(cfg.anthropic_model, cfg.anthropic_effort)
        set_instagram_url(cfg.instagram_url)
        self.topics = TopicStore(Path(cfg.data_dir) / "topics.json", cfg.topics)
        self.storage = Storage(Path(cfg.data_dir) / "lcboutique.db")
        self.app = Application.builder().token(cfg.telegram_token).post_init(self._on_startup).post_shutdown(self._on_shutdown).build()
        # /id în orice grup, canal sau topic: botul răspunde cu ID-ul (pentru configurare)
        self.app.add_handler(
            MessageHandler(filters.Regex(r"^/id(@\w+)?\s*$") & ~filters.UpdateType.EDITED, self.on_id)
        )
        self.app.add_handler(
            MessageHandler(filters.Regex(r"^/topics(@\w+)?\s*$") & ~filters.UpdateType.EDITED, self.on_topics)
        )
        self.app.add_handler(
            MessageHandler(filters.Regex(r"^/topic(@\w+)?(\s+.*)?$") & ~filters.UpdateType.EDITED, self.on_topic)
        )
        # /start, /app: butonul care deschide mini-aplicația de editare
        self.app.add_handler(
            MessageHandler(filters.Regex(r"^/(start|app|editare)(@\w+)?(\s.*)?$") & ~filters.UpdateType.EDITED, self.on_app)
        )
        # /edit ca răspuns la o postare veche a botului: o aduce în mini-aplicație
        self.app.add_handler(
            MessageHandler(filters.Regex(r"^/edit(@\w+)?\s*$") & filters.REPLY & ~filters.UpdateType.EDITED, self.on_edit)
        )
        # /importa (în chatul privat cu botul): adaugă în aplicație toate postările vechi ale botului
        self.app.add_handler(
            MessageHandler(filters.Regex(r"^/(importa|stop)(@\w+)?(\s+\d+)?\s*$") & ~filters.UpdateType.EDITED, self.on_import)
        )
        # /test: verificarea botului, cu raport în română
        self.app.add_handler(
            MessageHandler(filters.Regex(r"^/(test|verificare)(@\w+)?\s*$") & ~filters.UpdateType.EDITED, self.on_test)
        )
        # /actualizeaza (chatul privat): rescrie toate postările în formatul de acum
        self.app.add_handler(
            MessageHandler(filters.Regex(r"^/actualizeaza(@\w+)?\s*$") & ~filters.UpdateType.EDITED, self.on_refresh)
        )
        # orice text în chatul privat cu botul: răspunde cu butonul aplicației
        self.app.add_handler(
            MessageHandler(
                filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND & ~filters.UpdateType.EDITED,
                self.on_private_text,
            )
        )
        # /pret 750 ca răspuns la o postare (sau la confirmarea ✅): schimbă prețul postării
        self.app.add_handler(
            MessageHandler(filters.Regex(_PRICE_CMD) & filters.REPLY & ~filters.UpdateType.EDITED, self.on_price)
        )
        if cfg.target_chat_id:
            target = cfg.target_chat_id
            target_filter = (
                filters.Chat(username=target.lstrip("@")) if isinstance(target, str) else filters.Chat(target)
            )
            # învață topicurile din orice mesaj din grupul de vânzare (grup separat de handlere)
            self.app.add_handler(MessageHandler(target_filter, self.on_target_message), group=1)
        if cfg.is_configured:
            self.app.add_handler(
                MessageHandler(
                    filters.Chat(cfg.source_chat_id)
                    & ~filters.UpdateType.EDITED
                    & (filters.PHOTO | filters.VIDEO | filters.TEXT)
                    & ~filters.COMMAND,
                    self.on_message,
                )
            )
        self.app.add_error_handler(self.on_error)

        self._albums: dict[str, Unit] = {}
        self._album_timers: dict[str, Timer] = {}
        # poze fără text care așteaptă textul (sau text care așteaptă pozele)
        self._pending: Unit | None = None
        self._pending_timer = Timer()

        self._publish_timer = Timer()
        self._in_flight = 0
        self._publish_lock = asyncio.Lock()
        self._tasks: set[asyncio.Task] = set()
        self._max_seen_id = int(self.storage.get_settings().get("max_message_id", 0))
        self._import_task: asyncio.Task | None = None

    EDITABLE_SETTINGS = ("uah_to_lei", "usd_to_lei", "shipping_lei")

    @property
    def pricing(self) -> PricingConfig:
        """Setările de preț: cele din Railway, suprascrise de cele salvate din mini-aplicație."""
        saved = self.storage.get_settings()
        changes = {}
        for key in self.EDITABLE_SETTINGS:
            if key in saved:
                value = float(saved[key])
                changes[key] = int(value) if key == "shipping_lei" else value
        return replace(self.cfg.pricing, **changes)

    def run(self) -> None:
        if self.cfg.is_configured:
            log.info("LC boutique bot pornit. Sursă: %s → canal: %s", self.cfg.source_chat_id, self.cfg.target_chat_id)
        else:
            log.warning(
                "SOURCE_CHAT_ID / TARGET_CHAT_ID nu sunt setate. Botul răspunde doar la /id: "
                "scrieți /id în grupul sursă și în canal, apoi completați variabilele."
            )
        self.app.run_polling(allowed_updates=["message", "channel_post"])

    # ---------- primirea mesajelor ----------

    async def on_id(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat = update.effective_chat
        msg = update.effective_message
        if chat is None or msg is None:
            return
        log.info("/id în %r (%s): %s, topic %s", chat.title, chat.type, chat.id, msg.message_thread_id)
        text = f"ID-ul acestui chat ({chat.title or chat.type}):\n<code>{chat.id}</code>"
        if msg.is_topic_message and msg.message_thread_id:
            name = _topic_name(msg)
            key = self.topics.learn(name, msg.message_thread_id) if name else None
            await self._persist_topics()
            text += f"\n\nTopic nr. <code>{msg.message_thread_id}</code>"
            if key:
                text += f"\n✅ Aici se publică: <b>{TOPICS[key]}</b>"
                text += "\nDacă nu e corect, scrieți aici: <code>/topic Numele categoriei</code>"
            else:
                text += (
                    f"\n⚠️ Nu recunosc numele topicului ({name or 'necunoscut'})."
                    "\nScrieți aici, de exemplu: <code>/topic Maiouri</code>"
                )
        if chat.type == "channel":
            text += "\n\n(Acest mesaj și /id pot fi șterse din canal.)"
        await msg.reply_text(text, parse_mode=ParseMode.HTML)

    async def on_topic(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """/topic Maiouri — scris într-un topic: aici se publică produsele din categoria dată."""
        msg = update.effective_message
        if msg is None:
            return
        if not (msg.is_topic_message and msg.message_thread_id):
            await msg.reply_text("Scrieți comanda în interiorul topicului, ex.: /topic Maiouri")
            return
        name = (msg.text or "").split(maxsplit=1)[1] if len((msg.text or "").split()) > 1 else ""
        key = match_topic(name) if name else None
        if not key:
            options = "\n".join(f"• {n}" for n in TOPICS.values())
            await msg.reply_text(f"Nu recunosc categoria „{name}”. Categorii posibile:\n{options}")
            return
        self.topics.assign(key, msg.message_thread_id)
        self._clear_bad_thread(msg.message_thread_id)
        await self._persist_topics()
        await msg.reply_text(f"✅ Aici se publică: {TOPICS[key]}")

    async def on_topics(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        if msg is None:
            return
        await msg.reply_text(
            "Topicuri învățate (✅) și lipsă (❌):\n"
            + self.topics.status()
            + "\n\nPentru ❌: scrieți /id în topicul respectiv (sau /topic Nume)."
        )

    async def on_target_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        if msg and msg.message_id > self._max_seen_id:
            self._max_seen_id = msg.message_id
            self.storage.set_setting("max_message_id", str(msg.message_id))
        if msg and msg.is_topic_message and msg.message_thread_id:
            # doar topicurile încă necunoscute (nu suprascriem ce a fost setat cu /topic)
            if msg.message_thread_id in self.topics.threads.values():
                return
            name = _topic_name(msg)
            if name and self.topics.learn(name, msg.message_thread_id):
                await self._persist_topics()

    async def _on_startup(self, app: Application) -> None:
        await self._load_saved_topics(app)
        from .webapp import start_webapp

        try:
            self._web_runner = await start_webapp(self, self.cfg.webapp_port)
        except OSError:
            log.exception("Mini-aplicația nu a putut porni pe portul %s", self.cfg.webapp_port)
        if self.cfg.public_url:
            try:
                await app.bot.set_chat_menu_button(
                    menu_button=MenuButtonWebApp(APP_LABEL, WebAppInfo(self.cfg.public_url))
                )
            except TelegramError:
                log.exception("Nu am putut seta butonul mini-aplicației")
        else:
            log.warning("PUBLIC_URL lipsește: generați un domeniu în Railway ca să meargă mini-aplicația.")
        if self.cfg.is_configured:
            # raportul de pornire, în grupul privat (nu blochează pornirea botului)
            self._spawn(self._send_health_report("🔎 Botul a pornit. Verificare:"))
            # publicarea programată + ce a rămas în coadă de dinainte de repornire
            self._spawn(self._scheduler_loop())
            # butonul fixat al aplicației, trimis o dată administratoarelor grupului privat
            self._spawn(self._greet_editors())
            self._schedule_publish()

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _send_health_report(self, title: str, chat_id: int | None = None) -> None:
        from .health import format_report, run_checks

        try:
            text = format_report(await run_checks(self), title)
        except Exception:
            log.exception("Verificarea a eșuat")
            text = f"{title}\n\n⚠️ Verificarea nu a putut rula. Trimiteți poza din Railway → Deploy Logs."
        try:
            await self.app.bot.send_message(chat_id or self.cfg.report_chat_id, text)
        except TelegramError:
            log.exception("Nu am putut trimite raportul de verificare")

    # ---------- actualizarea tuturor postărilor ----------

    @property
    def refresh_running(self) -> bool:
        task = getattr(self, "_refresh_task", None)
        return task is not None and not task.done()

    def start_refresh(self, report_chat_id: int) -> int:
        """Pornește în fundal rescrierea tuturor postărilor din aplicație. Întoarce câte sunt."""
        total = self.storage.count()
        if not self.refresh_running and total:
            self._refresh_task = asyncio.create_task(self._refresh_all(report_chat_id))
        return total

    async def _refresh_all(self, report_chat_id: int) -> None:
        done = failed = 0
        offset = 0
        while posts := self.storage.list_posts(limit=100, offset=offset):
            offset += len(posts)
            for post in posts:
                try:
                    await self._edit_text(post, render_post(post.product, post.price_lei, post.extra))
                    done += 1
                except RetryAfter as exc:
                    delay = exc.retry_after.total_seconds() if hasattr(exc.retry_after, "total_seconds") else exc.retry_after
                    await asyncio.sleep(float(delay) + 1)
                    failed += 1
                except (TelegramError, ValueError):
                    log.exception("Actualizarea postării %s a eșuat", post.id)
                    failed += 1
                await asyncio.sleep(1.1)  # Telegram permite ~1 editare pe secundă
        text = f"✅ Am actualizat {done} postări în formatul nou."
        if failed:
            text += f" {failed} nu s-au putut actualiza (probabil au fost șterse din grup)."
        try:
            await self.app.bot.send_message(report_chat_id, text)
        except TelegramError:
            log.exception("Nu am putut trimite raportul actualizării")

    async def on_refresh(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        chat = update.effective_chat
        if msg is None or chat is None:
            return
        allowed = chat.id in (self.cfg.source_chat_id, self.cfg.report_chat_id) or (
            chat.type == "private" and msg.from_user and await self.user_can_edit(msg.from_user.id)
        )
        if not allowed:
            return
        if self.refresh_running:
            await msg.reply_text("Actualizarea rulează deja. Vă scriu când e gata.")
            return
        total = self.start_refresh(chat.id)
        await msg.reply_text(
            f"⏳ Actualizez {total} postări (cam {max(1, round(total * 1.2 / 60))} min). Vă scriu când e gata."
            if total else "Nu sunt postări în aplicație. Aduceți-le întâi cu /importa."
        )

    async def on_test(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        chat = update.effective_chat
        if msg is None or chat is None:
            return
        allowed = chat.id in (self.cfg.source_chat_id, self.cfg.report_chat_id) or (
            chat.type == "private" and msg.from_user and await self.user_can_edit(msg.from_user.id)
        )
        if not allowed:
            return
        await msg.reply_text("🔎 Verific… (câteva secunde)")
        await self._send_health_report("🔎 Rezultatul verificării:", chat.id)

    async def _on_shutdown(self, app: Application) -> None:
        runner = getattr(self, "_web_runner", None)
        if runner:
            await runner.cleanup()

    async def on_app(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        chat = update.effective_chat
        if msg is None or chat is None:
            return
        if chat.type != "private" and not (msg.text or "").startswith(("/app", "/editare")):
            return  # /start în grupuri nu ne privește
        if not self.cfg.public_url:
            await msg.reply_text(
                "Mini-aplicația nu e activă încă: în Railway → Settings → Networking apăsați „Generate Domain”."
            )
            return
        if chat.type == "private":
            if not (msg.from_user and await self.user_can_edit(msg.from_user.id)):
                await msg.reply_text("Bună! Acesta este asistentul LC boutique.")
                return
            await self._send_app_button(chat.id)
            return
        # în grupuri Telegram nu permite butoane de mini-aplicație: trimitem spre chatul privat
        button = InlineKeyboardButton(APP_LABEL, url=f"https://t.me/{self.app.bot.username}?start=app")
        await msg.reply_text(
            "Aplicația se deschide din chatul privat cu botul:", reply_markup=InlineKeyboardMarkup([[button]])
        )

    def _app_markup(self) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup([[InlineKeyboardButton(APP_LABEL, web_app=WebAppInfo(self.cfg.public_url))]])

    async def _send_app_button(self, chat_id: int, pin: bool = True) -> bool:
        """Mesajul cu butonul mare al aplicației, fixat sus în chatul privat."""
        try:
            sent = await self.app.bot.send_message(chat_id, APP_WELCOME, reply_markup=self._app_markup())
            if pin:
                await self.app.bot.pin_chat_message(chat_id, sent.message_id, disable_notification=True)
        except TelegramError:
            log.info("Nu am putut trimite butonul aplicației în chatul %s", chat_id)
            return False
        self.storage.set_setting(f"app_button:{chat_id}", self.cfg.public_url)
        return True

    async def _greet_editors(self) -> None:
        """După pornire: administratoarele grupului privat primesc (o dată) butonul fixat al aplicației."""
        if not self.cfg.public_url:
            return
        try:
            admins = await self.app.bot.get_chat_administrators(self.cfg.source_chat_id)
        except TelegramError:
            return
        saved = self.storage.get_settings()
        for admin in admins:
            user = admin.user
            if user.is_bot or saved.get(f"app_button:{user.id}") == self.cfg.public_url:
                continue
            # merge doar dacă persoana a scris măcar o dată botului (regula Telegram)
            await self._send_app_button(user.id)

    async def on_private_text(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Orice mesaj în chatul privat → butonul aplicației (fără să mai caute comanda)."""
        msg = update.effective_message
        if msg is None or msg.from_user is None or not self.cfg.public_url:
            return
        if await self.user_can_edit(msg.from_user.id):
            await msg.reply_text("Apăsați ca să deschideți aplicația 👇", reply_markup=self._app_markup())

    async def _load_saved_topics(self, app: Application) -> None:
        try:
            saved = decode((await app.bot.get_my_description()).description)
        except TelegramError:
            log.exception("Nu am putut citi topicurile salvate")
            return
        self.topics.merge_saved(saved)
        for thread in self._bad_threads():
            self.topics.forget(thread)  # ex. din variabila TOPICS, dar topicul a fost șters
        log.info("Topicuri cunoscute: %d din %d", len(self.topics.threads), len(TOPICS))

    def _clear_bad_thread(self, thread_id: int) -> None:
        bad = self._bad_threads()
        if thread_id in bad:
            self.storage.set_setting("bad_threads", ",".join(str(t) for t in sorted(bad - {thread_id})))

    def _bad_threads(self) -> set[int]:
        raw = self.storage.get_settings().get("bad_threads", "")
        return {int(x) for x in str(raw).split(",") if x.strip().isdigit()}

    async def _forget_thread(self, thread_id: int) -> list[str]:
        """Topicul nu mai există în grup: îl uităm, ca produsele să nu rămână blocate."""
        keys = self.topics.forget(thread_id)
        self.storage.set_setting("bad_threads", ",".join(str(t) for t in sorted(self._bad_threads() | {thread_id})))
        await self._persist_topics()
        return keys

    async def _persist_topics(self) -> None:
        """Salvează topicurile în descrierea botului, ca să rămână și după redeploy."""
        try:
            await self.app.bot.set_my_description(encode(self.topics.threads))
        except TelegramError:
            log.exception("Nu am putut salva topicurile în Telegram")

    async def on_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        if msg is None:
            return
        if self.cfg.allowed_user_ids and msg.from_user and msg.from_user.id not in self.cfg.allowed_user_ids:
            return

        if msg.media_group_id:
            key = msg.media_group_id
            unit = self._albums.get(key)
            if unit is None:
                unit = self._albums[key] = Unit(msg.chat_id, msg.message_id)
                self._album_timers[key] = Timer()
            unit.first_message_id = min(unit.first_message_id, msg.message_id)
            unit.add_message(msg)
            self._album_timers[key].start(self.cfg.album_wait, lambda: self._album_done(key))
        else:
            unit = Unit(msg.chat_id, msg.message_id)
            unit.add_message(msg)
            await self._unit_ready(unit)

    async def _album_done(self, key: str) -> None:
        unit = self._albums.pop(key, None)
        self._album_timers.pop(key, None)
        if unit:
            await self._unit_ready(unit)

    async def _unit_ready(self, unit: Unit) -> None:
        """Adună pozele până la text: textul (descrierea) închide produsul.

        Un produs poate veni ca mai multe albume/poze la rând (ex. 20 de poze = 2 albume),
        cu descrierea pe ultimele poze sau într-un mesaj separat după ele. Dacă textul
        vine primul, pozele trimise imediat după el se atașează lui.
        """
        pending = self._pending

        if not unit.has_text:
            if pending and not pending.has_media:
                # textul a venit înaintea pozelor
                self._pending = None
                self._pending_timer.cancel()
                pending.merge(unit)
                self._process_later(pending)
                return
            if pending:
                pending.merge(unit)  # încă poze ale aceluiași produs
            else:
                self._pending = unit
            # așteptăm textul; fiecare poză nouă prelungește așteptarea
            self._pending_timer.start(self.cfg.photos_wait, self._flush_pending)
            return

        # a venit textul: luăm și albumele începute înaintea lui, care încă se adună
        earlier = sorted(
            (k for k, a in self._albums.items() if a.first_message_id < unit.first_message_id),
            key=lambda k: self._albums[k].first_message_id,
        )
        collected: Unit | None = pending if pending and pending.has_media else None
        if pending and not pending.has_media:
            await self._flush_pending()  # text anterior rămas fără poze
        self._pending = None
        self._pending_timer.cancel()
        for key in earlier:
            album = self._albums.pop(key)
            self._album_timers.pop(key).cancel()
            if collected is None:
                collected = album
            else:
                collected.merge(album)

        if collected is not None:
            collected.merge(unit)
            self._process_later(collected)
        elif unit.has_media:
            self._process_later(unit)
        else:
            # doar text: așteptăm pozele
            self._pending = unit
            self._pending_timer.start(self.cfg.pair_wait, self._flush_pending)

    async def _flush_pending(self) -> None:
        unit, self._pending = self._pending, None
        self._pending_timer.cancel()
        if unit is None:
            return
        if unit.has_media:
            self._process_later(unit)  # poze fără text: încercăm oricum
        else:
            await self._report(
                unit.chat_id,
                unit.first_message_id,
                "⚠️ Am primit doar text, fără poze — nu am publicat nimic. "
                "Trimiteți pozele împreună cu textul (sau imediat după el).",
            )

    # ---------- procesarea ----------

    def _process_later(self, unit: Unit) -> None:
        self._in_flight += 1
        task = asyncio.create_task(self._process(unit))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _process(self, unit: Unit) -> None:
        try:
            photos_bytes = [
                await self._download(m.preview_id or m.file_id) for m in unit.photos[:MAX_PHOTOS_FOR_ANALYSIS]
            ]
            text = "\n\n".join(unit.texts)
            analysis = await self.analyzer.analyze(text, photos_bytes)
            result = build_posts(analysis, unit.photos, unit.videos, self.pricing, text)
            for post in result.posts:
                post.source_chat_id = unit.chat_id
                post.source_message_id = unit.first_message_id
                await self._enqueue(post)
            if result.problems:
                await self._report(unit.chat_id, unit.first_message_id, "⚠️ " + "\n⚠️ ".join(result.problems))
        except AnalysisError as exc:
            await self._report(unit.chat_id, unit.first_message_id, f"❌ Nu am putut procesa produsul: {exc}")
        except Exception:
            log.exception("Eroare la procesarea mesajului %s", unit.first_message_id)
            await self._report(unit.chat_id, unit.first_message_id, "❌ Eroare neașteptată la procesarea produsului.")
        finally:
            self._in_flight -= 1
            self._schedule_publish()

    async def _download(self, file_id: str) -> bytes:
        tg_file = await self.app.bot.get_file(file_id)
        return bytes(await tg_file.download_as_bytearray())

    # ---------- publicarea ----------

    @property
    def schedule(self) -> Schedule:
        return Schedule.from_settings(self.storage.get_settings())

    async def _enqueue(self, post: ReadyPost) -> None:
        """Pune produsul în coadă (sau îl refuză dacă același cod e deja publicat/în coadă)."""
        code = post.product.code if post.product else ""
        found = self.storage.find_code(code, time.time() - DUPLICATE_DAYS * 86400) if code else None
        if found:
            where, item_id, when = found
            date = datetime.fromtimestamp(when, TZ).strftime("%d.%m")
            text = (
                f"⚠️ Codul {code} e deja în coada de publicare (nr. {item_id}). Nu l-am pus a doua oară."
                if where == "queue"
                else f"⚠️ Codul {code} a fost deja publicat pe {date} (nr. {item_id}). Nu l-am publicat din nou.\n"
                "Ca să apară sus, deschideți-l în aplicație → „Ridică sus în topic”. Dacă vreți totuși o postare "
                "nouă, ștergeți-o pe cea veche din aplicație și trimiteți produsul din nou."
            )
            await self._report(post.source_chat_id, post.source_message_id, text)
            return
        item = self.storage.enqueue(
            Queued(
                id=0, created_at=time.time(), position=0, category=post.category,
                product=post.product.model_dump() if post.product else {}, price_lei=post.price_lei,
                media=[m.__dict__ for m in post.media], calc=post.calc, summary=post.summary,
                source_chat_id=post.source_chat_id, source_message_id=post.source_message_id,
            )
        )
        schedule = self.schedule
        if schedule.scheduled and self.cfg.confirm_in_source:
            queue = self.storage.list_queue()
            now = datetime.now(TZ)
            times = schedule.estimate(len(queue), now)
            index = next((i for i, q in enumerate(queue) if q.id == item.id), len(queue) - 1)
            when = human_time(times[index], now) if index < len(times) else "curând"
            await self._report(
                post.source_chat_id, post.source_message_id,
                f"🕒 Programat {when} (locul {index + 1} în coadă): {post.summary.splitlines()[0]}",
            )

    def _schedule_publish(self) -> None:
        if not self.schedule.scheduled:
            self._publish_timer.start(self.cfg.publish_delay, self._publish_due)

    async def _publish_due(self) -> None:
        """Mod „imediat": publică tot ce e în coadă, după ce s-a terminat lotul trimis."""
        if self.schedule.scheduled:
            return
        if self._in_flight or self._pending or self._albums:
            # mai sunt produse în lucru: așteptăm ca lotul să fie complet
            self._publish_timer.start(max(self.cfg.publish_delay, 5.0), self._publish_due)
            return
        queue = self.storage.list_queue()
        # gruparea pe categorii (sortare stabilă: ordinea din coadă se păstrează)
        order = {key: i for i, key in enumerate(CATEGORY_ORDER)}
        await self.publish_items(sorted(queue, key=lambda q: order.get(q.category, len(order))))

    async def _scheduler_loop(self) -> None:
        """Mod „programat": la fiecare oră din program publică următoarele produse din coadă."""
        while True:
            try:
                await self._scheduler_tick(datetime.now(TZ))
            except Exception:
                log.exception("Eroare în programarea publicării")
            await asyncio.sleep(SCHEDULER_TICK)

    async def _scheduler_tick(self, now: datetime) -> None:
        schedule = self.schedule
        if not schedule.scheduled:
            return
        latest = schedule.latest_slot(now)
        if latest is None:
            return
        slot, count = latest
        last = self.storage.get_settings().get("last_slot")
        self.storage.set_setting("last_slot", slot.isoformat())
        if last is None or datetime.fromisoformat(last) >= slot:
            return  # prima pornire sau ora asta a fost deja făcută (nu recuperăm orele pierdute)
        await self.publish_items(self.storage.list_queue()[:count])

    async def publish_items(self, items: list[Queued]) -> int:
        """Publică produsele din coadă, pe rând. Întoarce câte au reușit."""
        done = 0
        async with self._publish_lock:
            for n, item in enumerate(items):
                if self.storage.get_queued(item.id) is None:
                    continue  # scos din coadă între timp
                if n:
                    await asyncio.sleep(PAUSE_BETWEEN_POSTS)
                if await self._publish_one(item):
                    done += 1
        return done

    async def _publish_one(self, item: Queued) -> bool:
        topic = TOPICS.get(item.category, item.category)
        try:
            text = render_post(item.product, item.price_lei, item.extra)
            media = [Media(**m) for m in item.media]
            sent, lost_topic = await self._send_to_topic(text, media, item.category)
        except (TelegramError, ValueError) as exc:
            log.exception("Publicarea a eșuat")
            # nu blocăm coada: produsul trece la final și încercăm din nou data viitoare
            fails = int(item.extra.get("fails", 0)) + 1
            item.extra["fails"] = fails
            self.storage.update_queued(item)
            self.storage.move_queued(item.id, "last")
            if fails == 1:
                await self._report(
                    item.source_chat_id, item.source_message_id,
                    f"❌ Nu am putut publica acum ({exc}). Produsul rămâne la Programate și încerc din nou mai târziu.",
                )
            return False
        item.extra.pop("fails", None)
        if lost_topic:
            await self._report(
                item.source_chat_id, item.source_message_id,
                f"⚠️ Topicul „{topic}” nu mai există în grup (a fost șters sau recreat), "
                "așa că am publicat în General.\n"
                f"Ca să repar: intrați în topicul „{topic}” din grup și scrieți acolo /id",
            )
        self.storage.delete_queued(item.id)
        stored = self.storage.add_post(
            new_post(
                category=item.category, product=item.product, price_lei=item.price_lei,
                text_message_id=sent.text_message_id, is_caption=sent.is_caption, message_ids=sent.message_ids,
                media_group_ids=sent.media_group_ids, media=item.media, thread_id=sent.thread_id,
                calc=item.calc, extra=dict(item.extra),
            )
        )
        if self.cfg.confirm_in_source:
            where = (
                f"în topicul „{topic}”"
                if sent.thread_id
                else f"în General (topicul „{topic}” nu e învățat — scrieți /id în el)"
            )
            await self._report(
                item.source_chat_id, item.source_message_id,
                f"✅ Publicat {where} (nr. {stored.id}): {item.summary}\n"
                f"{self._post_link(sent.text_message_id)}\n"
                "Alt preț? Răspundeți la acest mesaj cu: /pret 750",
            )
        return True

    async def _send_to_topic(self, text: str, media: list[Media], category: str) -> tuple[Sent, bool]:
        """Ca _send, dar dacă topicul a fost șters îl uită și publică în General. (Sent, topic_pierdut)"""
        try:
            return await self._send(text, media, category), False
        except BadRequest as exc:
            thread = self.topics.thread_for(category)
            if thread is None or "thread not found" not in str(exc).lower():
                raise
        await self._forget_thread(thread)
        return await self._send(text, media, category), True

    async def _send(self, text: str, media: list[Media], category: str) -> Sent:
        """Publică textul și pozele în topicul categoriei: întâi pozele, textul la final.

        Dacă publicarea se oprește la jumătate, șterge ce a apucat să trimită (fără poze dublate la reîncercare).
        """
        result = Sent(0, False)
        try:
            return await self._send_parts(text, media, category, result)
        except Exception:
            await self._delete_messages(result.message_ids)
            raise

    async def _send_parts(self, text: str, media: list[Media], category: str, result: Sent) -> Sent:
        bot = self.app.bot
        chat = self.cfg.target_chat_id
        thread_id = self.topics.thread_for(category)
        if thread_id == 1:
            thread_id = None  # „General" nu primește message_thread_id (Telegram îl refuză)
        topic = {"message_thread_id": thread_id}
        if not media:
            msg = await _retry(lambda: bot.send_message(chat, text, parse_mode=ParseMode.HTML, link_preview_options=NO_PREVIEW, **topic))
            return Sent(msg.message_id, False, [msg.message_id], [], thread_id)

        caption_on_media = fits_caption(text)
        chunks = split_albums(media)
        result.is_caption, result.thread_id = caption_on_media, thread_id
        for n, chunk in enumerate(chunks):
            if n:
                await asyncio.sleep(PAUSE_BETWEEN_POSTS)  # multe albume la rând: evităm limitele Telegram
            items = []
            for i, m in enumerate(chunk):
                # textul la final: pe ultimul album (Telegram îl afișează sub album)
                caption = text if (caption_on_media and n == len(chunks) - 1 and i == 0) else None
                cls = InputMediaPhoto if m.kind == "photo" else InputMediaVideo
                items.append(cls(m.file_id, caption=caption, parse_mode=ParseMode.HTML if caption else None))
            if len(items) == 1:
                one = items[0]
                send = bot.send_photo if chunk[0].kind == "photo" else bot.send_video
                sent = [await _retry(lambda: send(chat, one.media, caption=one.caption, parse_mode=one.parse_mode, **topic))]
            else:
                sent = list(await _retry(lambda: bot.send_media_group(chat, items, **topic)))
            result.message_ids += [m.message_id for m in sent]
            result.media_group_ids += [m.media_group_id for m in sent[:1] if getattr(m, "media_group_id", None)]
            result.text_message_id = sent[0].message_id
        if not caption_on_media:
            msg = await _retry(lambda: bot.send_message(chat, text, parse_mode=ParseMode.HTML, link_preview_options=NO_PREVIEW, **topic))
            result.text_message_id = msg.message_id
            result.message_ids.append(msg.message_id)
        return result

    def _post_link(self, message_id: int) -> str:
        chat = self.cfg.target_chat_id
        if isinstance(chat, str):
            return f"https://t.me/{chat.lstrip('@')}/{message_id}"
        return f"https://t.me/c/{str(chat).removeprefix('-100')}/{message_id}"

    def _is_target_chat(self, chat) -> bool:
        target = self.cfg.target_chat_id
        if isinstance(target, str):
            return (chat.username or "").lower() == target.lstrip("@").lower()
        return chat.id == target

    # ---------- editarea postărilor (comanda /pret și mini-aplicația) ----------

    async def edit_post(
        self, post: StoredPost, product: dict, price_lei: int, category: str, repost: bool = False,
        extra: dict | None = None,
    ) -> StoredPost:
        """Rescrie postarea cu datele noi. Dacă se schimbă topicul (sau repost=True), postarea e republicată.

        extra: reducerea și stocul ({"old_price": 790, "sold_out": False}); None = rămân cum erau.
        """
        extra = {**post.extra, **(extra or {})}
        new_text = render_post(product, price_lei, extra)
        if fits_caption(new_text) is False and post.is_caption:
            raise ValueError("Textul este prea lung pentru a fi sub poze (maxim 1024 de caractere).")
        legacy = post.extra.get("legacy", False)
        if repost and legacy:
            raise ValueError("Postare veche: nu o pot republica (nu îi știu toate pozele).")
        moved = repost or (
            not legacy and category != post.category and self.topics.thread_for(category) != post.thread_id
        )
        if moved:
            media = [Media(**m) for m in post.media]
            sent, _ = await self._send_to_topic(new_text, media, category)
            await self._delete_messages(post.message_ids)
            post.text_message_id, post.is_caption = sent.text_message_id, sent.is_caption
            post.message_ids, post.media_group_ids, post.thread_id = (
                sent.message_ids, sent.media_group_ids, sent.thread_id,
            )
        else:
            await self._edit_text(post, new_text)
        post.product, post.price_lei, post.category, post.extra = product, price_lei, category, extra
        self.storage.update_post(post)
        return post

    async def _edit_text(self, post: StoredPost, new_text: str) -> None:
        bot = self.app.bot
        try:
            if post.is_caption:
                await bot.edit_message_caption(
                    self.cfg.target_chat_id, post.text_message_id, caption=new_text, parse_mode=ParseMode.HTML
                )
            else:
                await bot.edit_message_text(
                    new_text, self.cfg.target_chat_id, post.text_message_id, parse_mode=ParseMode.HTML,
                    link_preview_options=NO_PREVIEW,
                )
        except BadRequest as exc:
            if "not modified" not in str(exc).lower():
                raise

    async def remove_photo(self, post: StoredPost, index: int) -> StoredPost:
        """Scoate o poză din postare (șterge mesajul ei din grup). Textul rămâne pe altă poză."""
        if post.extra.get("legacy"):
            raise ValueError("Postare veche: pozele se pot șterge doar direct din Telegram.")
        if not 0 <= index < len(post.media):
            raise ValueError("Poza nu există.")
        if len(post.media) == 1:
            raise ValueError("Postarea trebuie să aibă cel puțin o poză.")
        media_ids = post.message_ids[: len(post.media)]
        removed_id = media_ids[index]
        if post.is_caption and removed_id == post.text_message_id:
            # textul era sub această poză: îl punem pe poza următoare (sau pe cea dinainte)
            holder = media_ids[index + 1] if index + 1 < len(media_ids) else media_ids[index - 1]
            text = render_post(post.product, post.price_lei, post.extra)
            await self.app.bot.edit_message_caption(
                self.cfg.target_chat_id, holder, caption=text, parse_mode=ParseMode.HTML
            )
            post.text_message_id = holder
        await self._delete_messages([removed_id])
        post.media = post.media[:index] + post.media[index + 1 :]
        post.message_ids = [m for m in post.message_ids if m != removed_id]
        self.storage.update_post(post)
        return post

    async def delete_post(self, post: StoredPost) -> None:
        if post.extra.get("legacy"):
            raise ValueError("Postare veche: ștergeți-o direct din Telegram (botul nu îi știe toate pozele).")
        await self._delete_messages(post.message_ids)
        self.storage.delete_post(post.id)

    async def _delete_messages(self, message_ids: list[int]) -> None:
        if not message_ids:
            return
        try:
            await self.app.bot.delete_messages(self.cfg.target_chat_id, message_ids)
        except TelegramError:
            log.exception("Nu am putut șterge mesajele %s", message_ids)

    # ---------- postările vechi ----------

    def _category_for_thread(self, thread_id: int | None) -> str:
        for key, thread in self.topics.threads.items():
            if thread_id and thread == thread_id:
                return key
        return ""

    def _import_message(self, msg: Message, message_id: int, thread_id: int | None) -> StoredPost | None:
        """Adaugă în baza de date o postare veche a botului (dacă nu e deja)."""
        existing = self.storage.find_by_message(message_id, msg.media_group_id)
        if existing:
            return existing
        legacy = _legacy_text(msg)
        if legacy is None:
            return None
        photo = None
        if msg.photo:
            small = [p for p in msg.photo if max(p.width, p.height) <= PREVIEW_MAX_SIDE]
            preview = (small[-1] if small else msg.photo[-1]).file_id
            photo = {"kind": "photo", "file_id": msg.photo[-1].file_id, "preview_id": preview}
        post = legacy_post(
            legacy[0], legacy[1], message_id, self._category_for_thread(thread_id), msg.media_group_id, photo
        )
        if post is None:
            return None
        post.thread_id = thread_id
        return self.storage.add_post(post)

    async def on_edit(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """/edit ca răspuns la o postare a botului în grupul de vânzare (doar administratoare)."""
        msg = update.effective_message
        chat = update.effective_chat
        if msg is None or chat is None or not self._is_target_chat(chat):
            return
        if not await self._is_admin(chat.id, msg):
            return
        reply = msg.reply_to_message
        post = None
        if reply.from_user and reply.from_user.id == self.app.bot.id:
            post = self._import_message(reply, reply.message_id, reply.message_thread_id if reply.is_topic_message else None)
        try:
            await msg.delete()
        except TelegramError:
            pass
        text = (
            f"✅ Postarea „{post.product.get('title')}” e în mini-aplicație (nr. {post.id})."
            if post
            else "⚠️ /edit merge doar ca răspuns la textul cu prețul al unei postări publicate de bot."
        )
        await self._report(self.cfg.report_chat_id, 0, text)

    async def on_import(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        chat = update.effective_chat
        if msg is None or chat is None:
            return
        if chat.type != "private" or not (msg.from_user and await self.user_can_edit(msg.from_user.id)):
            if chat.type == "private":
                return
            await msg.reply_text("Scrieți /importa în chatul privat cu botul.")
            return
        words = (msg.text or "").split()
        if words[0].lstrip("/").startswith("stop"):
            if self._import_task and not self._import_task.done():
                self._import_task.cancel()
                await msg.reply_text("Importul a fost oprit.")
            return
        if self._import_task and not self._import_task.done():
            await msg.reply_text("Importul rulează deja. /stop îl oprește.")
            return
        latest = max(
            [int(words[1])] if len(words) > 1 else
            [self._max_seen_id] + [p.text_message_id for p in self.storage.list_posts(limit=1)]
        )
        if latest <= 0:
            await msg.reply_text(
                "Nu știu încă ultimul mesaj din grupul de vânzare. Deschideți ultima postare, apăsați „Copy link” "
                "și scrieți /importa urmat de numărul de la finalul linkului (ex. /importa 13600)."
            )
            return
        self._import_task = asyncio.create_task(self._import_history(chat.id, latest))

    async def _import_history(self, dump_chat_id: int, latest_id: int) -> None:
        """Parcurge mesajele grupului (de la cel mai nou spre cel mai vechi) și importă postările botului.

        Botul nu poate citi istoria grupului, așa că redirecționează fiecare mesaj în chatul privat
        (fără notificare), îl citește și îl șterge imediat.
        """
        bot = self.app.bot
        status = await bot.send_message(
            dump_chat_id, f"⏳ Încep importul: {latest_id} mesaje de verificat. Mesajele care apar pentru o "
            "clipă aici se șterg singure. /stop oprește importul."
        )
        found = 0
        try:
            for message_id in range(latest_id, 0, -1):
                if self.storage.find_by_message(message_id) is None:
                    found += await self._import_one(dump_chat_id, message_id)
                if message_id % 250 == 0:
                    try:
                        await status.edit_text(f"⏳ Import: am ajuns la mesajul {message_id}. Postări găsite: {found}.")
                    except TelegramError:
                        pass
            await status.edit_text(f"✅ Import terminat. Postări vechi adăugate în aplicație: {found}.")
        except asyncio.CancelledError:
            await status.edit_text(f"⏹ Import oprit. Postări adăugate până acum: {found}.")
            raise
        except TelegramError as exc:
            log.exception("Importul a eșuat")
            await status.edit_text(f"❌ Importul s-a oprit: {exc}. Postări adăugate: {found}.")

    async def _import_one(self, dump_chat_id: int, message_id: int) -> int:
        bot = self.app.bot
        for _ in range(5):
            try:
                copy = await bot.forward_message(
                    dump_chat_id, self.cfg.target_chat_id, message_id, disable_notification=True
                )
                break
            except RetryAfter as exc:
                delay = exc.retry_after.total_seconds() if hasattr(exc.retry_after, "total_seconds") else exc.retry_after
                await asyncio.sleep(float(delay) + 1)
            except BadRequest:
                return 0  # mesaj șters, mesaj de serviciu etc.
        else:
            return 0
        try:
            await copy.delete()
        except TelegramError:
            pass
        origin = copy.forward_origin
        sender = getattr(origin, "sender_user", None)
        if sender is None or sender.id != bot.id:
            return 0
        return 1 if self._import_message(copy, message_id, None) else 0

    async def on_price(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """/pret 750 ca răspuns la postare (grupul de vânzare) sau la confirmarea ✅ (grupul privat)."""
        msg = update.effective_message
        chat = update.effective_chat
        if msg is None or chat is None or msg.reply_to_message is None:
            return
        price = int(_PRICE_CMD.match(msg.text or "").group(1).replace(" ", ""))
        reply = msg.reply_to_message
        in_sales_group = self._is_target_chat(chat)

        if in_sales_group:
            # în grupul de vânzare: doar administratorii, ca răspuns la postarea botului
            if not await self._is_admin(chat.id, msg):
                return
            if reply.from_user is None or reply.from_user.id != self.app.bot.id:
                return
            post = self.storage.find_by_message(reply.message_id, reply.media_group_id)
        elif chat.id in (self.cfg.source_chat_id, self.cfg.report_chat_id):
            if self.cfg.allowed_user_ids and msg.from_user and msg.from_user.id not in self.cfg.allowed_user_ids:
                return
            match = _POST_LINK.search(reply.text or "")
            post = self.storage.find_by_message(int(match.group(1))) if match else None
        else:
            return

        try:
            if post is not None:
                await self.edit_post(post, post.product, price, post.category)
            elif in_sales_group and (old := _legacy_text(reply)):
                # postare publicată înainte de baza de date: schimbăm doar cifra
                new_text = set_price(old[0], price)
                if new_text is None:
                    raise ValueError("Nu găsesc rândul cu prețul în această postare.")
                await self._edit_text(new_post(
                    category="", product={}, price_lei=price, text_message_id=reply.message_id,
                    is_caption=old[1], message_ids=[], media_group_ids=[], media=[], thread_id=None,
                ), new_text)
            else:
                await msg.reply_text("Răspundeți cu /pret 750 la postarea botului sau la confirmarea ✅.")
                return
        except (TelegramError, ValueError) as exc:
            await msg.reply_text(f"❌ Nu am putut schimba prețul: {exc}")
            return

        if in_sales_group:
            try:
                await msg.delete()  # comanda nu rămâne vizibilă clientelor
            except TelegramError:
                pass
        else:
            await msg.reply_text(f"✅ Prețul a fost schimbat: {price} lei")

    async def _is_admin(self, chat_id: int, msg: Message) -> bool:
        if msg.sender_chat and msg.sender_chat.id == chat_id:
            return True  # administrator care scrie anonim, în numele grupului
        if msg.from_user is None:
            return False
        return await self.user_can_edit(msg.from_user.id, chats=(chat_id,))

    async def user_can_edit(self, user_id: int, chats: tuple | None = None) -> bool:
        """Proprietara/ajutoarele: din ALLOWED_USER_IDS, membre ale grupului privat sau admine în grupul de vânzare."""
        if user_id in self.cfg.allowed_user_ids:
            return True
        bot = self.app.bot
        checks = chats or (self.cfg.source_chat_id, self.cfg.target_chat_id)
        for chat_id in checks:
            if not chat_id:
                continue
            try:
                member = await bot.get_chat_member(chat_id, user_id)
            except TelegramError:
                continue
            if member.status in ("administrator", "creator", "owner"):
                return True
            if chat_id == self.cfg.source_chat_id and member.status in ("member", "restricted"):
                return True
        return False

    async def _report(self, chat_id: int, reply_to: int, text: str) -> None:
        """Mesaj pentru proprietară (în grupul sursă sau în chatul de rapoarte)."""
        target = self.cfg.report_chat_id
        reply = ReplyParameters(reply_to, allow_sending_without_reply=True) if reply_to and target == chat_id else None
        try:
            await self.app.bot.send_message(target, text[:4000], reply_parameters=reply)
        except TelegramError:
            log.exception("Nu am putut trimite raportul: %s", text)

    async def on_error(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        log.error("Eroare Telegram", exc_info=context.error)


def _legacy_text(msg: Message) -> tuple[str, bool] | None:
    """Textul (HTML) unei postări vechi și dacă e caption; None dacă nu are preț."""
    html_text = msg.caption_html if msg.caption else (msg.text_html if msg.text else None)
    if html_text and "Preț" in html_text:
        return html_text, bool(msg.caption)
    return None


def _topic_name(msg: Message) -> str | None:
    """Numele topicului în care a fost scris mesajul (din mesajul de creare a topicului)."""
    for source in (msg, msg.reply_to_message):
        if source is None:
            continue
        for attr in ("forum_topic_created", "forum_topic_edited"):
            info = getattr(source, attr, None)
            if info is not None and getattr(info, "name", None):
                return info.name
    return None


def split_albums(media: list, size: int = MAX_ALBUM) -> list[list]:
    """Împarte pozele în albume de maxim `size`, cât mai egale (ex. 21 → 7 + 7 + 7)."""
    if not media:
        return []
    count = -(-len(media) // size)
    base, extra = divmod(len(media), count)
    chunks, start = [], 0
    for i in range(count):
        end = start + base + (1 if i < extra else 0)
        chunks.append(media[start:end])
        start = end
    return chunks


async def _retry(send, attempts: int = 5):
    for attempt in range(attempts):
        try:
            return await send()
        except RetryAfter as exc:
            if attempt == attempts - 1:
                raise
            delay = exc.retry_after.total_seconds() if hasattr(exc.retry_after, "total_seconds") else exc.retry_after
            await asyncio.sleep(float(delay) + 1)
