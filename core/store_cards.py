"""Render trusted price and branding blocks separately from model output."""
import re
from core.donor_sanitizer import sanitize_donor_text
from core.product_pricing import PRICE, OLD, LABEL, UNIT

INSTRUCTION = ("Верни только название товара первой строкой и краткое описание с характеристиками. "
               "Не добавляй цены, прайс, артикул, контакты, призывы к заказу, подпись, хештеги или разметку. "
               "Не придумывай наличие, состав и повторные поступления.")
CATEGORIES = {
    "Костюмы": "костюм", "Платья": "плать|сарафан", "Джинсы": r"джинс(?:ы|ов)\b",
    "Брюки": "брюк", "Юбки": "юбк", "Шорты": "шорт", "Рубашки": "рубаш",
    "Блузки": "блуз", "Футболки": "футбол", "Топы": r"топ(?:ы|ик|\b)",
    "Кардиганы": "кардиган", "Свитеры": "свитер", "Джемперы": "джемпер",
    "Худи": "худи|толстовк", "Пиджаки": "пиджак", "Жакеты": "жакет",
    "Куртки": "куртк", "Пальто": "пальто", "Пуховики": "пуховик",
    "Сумки": "сумк|клатч", "Обувь": "сапог|ботин|туфл|кроссовк",
    "ДомашняяОдежда": "пижам|халат", "НижнееБелье": "бюстгальтер|трусик",
}
CATEGORY = re.compile(r"\b(?:" + "|".join(f"(?P<{k}>{v})" for k, v in CATEGORIES.items()) + ")", re.I)
NOISE = re.compile(rf"(?:\b(?:{LABEL}|артикул|заказать|пишите|заказа|заказов|личные сообщения)\b|"
                   rf"\d\s*{UNIT}|[₽$€]|\bарт\.|(?:ткань|состав)\s*:\s*пайетки)", re.I)


def category(source):
    found = CATEGORY.search(source)
    return found.lastgroup if found else None


def description(source, options):
    lines = []
    signature = re.sub(r"\W", "", options.signature.lower())
    for line in sanitize_donor_text(source).splitlines():
        line = re.sub(r"#\w+|\*\*|\x60", "", line).strip()
        if signature and re.sub(r"\W", "", line.lower()) == signature:
            continue
        line = PRICE.sub("", OLD.sub("", line)).strip(" |,;")
        if line.lower().strip(" .:-—") in {"новая", "старая", "наш прайс", "по акции"}:
            continue
        if NOISE.search(line) or not re.search(r"\w", line):
            continue
        lines.append(line)
    return "\n".join(lines)


def render(body, source, req, amounts):
    opts = req.card
    clean = description(body, opts) or description(source, opts) or "Товар"
    title, _, rest = clean.partition("\n")
    labels = {"retail": "🏷️ Цена" if req.price_mode == "single" else "🏷️ Розница",
              "wholesale": "📦 Опт", "drop": "🤝 Дроп"}
    block = "\n".join(f"{labels[key]}: {amount} {req.currency}" for key, amount in amounts.items()
                      if key == "retail" or opts.partners)
    tag = category(source) or category(title)
    footer = "\n\n".join(x for x in (block, "#" + tag if opts.hashtag and tag else "",
                                     opts.signature.strip()) if x)
    # Reserve room for the article and bot link in a media caption.
    remaining = 818 - len(footer.encode("utf-16-le")) // 2
    title = title[:120]
    heading = f"**{title}**" if opts.bold else title
    budget = max(0, 2 * remaining - len((heading + "\n\n").encode("utf-16-le")))
    rest = rest.encode("utf-16-le")[:budget].decode("utf-16-le", errors="ignore")
    return "\n\n".join(x for x in (heading, rest.strip(), footer) if x)
