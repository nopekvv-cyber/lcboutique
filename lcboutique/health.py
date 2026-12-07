"""Verificarea botului („/test" și la fiecare pornire): raport în română pentru proprietară."""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING

from telegram.error import TelegramError

from .models import TOPICS

if TYPE_CHECKING:
    from .bot import LCBoutiqueBot

# „Haine pe loc în Chișinău" nu se alege automat, deci nu e obligatoriu să fie învățat
REQUIRED_TOPICS = [key for key in TOPICS if key != "haine_pe_loc"]


async def run_checks(bot: "LCBoutiqueBot") -> list[tuple[bool, str]]:
    cfg = bot.cfg
    tg = bot.app.bot
    results: list[tuple[bool, str]] = []

    ok, text = await bot.analyzer.check()
    results.append((ok, f"Claude (citirea produselor): {text}"))

    try:
        chat = await tg.get_chat(cfg.source_chat_id)
        results.append((True, f"Grupul privat: „{chat.title}” — primesc produsele de aici."))
    except TelegramError:
        results.append((False, "Grupul privat: nu îl găsesc. Verificați SOURCE_CHAT_ID și că botul e în grup."))

    try:
        chat = await tg.get_chat(cfg.target_chat_id)
        member = await tg.get_chat_member(cfg.target_chat_id, tg.id)
        if member.status not in ("administrator", "creator", "owner"):
            results.append((False, f"Grupul de vânzare „{chat.title}”: botul nu e administrator, nu poate publica."))
        elif getattr(member, "can_delete_messages", True) is False:
            results.append((False, f"Grupul de vânzare „{chat.title}”: dați botului dreptul „Șterge mesaje” "
                                   "(trebuie la mutarea și ștergerea postărilor)."))
        else:
            results.append((True, f"Grupul de vânzare: „{chat.title}” — botul e administrator."))
    except TelegramError:
        results.append((False, "Grupul de vânzare: nu îl găsesc. Verificați TARGET_CHAT_ID și că botul e administrator."))

    missing = [TOPICS[key] for key in REQUIRED_TOPICS if bot.topics.thread_for(key) is None]
    if missing:
        results.append((False, f"Topicuri: {len(REQUIRED_TOPICS) - len(missing)} din {len(REQUIRED_TOPICS)} învățate. "
                               f"Scrieți /id în: {', '.join(missing)}."))
    else:
        results.append((True, "Topicuri: toate sunt învățate."))

    if not cfg.public_url:
        results.append((False, "Aplicația de editare: lipsește adresa. Railway → lcboutique → Settings → Generate Domain."))
    elif getattr(bot, "_web_runner", None) is None:
        results.append((False, "Aplicația de editare: serverul nu a pornit. Trimiteți poza din Railway → Deploy Logs."))
    else:
        results.append((True, "Aplicația de editare: activă (butonul „🛍 Deschide aplicația” din chatul cu botul)."))

    schedule = bot.schedule
    queued = bot.storage.queue_count()
    if schedule.scheduled:
        hours = ", ".join(f"{t} → {c}" for t, c in schedule.slots)
        results.append((True, f"Publicare programată: {hours} ({schedule.per_day} pe zi). În coadă: {queued}."))
    else:
        results.append((True, f"Publicare imediată. În coadă: {queued}."))

    data_dir = Path(cfg.data_dir).resolve()
    if os.path.ismount(data_dir):
        results.append((True, f"Salvarea datelor: activă ({bot.storage.count()} produse în aplicație)."))
    else:
        results.append((False, "Salvarea datelor: nu e pus Volume la /app/data — produsele din aplicație se pierd "
                               "la fiecare actualizare. Railway → click dreapta pe lcboutique → Attach Volume."))
    return results


def format_report(results: list[tuple[bool, str]], title: str) -> str:
    lines = [title, ""]
    lines += [f"{'✅' if ok else '⚠️'} {text}" for ok, text in results]
    problems = sum(1 for ok, _ in results if not ok)
    lines.append("")
    if problems == 0:
        lines.append("Totul e în regulă ✅ Puteți trimite produse.")
    elif not results[0][0]:
        lines.append("❗ Produsele NU se pot publica până nu rezolvați problema cu Claude de mai sus. "
                     "După ce o rezolvați, scrieți /test.")
    else:
        lines.append(f"Botul merge, dar sunt {problems} lucruri de pus la punct (mai sus). După ce le rezolvați, scrieți /test.")
    return "\n".join(lines)
