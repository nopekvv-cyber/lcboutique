"""De la postarea producătorului la postările gata de publicat (fără Telegram)."""

from __future__ import annotations

import re

from dataclasses import dataclass, field

from .config import PricingConfig
from .formatter import format_post
from .models import CATEGORY_ORDER, Analysis, Product, SupplierPrice
from .pricing import PricingError, calculate_price, find_drop_price


@dataclass(frozen=True)
class Media:
    kind: str  # "photo" sau "video"
    file_id: str  # cea mai mare rezoluție, pentru publicare
    preview_id: str = ""  # o variantă mai mică a pozei, pentru analiză (mai ieftin)


@dataclass
class ReadyPost:
    category: str
    text: str  # HTML
    media: list[Media]
    summary: str  # pentru confirmarea din grupul sursă (conține calculul)
    product: Product | None = None
    price_lei: int = 0
    calc: str = ""
    source_chat_id: int = 0
    source_message_id: int = 0

    @property
    def sort_key(self) -> int:
        return CATEGORY_ORDER.index(self.category) if self.category in CATEGORY_ORDER else len(CATEGORY_ORDER)


@dataclass
class BuildResult:
    posts: list[ReadyPost] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def _base_title(product: Product) -> str:
    """Denumirea fără culoarea de la final („Rochie midi - Bej" → „Rochie midi")."""
    title = product.title.strip()
    for color in product.colors:
        title = re.sub(rf"\s*[-–—,:]\s*{re.escape(color.strip())}\s*$", "", title, flags=re.I)
    return title


def _variant_key(product: Product) -> str:
    """Același produs în alte culori are același cod (sau aceeași denumire fără „ - Culoare")."""
    code = re.sub(r"\s+", "", product.code).lower()
    return "cod:" + code if code else "titlu:" + _base_title(product).lower()


def merge_variants(products: list[Product]) -> list[Product]:
    """Unește variantele de culoare ale aceluiași produs într-o singură postare.

    Asistentul răspunde uneori cu produsul întreg plus câte un produs pentru fiecare culoare
    (același cod). Păstrăm varianta cea mai completă și adunăm culorile și pozele tuturor.
    """
    groups: dict[str, list[Product]] = {}
    for product in products:
        groups.setdefault(_variant_key(product), []).append(product)
    merged = []
    for group in groups.values():
        if len(group) == 1:
            merged.append(group[0])
            continue
        # cea mai completă: cele mai multe culori, apoi cele mai multe poze, apoi titlul cel mai scurt
        main = max(group, key=lambda p: (len(p.colors), len(p.photo_indices), -len(p.title)))
        colors = list(dict.fromkeys(c.strip() for p in group for c in p.colors if c.strip()))
        photos = sorted(set(i for p in group for i in p.photo_indices))
        prices = main.prices or next((p.prices for p in group if p.prices), [])
        merged.append(
            main.model_copy(
                update={"title": _base_title(main), "colors": colors, "photo_indices": photos, "prices": prices}
            )
        )
    return merged


def build_posts(
    analysis: Analysis, photos: list[Media], videos: list[Media], cfg: PricingConfig, source_text: str = ""
) -> BuildResult:
    """Transformă analiza lui Claude în postări; produsele fără preț sunt raportate, nu publicate."""
    result = BuildResult()
    products = merge_variants(analysis.products)
    if not products:
        result.problems.append("nu am identificat niciun produs în postare")
    single = len(products) == 1

    # un singur produs: prețul drop scris clar în text are prioritate (verificare fără AI)
    drop = find_drop_price(source_text) if single else None
    if drop:
        amount, currency = drop
        products[0].prices = [SupplierPrice(kind="drop", amount=amount, currency=currency)]

    for product in products:
        label = product.title or product.category
        if product.code.strip():
            label += f" (cod {product.code})"
        try:
            price = calculate_price(product.prices, product.category, product.profit_lei, cfg)
        except PricingError as exc:
            result.problems.append(f"{label}: {exc} — nu am publicat")
            continue

        if single:
            media = photos + videos
        else:
            indices = [i for i in dict.fromkeys(product.photo_indices) if 0 <= i < len(photos)]
            media = [photos[i] for i in indices]

        result.posts.append(
            ReadyPost(
                category=product.category,
                text=format_post(product, price.final_lei),
                media=media,
                summary=f"{product.title} — cod {product.code or '—'} — {price.final_lei} lei\n{price.explain(cfg)}",
                product=product,
                price_lei=price.final_lei,
                calc=price.explain(cfg),
            )
        )
    return result
