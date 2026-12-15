"""Store imports: the model may style the title, never reconstruct product facts."""
import asyncio
import logging
import re
import unicodedata
from collections import Counter

from core.store_cards import description, render

log = logging.getLogger(__name__)
TITLE_RULE = ("Верни одной строкой только заголовок. Сохрани все исходные слова, "
              "можно менять порядок слов, добавлять эмодзи и слова «стильный», "
              "«элегантный», «эффектный» в нужной форме. Без цен и контактов.")
CONTACT = re.compile(
    r"[@＠]|\b(?:t|wa)\s*\.\s*me\b|(?:https?|tg):|\bwww\.|\b[\w-]+\s*\.\s*(?:[a-z]{2,24}|рф|рус|москва)\b"
    r"|\b(?:telegram|телеграм\w*|whatsapp|ватсап\w*|вотсап\w*|вконтакте|viber|instagram|"
    r"тел|тг|вк|вацап|вайбер|инстаграм|менеджер\w*|личк\w*|директ|связаться|напиши\w*|звоните|заказ\w*|поставщик\w*|"
    r"телефон\w*|контакт\w*|в\s+лс|в\s+личные|доставка|самовывоз)\b", re.I)
FACT = re.compile(r"^[^\w]*(?:размер\w*|р-?р\w*|ткань|состав|цвет\w*|производство|рост|длина|упаковка|в пачке)\b", re.I)
SIZE_LIST = re.compile(r"(?:размеры?|р-?ры?)\s*[:—-]?\s*(?:\d{2}[ ,–—/-]+){2,}\d{2}", re.I)
STYLE = re.compile(r"(?:стильн|эффектн|элегантн)(?:ый|ая|ое|ые)", re.I)


class UnsafeCard(ValueError):
    pass


def source_body(raw, opts):
    lines = []
    for line in unicodedata.normalize("NFKC", raw).splitlines():
        line = "".join(c for c in line if unicodedata.category(c) != "Cf")
        if CONTACT.search(line):
            if FACT.search(line):
                raise UnsafeCard("Контакт в строке характеристик")
            continue
        # A long list of two-digit sizes looks like a phone to the generic sanitizer.
        if SIZE_LIST.fullmatch(line.strip()):
            line = re.sub(r'(?<=\d)[ –—-]+(?=\d)', ', ', line.strip())
        clean = description(line, opts)
        if not clean:
            if FACT.search(line) and not re.search(r"(ткань|состав)\s*:\s*пайетки", line, re.I):
                raise UnsafeCard("Не удалось сохранить характеристики")
            continue
        if re.search(r"\d{4,}|^\W*\d{3}\W*$|(?:\d[ .()-]*){9,}", clean) or CONTACT.search(clean):
            raise UnsafeCard("Неоднозначная цена или контакт")
        lines.append(clean)
    while lines and re.fullmatch(r"\W*(?:новинка|в наличии|повтор|хит|акция|товар)\W*", lines[0], re.I):
        lines.pop(0)
    if not lines or FACT.search(lines[0]) or not re.search(r"[^\W\d_]{3}", lines[0]):
        raise UnsafeCard("Нет названия товара после очистки")
    body = "\n".join(lines)
    if description(body, opts) != body:
        raise UnsafeCard("Неоднозначное описание")
    return body


def styled_title(title, candidate):
    if not isinstance(candidate, str):
        return title
    candidate = candidate.strip()
    if (not candidate or len(candidate) > 120 or CONTACT.search(candidate)
            or re.search(r"[\d\n\r@#$₽€<>*\[\]_]", candidate)
            or any(unicodedata.category(c).startswith("C") for c in candidate)):
        return title
    def words(s):
        return Counter(re.findall(r"\w+", s.casefold()))
    before, after = words(title), words(candidate)
    extra = after - before
    if before - after or sum(extra.values()) > 1 or any(not STYLE.fullmatch(w) for w in extra):
        return title
    return candidate


def checked_card(body, raw, req, amounts, candidate=None):
    title, sep, rest = body.partition("\n")
    for name in dict.fromkeys([styled_title(title, candidate), title]):
        if len(name) > 120:
            continue
        card = render(name + sep + rest, raw, req, amounts)
        heading = f"**{name}**" if req.card.bold else name
        expected = heading + ("\n\n" + rest if rest else "")
        if card.startswith(expected + "\n\n"):
            return card
    raise UnsafeCard("Описание не помещается в карточку без потери данных")


async def prepare_card(raw, req, amounts, rewrite=None):
    body = source_body(raw, req.card)
    fallback = checked_card(body, raw, req, amounts)
    title = body.splitlines()[0]
    if rewrite is None or re.search(r"\d", title):
        return fallback
    try:
        result = await asyncio.wait_for(rewrite(title, TITLE_RULE), timeout=45)
    except Exception as exc:
        log.warning("Store AI fallback (%s)", type(exc).__name__)
        return fallback
    candidate = result.get("rewritten_text") if isinstance(result, dict) else None
    return checked_card(body, raw, req, amounts, candidate)
