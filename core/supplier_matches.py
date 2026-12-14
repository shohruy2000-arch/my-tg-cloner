"""Private shortlist of possible matches. No edits to products or publications."""
import itertools
import re
from io import BytesIO

from PIL import Image, ImageOps

from core.product_pricing import supplier_amounts, normalize_unit
from core.store_cards import category


def image_keys(files):
    """Fingerprint original images before watermarking/model replacement, not the output."""
    keys = []
    for value in files[:10]:
        try:
            with Image.open(BytesIO(value) if isinstance(value, bytes) else value) as im:
                if im.width * im.height > 25_000_000:
                    continue
                im.draft("L", (256, 256))
                with ImageOps.exif_transpose(im).convert("L").resize((9, 8)) as small:
                    pixels = list(small.tobytes())
            bits = sum((pixels[i] > pixels[i + 1]) << j for j, i in
                       enumerate(i for i in range(72) if i % 9 != 8))
            if 6 <= bits.bit_count() <= 58:
                keys.append(f"{bits:016x}")
        except (OSError, ValueError, Image.DecompressionBombError, SyntaxError):
            continue
        if len(keys) == 3:
            break
    return list(dict.fromkeys(keys))


def features(row):
    raw = row.original_text or ""
    rates = supplier_amounts(raw, row.currency or "₽")
    if not rates or not row.source_channel or not row.is_active:
        return None
    title = row.title.strip("* ")
    words = set(re.findall(r"[а-яёa-z]{3,}", title.lower())) - {
        "новинка", "новый", "модный", "женский", "стильный", "женская", "для", "товар"}
    keys = [int(x, 16) for x in (row.supplier_hashes or []) if re.fullmatch(r"[a-f0-9]{16}", x)]
    return dict(code=row.article_code, title=title, channel=row.source_channel.lstrip("@").lower(),
                post=row.source_msg_id, prices={k: float(v) for k, v in rates.items()},
                currency=normalize_unit(row.currency or "₽"), kind=category(title) or category(raw),
                words=words, keys=keys, target=(row.target_channel or "").lower().lstrip("@"))


def compare(rows, limit=50):
    products = [item for row in rows if (item := features(row))]
    result = []
    for a, b in itertools.combinations(products, 2):
        if a["channel"] == b["channel"] or a["currency"] != b["currency"] or a["target"] != b["target"]:
            continue
        if a["kind"] and b["kind"] and a["kind"] != b["kind"]:
            continue
        same_words = len(a["words"] & b["words"])
        similarity = same_words / max(1, len(a["words"] | b["words"]))
        distance = min(((x ^ y).bit_count() for x in a["keys"] for y in b["keys"]), default=65)
        if distance <= 4:
            reason = "Похожие фотографии"
        elif same_words >= 3 and similarity >= .75:
            reason = "Похожие названия"
        else:
            continue
        shared = [k for k in ("retail", "opt", "drop") if k in a["prices"] and k in b["prices"]]
        if not shared:
            continue
        common = shared[0]
        offers = sorted([dict(code=x["code"], title=x["title"], channel=x["channel"],
                              post=x["post"], rates={k: x["prices"][k] for k in shared}, amount=x["prices"][common]) for x in (a, b)],
                        key=lambda x: x["amount"])
        result.append(dict(reason=reason, offers=offers, currency=a["currency"], rate=common,
                           delta=round(offers[1]["amount"] - offers[0]["amount"], 2)))
    return sorted(result, key=lambda x: -x["delta"])[:limit]
