"""Mini-aplicația Telegram: pagina de editare a postărilor + API-ul ei (aiohttp).

Se deschide din chatul privat cu botul (butonul „📝 Editare"). Fiecare cerere e verificată
cu semnătura Telegram (initData), iar accesul îl au doar proprietara și ajutoarele ei.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from collections import OrderedDict
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, get_args
from urllib.parse import parse_qsl

from aiohttp import web

from .formatter import CAPTION_LIMIT, render_post, visible_length
from .models import TOPICS, Category
from .schedule import TZ, Schedule, human_time

if TYPE_CHECKING:
    from .bot import LCBoutiqueBot

log = logging.getLogger(__name__)

STATIC = Path(__file__).parent / "static"
MAX_AUTH_AGE = 24 * 3600
TEXT_FIELDS = ("title", "code", "sizes", "material", "composition")
LIST_FIELDS = ("colors", "measurements")


def check_init_data(init_data: str, bot_token: str, now: float | None = None) -> dict | None:
    """Verifică semnătura Telegram a mini-aplicației; întoarce utilizatorul sau None."""
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
    except ValueError:
        return None
    received = pairs.pop("hash", "")
    data_check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
    if not received or not hmac.compare_digest(expected, received):
        return None
    if (now or time.time()) - int(pairs.get("auth_date", "0")) > MAX_AUTH_AGE:
        return None
    try:
        return json.loads(pairs.get("user", "{}")) or None
    except ValueError:
        return None


class WebApp:
    def __init__(self, bot: "LCBoutiqueBot") -> None:
        self.bot = bot
        self._allowed: dict[int, float] = {}  # utilizator → până când e valabilă verificarea
        self._photos: OrderedDict[str, bytes] = OrderedDict()
        self.app = web.Application(middlewares=[self._auth])
        self.app.add_routes(
            [
                web.get("/", self.index),
                web.get("/api/meta", self.meta),
                web.get("/api/posts", self.list_posts),
                web.get("/api/posts/{id}", self.get_post),
                web.put("/api/posts/{id}", self.update_post),
                web.delete("/api/posts/{id}", self.delete_post),
                web.get("/api/posts/{id}/photo", self.photo),
                web.post("/api/posts/{id}/preview", self.preview),
                web.post("/api/posts/{id}/repost", self.repost),
                web.delete("/api/posts/{id}/photos/{index}", self.remove_photo),
                web.get("/api/queue", self.list_queue),
                web.post("/api/queue/publish-all", self.publish_all),
                web.get("/api/queue/{id}", self.get_queued),
                web.put("/api/queue/{id}", self.update_queued),
                web.delete("/api/queue/{id}", self.delete_queued),
                web.get("/api/queue/{id}/photo", self.photo),
                web.post("/api/queue/{id}/preview", self.preview),
                web.post("/api/queue/{id}/publish", self.publish_now),
                web.post("/api/queue/{id}/move", self.move_queued),
                web.delete("/api/queue/{id}/photos/{index}", self.remove_queued_photo),
                web.put("/api/settings", self.update_settings),
                web.post("/api/refresh-all", self.refresh_all),
            ]
        )

    # ---------- securitate ----------

    @web.middleware
    async def _auth(self, request: web.Request, handler):
        if not request.path.startswith("/api/"):
            return await handler(request)
        user = check_init_data(request.headers.get("X-Init-Data", ""), self.bot.cfg.telegram_token)
        if not user or "id" not in user:
            return web.json_response({"error": "Deschideți pagina din Telegram."}, status=401)
        user_id = int(user["id"])
        if self._allowed.get(user_id, 0) < time.time():
            if not await self.bot.user_can_edit(user_id):
                return web.json_response({"error": "Nu aveți acces la editare."}, status=403)
            self._allowed[user_id] = time.time() + 600
        return await handler(request)

    # ---------- pagini ----------

    async def index(self, request: web.Request) -> web.Response:
        return web.FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})

    async def meta(self, request: web.Request) -> web.Response:
        pricing = self.bot.pricing
        return web.json_response(
            {
                "total": self.bot.storage.count(),
                "counts": self.bot.storage.category_counts(),
                "topics": [
                    {"key": k, "name": n, "learned": self.bot.topics.thread_for(k) is not None}
                    for k, n in TOPICS.items()
                ],
                "settings": {
                    "uah_to_lei": pricing.uah_to_lei,
                    "usd_to_lei": pricing.usd_to_lei,
                    "shipping_lei": pricing.shipping_lei,
                },
                "schedule": {**self.bot.schedule.__dict__, "per_day": self.bot.schedule.per_day},
                "queue": self.bot.storage.queue_count(),
            }
        )

    async def list_posts(self, request: web.Request) -> web.Response:
        q = request.query
        posts = self.bot.storage.list_posts(
            query=q.get("q", "").strip(), category=q.get("category", ""), offset=int(q.get("offset", 0) or 0)
        )
        return web.json_response([self._summary(p) for p in posts])

    async def get_post(self, request: web.Request) -> web.Response:
        post = self._post_or_404(request)
        return web.json_response({**self._summary(post), "product": post.product, "calc": post.calc})

    # ---------- coada de publicare ----------

    def _queue_summaries(self) -> list[dict]:
        now = datetime.now(TZ)
        schedule = self.bot.schedule
        queue = self.bot.storage.list_queue()
        times = schedule.estimate(len(queue), now) if schedule.scheduled else []
        return [
            {**self._queued_summary(q), "place": i + 1,
             "eta": human_time(times[i], now) if i < len(times) else ("în câteva minute" if not schedule.scheduled else "")}
            for i, q in enumerate(queue)
        ]

    async def list_queue(self, request: web.Request) -> web.Response:
        return web.json_response(self._queue_summaries())

    async def get_queued(self, request: web.Request) -> web.Response:
        item = self._queued_or_404(request)
        return web.json_response({**self._queued_summary(item), "product": item.product, "calc": item.calc})

    async def update_queued(self, request: web.Request) -> web.Response:
        item = self._queued_or_404(request)
        try:
            product, price, category, extra = self._changes(item, await request.json())
            render_post(product, price, extra)  # verifică datele produsului
        except (ValueError, TypeError) as exc:
            return web.json_response({"error": str(exc)}, status=400)
        item.product, item.price_lei, item.category, item.extra = product, price, category, extra
        self.bot.storage.update_queued(item)
        return web.json_response(self._queued_summary(item))

    async def delete_queued(self, request: web.Request) -> web.Response:
        self.bot.storage.delete_queued(self._queued_or_404(request).id)
        return web.json_response({"ok": True})

    async def remove_queued_photo(self, request: web.Request) -> web.Response:
        item = self._queued_or_404(request)
        index = int(request.match_info["index"])
        if not 0 <= index < len(item.media):
            return web.json_response({"error": "Poza nu există."}, status=400)
        if len(item.media) == 1:
            return web.json_response({"error": "Produsul trebuie să aibă cel puțin o poză."}, status=400)
        item.media = item.media[:index] + item.media[index + 1 :]
        self.bot.storage.update_queued(item)
        return web.json_response(self._queued_summary(item))

    async def move_queued(self, request: web.Request) -> web.Response:
        item = self._queued_or_404(request)
        where = (await request.json()).get("where")
        if where not in ("up", "down", "first", "last"):
            return web.json_response({"error": "Direcție invalidă."}, status=400)
        self.bot.storage.move_queued(item.id, where)
        return web.json_response(self._queue_summaries())

    async def publish_now(self, request: web.Request) -> web.Response:
        item = self._queued_or_404(request)
        if not await self.bot.publish_items([item]):
            return web.json_response({"error": "Nu s-a putut publica. Detaliile sunt în grupul privat."}, status=502)
        post = self.bot.storage.list_posts(limit=1)
        return web.json_response({"ok": True, "post_id": post[0].id if post else None})

    async def publish_all(self, request: web.Request) -> web.Response:
        items = self.bot.storage.list_queue()
        if not items:
            return web.json_response({"started": 0})
        self.bot._spawn(self.bot.publish_items(items))
        return web.json_response({"started": len(items)})

    def _changes(self, post, body: dict) -> tuple[dict, int, str, dict]:
        """Datele noi ale postării (sau ale produsului din coadă), din formularul mini-aplicației (validate)."""
        product = dict(post.product)
        for key in TEXT_FIELDS:
            if key in body:
                product[key] = str(body[key]).strip()
        for key in LIST_FIELDS:
            if key in body:
                product[key] = [str(x).strip() for x in body[key] if str(x).strip()]
        price = int(body.get("price_lei", post.price_lei))
        category = body.get("category") or post.category
        if not product.get("title"):
            raise ValueError("Scrieți denumirea produsului.")
        if price <= 0:
            raise ValueError("Prețul trebuie să fie mai mare decât 0.")
        if category not in TOPICS and category != post.category:
            raise ValueError("Alegeți un topic.")
        if category in get_args(Category):
            product["category"] = category
        extra = dict(post.extra)
        if "old_price" in body:
            old = int(body["old_price"]) if str(body["old_price"]).strip() not in ("", "None", "null") else 0
            if old and old <= price:
                raise ValueError("Prețul vechi (de dinainte de reducere) trebuie să fie mai mare decât prețul nou.")
            extra["old_price"] = old or None
        if "sold_out" in body:
            extra["sold_out"] = bool(body["sold_out"])
        return product, price, category, extra

    async def update_post(self, request: web.Request) -> web.Response:
        post = self._post_or_404(request)
        try:
            product, price, category, extra = self._changes(post, await request.json())
            post = await self.bot.edit_post(post, product, price, category, extra=extra)
        except (ValueError, TypeError) as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except Exception as exc:  # erori Telegram
            log.exception("Editarea postării %s a eșuat", post.id)
            return web.json_response({"error": f"Telegram: {exc}"}, status=502)
        return web.json_response(self._summary(post))

    async def preview(self, request: web.Request) -> web.Response:
        """Textul postării așa cum va arăta în grup, pentru datele din formular (fără să salveze)."""
        post = self._queued_or_404(request) if request.path.startswith("/api/queue/") else self._post_or_404(request)
        try:
            product, price, _, extra = self._changes(post, await request.json())
            text = render_post(product, price, extra)
        except (ValueError, TypeError) as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response({"text": text, "length": visible_length(text), "limit": CAPTION_LIMIT})

    async def repost(self, request: web.Request) -> web.Response:
        """Ridică postarea sus în topic: o publică din nou și o șterge pe cea veche."""
        post = self._post_or_404(request)
        try:
            post = await self.bot.edit_post(post, post.product, post.price_lei, post.category, repost=True)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except Exception as exc:
            log.exception("Republicarea postării %s a eșuat", post.id)
            return web.json_response({"error": f"Telegram: {exc}"}, status=502)
        return web.json_response(self._summary(post))

    async def delete_post(self, request: web.Request) -> web.Response:
        post = self._post_or_404(request)
        try:
            await self.bot.delete_post(post)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response({"ok": True})

    async def remove_photo(self, request: web.Request) -> web.Response:
        post = self._post_or_404(request)
        try:
            post = await self.bot.remove_photo(post, int(request.match_info["index"]))
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except Exception as exc:
            log.exception("Ștergerea pozei a eșuat")
            return web.json_response({"error": f"Telegram: {exc}"}, status=502)
        return web.json_response(self._summary(post))

    async def photo(self, request: web.Request) -> web.Response:
        post = self._queued_or_404(request) if request.path.startswith("/api/queue/") else self._post_or_404(request)
        try:
            item = post.media[int(request.query.get("i", 0))]
        except (ValueError, IndexError):
            raise web.HTTPNotFound()
        if item.get("kind") != "photo":
            raise web.HTTPNotFound()
        file_id = item.get("preview_id") or item["file_id"]
        data = self._photos.get(file_id)
        if data is None:
            data = await self.bot._download(file_id)
            self._photos[file_id] = data
            while len(self._photos) > 300:
                self._photos.popitem(last=False)
        return web.Response(body=data, content_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})

    async def refresh_all(self, request: web.Request) -> web.Response:
        """Rescrie toate postările în formatul de acum (în fundal); raportul vine în chatul privat."""
        user = check_init_data(request.headers.get("X-Init-Data", ""), self.bot.cfg.telegram_token) or {}
        running = self.bot.refresh_running
        total = self.bot.start_refresh(int(user.get("id") or self.bot.cfg.report_chat_id))
        return web.json_response({"total": total, "already_running": running})

    async def update_settings(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
            for key in self.bot.EDITABLE_SETTINGS:
                if key in body:
                    value = float(str(body[key]).replace(",", "."))
                    if value < 0:
                        raise ValueError
                    self.bot.storage.set_setting(key, str(value))
            if "schedule" in body:
                await self._save_schedule(body["schedule"])
        except (ValueError, TypeError, KeyError):
            return web.json_response({"error": "Verificați valorile: orele ca 09:00, intervalul în minute."}, status=400)
        return await self.meta(request)

    async def _save_schedule(self, data: dict) -> None:
        old = self.bot.schedule
        new = Schedule(
            mode="programat" if data.get("mode") == "programat" else "imediat",
            start=_check_time(data.get("start", old.start)),
            end=_check_time(data.get("end", old.end)),
            interval=int(data.get("interval", old.interval)),
            per_slot=int(data.get("per_slot", old.per_slot)),
        )
        if not 5 <= new.interval <= 24 * 60 or not 1 <= new.per_slot <= 10 or new.end < new.start:
            raise ValueError
        for key, value in new.to_settings().items():
            self.bot.storage.set_setting(key, value)
        if new.scheduled:
            # următoarea publicare e la următoarea oră din program, nu imediat
            latest = new.latest_slot(datetime.now(TZ))
            if latest:
                self.bot.storage.set_setting("last_slot", latest.isoformat())
        elif old.scheduled:
            self.bot._schedule_publish()  # trecut pe „imediat": publicăm ce e în coadă

    # ---------- utile ----------

    def _post_or_404(self, request: web.Request):
        try:
            post = self.bot.storage.get_post(int(request.match_info["id"]))
        except ValueError:
            post = None
        if post is None:
            raise web.HTTPNotFound()
        return post

    def _queued_or_404(self, request: web.Request):
        try:
            item = self.bot.storage.get_queued(int(request.match_info["id"]))
        except ValueError:
            item = None
        if item is None:
            raise web.HTTPNotFound()
        return item

    def _queued_summary(self, item) -> dict:
        product = item.product
        return {
            "id": item.id,
            "title": product.get("title", ""),
            "code": product.get("code", ""),
            "price_lei": item.price_lei,
            "category": item.category,
            "topic": TOPICS.get(item.category, item.category),
            "created_at": item.created_at,
            "media": [m.get("kind", "photo") for m in item.media],
            "old_price": item.extra.get("old_price"),
            "sold_out": bool(item.extra.get("sold_out")),
            "queued": True,
            "legacy": False,
        }

    def _summary(self, post) -> dict:
        product = post.product
        return {
            "id": post.id,
            "title": product.get("title", ""),
            "code": product.get("code", ""),
            "price_lei": post.price_lei,
            "category": post.category,
            "topic": TOPICS.get(post.category, post.category),
            "created_at": post.created_at,
            "media": [m.get("kind", "photo") for m in post.media],
            "link": self.bot._post_link(post.text_message_id),
            "legacy": bool(post.extra.get("legacy")),
            "old_price": post.extra.get("old_price"),
            "sold_out": bool(post.extra.get("sold_out")),
            "queued": False,
        }


def _check_time(value: str) -> str:
    hours, minutes = str(value).strip().split(":")
    if not (0 <= int(hours) <= 23 and 0 <= int(minutes) <= 59):
        raise ValueError
    return f"{int(hours):02d}:{int(minutes):02d}"


async def start_webapp(bot: "LCBoutiqueBot", port: int) -> web.AppRunner:
    runner = web.AppRunner(WebApp(bot).app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", port).start()
    log.info("Mini-aplicația ascultă pe portul %s", port)
    return runner
