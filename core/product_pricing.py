"""One pricing policy for preview, batch imports and photo jobs."""
import re
from decimal import Decimal, ROUND_HALF_UP
from typing import Literal

from pydantic import BaseModel, Field, model_validator


class Tier(BaseModel):
    # Inclusive lower bound. Below the first tier the existing slider applies.
    minimum: int = Field(ge=0, le=10_000_000)
    percent: float = Field(ge=0, le=1000)


class CardOptions(BaseModel):
    signature: str = Field(default="", max_length=80, pattern=r"^[^\r\n]*$")
    hashtag: bool = False
    bold: bool = False
    partners: bool = True
    round90: bool = False
    tiers: list[Tier] = Field(default_factory=list, max_length=12)

    @model_validator(mode="after")
    def ordered(self):
        if any(a.minimum >= b.minimum for a, b in zip(self.tiers, self.tiers[1:])):
            raise ValueError("Пороги должны строго возрастать")
        return self


class PriceSettings(BaseModel):
    price_mode: Literal["single", "opt_retail", "three_tier"] = "single"
    single_markup: float = Field(default=30, ge=0, le=1000)
    wholesale_markup: float = Field(default=10, ge=0, le=1000)
    drop_markup: float = Field(default=20, ge=0, le=1000)
    retail_markup: float = Field(default=30, ge=0, le=1000)
    currency: str = Field(default="₽", min_length=1, max_length=10)
    card: CardOptions = Field(default_factory=CardOptions)


LABEL = (r"(?:опт(?:ом)? )?от \d+ (?:шт|пар|ед|уп)|опт(?:ом|овая(?: цена)?)?|дроп(?:шиппинг)?|розница|в розницу|"
         r"розничная цена|поштучно|штучно|цена|стоимость|прайс|акция|сейчас|стало")
AMOUNT = r"(?:\d{1,3}(?:[ \u00a0\u202f]\d{3})+|\d+)(?:[.,]\d{1,2})?"
UNIT = r"(?:руб(?:лей|ля)?\b|р\b|₽|\$|€|usd\b|rub\b)"
PRICE = re.compile(
    rf"(?<!\w)(?:(?P<label>{LABEL})\b\.?[ :–—=\-]*|(?<![+\d.,])(?={AMOUNT} *{UNIT}))"
    rf"(?P<number>{AMOUNT})(?!\d|[.,]\d| *[-–—] *\d| *%)(?: *(?P<unit>{UNIT}))?(?!\w)", re.I)
OLD = re.compile(r"\b(?:стар(?:ая|ый)(?: цена| прайс)?|было?|прежняя цена)\b[ :–—=\-]*"
                 + AMOUNT + r"(?: *" + UNIT + r")?", re.I)
NON_PRODUCT = re.compile(r"\b(?:доставк\w*(?:\s+до\s+(?:тк|транспортной компании|пвз))?|пересылк\w*|экономия|скидка|арт(?:икул)?|код|телефон|залог|предоплата|минималка)\b[. :№–—=\-]*$", re.I)


PACK_TOTAL = re.compile(
    r"(?:за\s+|/\s*)(?:пачк[ау]|упаковк[ау]|упак|уп|\d+\s*(?:шт|пар|ед))\b"
    r"|(?:цена|стоимость)\s+(?:пачки|упаковки)\b", re.I)


def supplier_amounts(text, currency="₽"):
    """Never infer prices from bare IDs. Conflicting quotes in one tier need review."""
    amounts = {}
    for line in (text or "").splitlines():
        line = OLD.sub(" ", re.sub(r"~~.*?~~", "", line.replace("*", "").replace("\t", " ")))
        for match in PRICE.finditer(line):
            before = line[:match.start()].rstrip()
            if NON_PRODUCT.search(before):
                continue
            if PACK_TOTAL.search(line) or re.search(r"\bот\s*$", before, re.I):
                return None
            if re.search(r"\d\s*[-–—/]\s*$", before) and not match["label"]:
                return None
            unit = (match["unit"] or "").lower()
            if unit and normalize_unit(unit) != normalize_unit(currency):
                return None
            value = Decimal("".join(match["number"].split()).replace(",", "."))
            if not 50 <= value <= 10_000_000:
                return None
            label = (match["label"] or "").lower()
            group = "opt" if label.startswith(("опт", "от ")) else "drop" if label.startswith("дроп") else "retail"
            amounts.setdefault(group, set()).add(value)
    if not amounts or any(len(values) != 1 for values in amounts.values()):
        return None
    return {name: next(iter(values)) for name, values in amounts.items()}


def base_price(text, currency="₽"):
    amounts = supplier_amounts(text, currency)
    return amounts.get("retail", max(amounts.values())) if amounts else None


def normalize_unit(unit):
    unit = unit.lower()
    if unit.startswith("руб") or unit in ("р", "rub"):
        return "₽"
    return {"usd": "$", "eur": "€"}.get(unit, unit)


def prices(text, req):
    amounts = supplier_amounts(text, req.currency)
    if not amounts:
        return {}
    base = amounts.get("retail", max(amounts.values()))
    options = getattr(req, "card", CardOptions())
    pct = req.single_markup if req.price_mode == "single" else req.retail_markup
    for tier in options.tiers:
        if base >= tier.minimum:
            pct = tier.percent

    def rounded(percent, cost=base):
        return int((cost * (1 + Decimal(str(percent)) / 100)).quantize(1, rounding=ROUND_HALF_UP))

    retail = rounded(pct)
    if options.round90:
        retail += (90 - retail) % 100
    result = {"retail": retail}
    if req.price_mode != "single":
        result["wholesale"] = rounded(req.wholesale_markup, amounts.get("opt", base))
    if req.price_mode == "three_tier":
        result["drop"] = rounded(req.drop_markup, amounts.get("drop", base))
    return result
