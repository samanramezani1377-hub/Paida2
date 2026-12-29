"""Shared Persian normalization for the offline Judge snapshot index/query path.

This mirrors the conservative character and morphological rules used by Paida2's
Rust analyzer. It intentionally does not import any code from the old Paida repo.
"""
import re
import unicodedata
from functools import lru_cache

ZWNJ = "\u200c"
PREFIXES = {"می", "نمی"}
SUFFIXES = {"ها", "های", "هایی", "تر", "ترین"}
EXCEPTIONS = {"تنها", "انتها", "اشتها", "منها", "گرانبها", "پربها", "برای", "شدید"}
KNOWN_PLURALS = {
    "کاربران": "کاربر", "مشتریان": "مشتری", "دانشجویان": "دانشجو",
    "پزشکان": "پزشک", "کودکان": "کودک", "نوزادان": "نوزاد",
    "بیماران": "بیمار", "زنان": "زن", "مردان": "مرد", "معلمان": "معلم",
    "کارمندان": "کارمند", "کارگران": "کارگر", "مدیران": "مدیر",
    "مهندسان": "مهندس", "نویسندگان": "نویسنده", "بازیگران": "بازیگر",
    "بازیکنان": "بازیکن", "رانندگان": "راننده", "فروشندگان": "فروشنده",
    "درختان": "درخت", "گیاهان": "گیاه", "حیوانات": "حیوان",
    "محصولات": "محصول", "خدمات": "خدمت",
}
COMPARATIVE_BASES = {
    "بزرگ", "کوچک", "ارزان", "گران", "سریع", "قوی", "ضعیف", "ساده",
    "جدید", "قدیمی", "راحت", "سخت", "آسان", "بالا", "پایین", "سبک",
    "سنگین", "بلند", "کوتاه", "مناسب", "مهم", "زیبا", "دقیق", "محبوب",
}
PAST_ROOTS = {"رفت", "کرد", "گفت", "شد", "آمد", "دید", "داشت", "بود",
              "برد", "نوشت", "گذاشت", "خواست"}
PRESENT_ROOTS = {"خوان", "توان", "دان", "دار", "گیر", "کن", "گو", "رو", "آور", "ساز"}
PRESENT_ENDINGS = ("اند", "ند", "یم", "ید", "ام", "ای", "م", "ی", "د")
PAST_ENDINGS = ("ند", "یم", "ید", "م", "د")


def _map_char(ch: str) -> str:
    table = {
        "ي": "ی", "ى": "ی", "ك": "ک", "ة": "ه", "ۀ": "ه",
        "أ": "ا", "إ": "ا", "ٱ": "ا", "آ": "ا", "ؤ": "و",
    }
    if ch in table:
        return table[ch]
    if "۰" <= ch <= "۹":
        return str(ord(ch) - ord("۰"))
    if "٠" <= ch <= "٩":
        return str(ord(ch) - ord("٠"))
    # ZWNJ is a meaningful Persian compound boundary. Preserve it before
    # stripping other Unicode format controls (which also have category Cf).
    if ch == ZWNJ:
        return ZWNJ
    category = unicodedata.category(ch)
    if category in {"Mn", "Cf", "Cc"} or ch == "ـ":
        return ""
    if ch.isalnum():
        return ch.lower()
    return " "


class _CharTable(dict):
    """Lazily filled str.translate table: _map_char runs once per distinct character."""

    def __missing__(self, codepoint: int) -> str:
        mapped = self[codepoint] = _map_char(chr(codepoint))
        return mapped


_CHAR_TABLE = _CharTable()


# index_stem_text and surface_text are called back to back on the same field.
@lru_cache(maxsize=4)
def _words(text: str) -> tuple[str, ...]:
    cleaned = text.translate(_CHAR_TABLE)
    raw_words = cleaned.split()
    result: list[str] = []
    glue_next = False
    for raw in raw_words:
        word = raw.strip(ZWNJ)
        if not word:
            continue
        if result and (glue_next or word in SUFFIXES):
            result[-1] += ZWNJ + word
        else:
            result.append(word)
        glue_next = word in PREFIXES
    return tuple(result)


def _verb_stem(word: str) -> str | None:
    if word.startswith("نمی"):
        prefix, rest, endings = "نمی", word[3:], PRESENT_ENDINGS
    elif word.startswith("می"):
        prefix, rest, endings = "می", word[2:], PRESENT_ENDINGS
    else:
        prefix, rest, endings = "", word, PAST_ENDINGS
    for ending in endings:
        if rest.endswith(ending):
            root = rest[:-len(ending)]
            known = root in PAST_ROOTS if not prefix else (
                root in PAST_ROOTS or root in PRESENT_ROOTS
            )
            if known:
                return prefix + root
    return None


@lru_cache(maxsize=200_000)
def _stem(word: str) -> str:
    joined = word.replace(ZWNJ, "")
    if joined in EXCEPTIONS:
        return joined
    if joined in KNOWN_PLURALS:
        return KNOWN_PLURALS[joined]
    verb = _verb_stem(joined)
    if verb:
        return verb
    for suffix in ("هایی", "های", "ها", "ترین"):
        if joined.endswith(suffix):
            base = joined[:-len(suffix)]
            if len(base) >= 3:
                return base
    if joined.endswith("تر"):
        base = joined[:-2]
        if base in COMPARATIVE_BASES:
            return base
    if joined.endswith("ی"):
        base = joined[:-1]
        if base.endswith("ا") and len(base) >= 3:
            return base
    return joined


def query_terms(text: str) -> list[str]:
    return [term for term in (_stem(word) for word in _words(text)) if term]


def index_stem_text(text: str) -> str:
    """Canonical stems and compound parts, excluding separately boosted surfaces."""
    result = []
    seen = set()
    for word in _words(text):
        stem = _stem(word)
        if stem and stem not in seen:
            seen.add(stem)
            result.append(stem)
        if ZWNJ in word:
            for part in word.split(ZWNJ):
                if not part or part in PREFIXES or part in SUFFIXES or part in seen:
                    continue
                seen.add(part)
                result.append(part)
    return " ".join(result)


def surface_text(text: str) -> str:
    """Surface forms that differ from their canonical stem; ranked at 1.5x."""
    result = []
    seen = set()
    for word in _words(text):
        joined = word.replace(ZWNJ, "")
        if joined and joined != _stem(word) and joined not in seen:
            seen.add(joined)
            result.append(joined)
    return " ".join(result)


def index_text(text: str) -> str:
    result: list[str] = []
    seen: set[str] = set()
    for word in _words(text):
        joined = word.replace(ZWNJ, "")
        for term in (joined, _stem(word)):
            if term and term not in seen:
                seen.add(term)
                result.append(term)
        if ZWNJ in word:
            for part in word.split(ZWNJ):
                if not part or part in PREFIXES or part in SUFFIXES:
                    continue
                if part not in seen:
                    seen.add(part)
                    result.append(part)
    return " ".join(result)
