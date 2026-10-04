"""Inline XBRL transformation rules (the `format` attribute), applied deterministically.

A transform turns the displayed text into the XBRL lexical value, e.g.
  ixt:num-dot-decimal        "1,234.5"          -> "1234.5"
  ixt:fixed-zero             "—"                -> "0"
  ixt-sec:numwordsen         "three"            -> "3"
  ixt:date-monthname-day-year-en "January 28, 2025" -> "2025-01-28"

Rules are looked up by (namespace, local name), because the same prefix ("ixt") points to
different registry versions in different filings. Only transforms seen in the EDGAR data are
implemented; anything else raises TransformError so the fact is marked unresolved instead of guessed.
"""

import re

# Transformation registry versions (XII) and the SEC's own registry.
IXT_NAMESPACES = {
    "http://www.xbrl.org/inlineXBRL/transformation/2010-04-20",   # TR 1
    "http://www.xbrl.org/inlineXBRL/transformation/2011-07-31",   # TR 2
    "http://www.xbrl.org/inlineXBRL/transformation/2015-02-26",   # TR 3
    "http://www.xbrl.org/inlineXBRL/transformation/2020-02-12",   # TR 4
    "http://www.xbrl.org/inlineXBRL/transformation/2022-02-16",   # TR 5
}
IXT_SEC_NAMESPACE = "http://www.sec.gov/inlineXBRL/transformation/2015-08-31"

MONTHS = {name: i for i, name in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august",
     "september", "october", "november", "december"], start=1)}
MONTHS.update({name[:3]: i for name, i in list(MONTHS.items())})
MONTHS["sept"] = 9

NUMBER_WORDS = {
    "zero": 0, "no": 0, "none": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13,
    "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
    "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80,
    "ninety": 90,
}
SCALE_WORDS = {"hundred": 100, "thousand": 1000, "million": 10**6, "billion": 10**9}

EXCHANGES = {  # ixt-sec:exchnameen -> EDGAR exchange code
    "nasdaq": "NASDAQ", "new york stock exchange": "NYSE", "nyse": "NYSE", "nyse american": "NYSEAMER",
    "nyse arca": "NYSEArca", "cboe": "CboeBZX", "chicago stock exchange": "CHX", "boston stock exchange": "BSE",
}
FILER_CATEGORIES = {  # ixt-sec:entityfilercategoryen -> dei:EntityFilerCategory enumeration
    "large accelerated filer": "Large Accelerated Filer", "accelerated filer": "Accelerated Filer",
    "non-accelerated filer": "Non-accelerated Filer",
}


class TransformError(ValueError):
    """The displayed text cannot be converted with this transform (or the transform is unknown)."""


def normalize_space(text):
    return re.sub(r"\s+", " ", text.replace("\xa0", " ")).strip()


def normalize_words(text):
    """Lower-case words with every dash variant ('three‑year', 'twenty–one') turned into a space."""
    return re.sub(r"[‐-―\-]", " ", normalize_space(text).lower())


# ---------------------------------------------------------------- numbers
def num_dot_decimal(text):
    """'1,234.56' -> '1234.56'. Group separators: comma, space, nbsp, apostrophe."""
    cleaned = re.sub(r"[,\s\xa0'’]", "", text)
    if not re.fullmatch(r"\d+(\.\d+)?|\.\d+", cleaned):
        raise TransformError(f"not a dot-decimal number: {text!r}")
    return cleaned


def num_comma_decimal(text):
    """'1.234,56' -> '1234.56'."""
    cleaned = re.sub(r"[.\s\xa0'’]", "", text).replace(",", ".")
    if not re.fullmatch(r"\d+(\.\d+)?|\.\d+", cleaned):
        raise TransformError(f"not a comma-decimal number: {text!r}")
    return cleaned


def num_words_en(text):
    """English number words: 'three' -> '3', 'twenty-one' -> '21', 'no' / 'none' -> '0'. Digits pass through."""
    words = normalize_words(text).replace(",", " ").split()
    words = [w for w in words if w != "and"]
    if len(words) == 1 and re.fullmatch(r"[\d.]+", words[0]):
        return words[0]
    total, current = 0, 0
    for word in words:
        if word in NUMBER_WORDS:
            current += NUMBER_WORDS[word]
        elif word == "hundred":
            current *= 100
        elif word in SCALE_WORDS:
            total += current * SCALE_WORDS[word]
            current = 0
        else:
            raise TransformError(f"not an English number: {text!r}")
    return str(total + current)


def num_unit_decimal(text):
    """'5 dollars 20 cents' -> '5.20' (integer part, then fraction part)."""
    numbers = re.findall(r"\d+", text.replace(",", ""))
    if not numbers or len(numbers) > 2:
        raise TransformError(f"not a unit-decimal number: {text!r}")
    return numbers[0] + ("." + numbers[1].zfill(2) if len(numbers) == 2 else "")


# ---------------------------------------------------------------- dates
def _date(year, month, day):
    year, month, day = int(year), int(month), int(day)
    if year < 100:
        year += 2000
    if not (1 <= month <= 12 and 1 <= day <= 31):
        raise TransformError(f"bad date {year}-{month}-{day}")
    return f"{year:04d}-{month:02d}-{day:02d}"


def _month(name):
    month = MONTHS.get(name.lower().rstrip("."))
    if not month:
        raise TransformError(f"unknown month {name!r}")
    return month


def date_monthname_day_year_en(text):
    """'January 28, 2025' -> '2025-01-28'."""
    m = re.fullmatch(r"([A-Za-z]+)\.?\s*(\d{1,2})(?:st|nd|rd|th)?,?\s*(\d{2,4})", normalize_space(text))
    if not m:
        raise TransformError(f"not 'Month day, year': {text!r}")
    return _date(m.group(3), _month(m.group(1)), m.group(2))


def date_day_monthname_year_en(text):
    """'28 January 2025' -> '2025-01-28'."""
    m = re.fullmatch(r"(\d{1,2})\s*([A-Za-z]+)\.?,?\s*(\d{2,4})", normalize_space(text))
    if not m:
        raise TransformError(f"not 'day Month year': {text!r}")
    return _date(m.group(3), _month(m.group(2)), m.group(1))


def date_month_day_year(text):
    """'1/28/2025' or '01-28-25' -> '2025-01-28'."""
    m = re.fullmatch(r"(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{2,4})", normalize_space(text))
    if not m:
        raise TransformError(f"not month/day/year: {text!r}")
    return _date(m.group(3), m.group(1), m.group(2))


def date_year_month_day(text):
    """'2025-01-28' or '2025/1/28' -> '2025-01-28'."""
    m = re.fullmatch(r"(\d{4})[/\-.](\d{1,2})[/\-.](\d{1,2})", normalize_space(text))
    if not m:
        raise TransformError(f"not year-month-day: {text!r}")
    return _date(m.group(1), m.group(2), m.group(3))


def date_monthname_day_en(text):
    """'December 31' -> '--12-31' (xs:gMonthDay, e.g. a fiscal year end)."""
    m = re.fullmatch(r"([A-Za-z]+)\.?\s*(\d{1,2})(?:st|nd|rd|th)?", normalize_space(text))
    if not m:
        raise TransformError(f"not 'Month day': {text!r}")
    return f"--{_month(m.group(1)):02d}-{int(m.group(2)):02d}"


def date_month_day(text):
    """'12/31' or '12-31' -> '--12-31'."""
    m = re.fullmatch(r"(\d{1,2})[/\-.](\d{1,2})", normalize_space(text))
    if not m:
        raise TransformError(f"not month/day: {text!r}")
    return f"--{int(m.group(1)):02d}-{int(m.group(2)):02d}"


def date_monthname_year_en(text):
    """'January 2027' -> '2027-01' (xs:gYearMonth)."""
    m = re.fullmatch(r"([A-Za-z]+)\.?,?\s*(\d{4})", normalize_space(text))
    if not m:
        raise TransformError(f"not 'Month year': {text!r}")
    return f"{m.group(2)}-{_month(m.group(1)):02d}"


# ---------------------------------------------------------------- SEC durations and enumerations
def _duration(unit):
    """ixt-sec:duryear '2.5' -> 'P2Y6M' style xs:duration. Fractions go to the next smaller unit."""
    def convert(text):
        value = normalize_space(text)
        words = value.lower().split()
        if words and not re.fullmatch(r"[\d.]+", words[0]):
            value = num_words_en(words[0])     # 'three years' -> 3 (durwordsen)
        else:
            value = words[0] if words else ""
        if not re.fullmatch(r"\d+(\.\d+)?", value):
            raise TransformError(f"not a duration: {text!r}")
        whole, _, fraction = value.partition(".")
        result = f"P{int(whole)}{unit}"
        if fraction and int(fraction):
            smaller = {"Y": ("M", 12), "M": ("D", 30), "W": ("D", 7), "D": (None, 0)}[unit]
            if smaller[0]:
                result += f"{round(float('0.' + fraction) * smaller[1])}{smaller[0]}"
        return result
    return convert


def dur_words_en(text):
    """'three years' / 'six months' / '10 years' -> 'P3Y' / 'P6M' / 'P10Y'."""
    words = normalize_words(text).split()
    units = {"year": "Y", "years": "Y", "month": "M", "months": "M", "day": "D", "days": "D",
             "week": "W", "weeks": "W"}
    parts, number = [], []
    for word in words:
        if word in units:
            parts.append(f"{num_words_en(' '.join(number)) if number else '1'}{units[word]}")
            number = []
        elif word not in ("and", ","):
            number.append(word)
    if not parts:
        raise TransformError(f"not a word duration: {text!r}")
    return "P" + "".join(parts)


def ballot_box(text):
    """☒ / ☑ -> 'true', ☐ -> 'false'."""
    value = normalize_space(text)
    if value in ("☒", "☑", "x", "X"):
        return "true"
    if value == "☐":
        return "false"
    raise TransformError(f"not a ballot box: {text!r}")


def exchange_name(text):
    name = normalize_space(text).lower().removeprefix("the ")
    for key in sorted(EXCHANGES, key=len, reverse=True):
        if name.startswith(key):
            return EXCHANGES[key]
    raise TransformError(f"unknown exchange {text!r}")


def filer_category(text):
    value = FILER_CATEGORIES.get(normalize_space(text).lower())
    if not value:
        raise TransformError(f"unknown filer category {text!r}")
    return value


def plain_name(text):
    """State / country names: kept as the normalized name (an EDGAR code table is not bundled)."""
    return normalize_space(text)


def fixed(value):
    return lambda text: value


# Local names across registry versions (TR1-3 used run-together names, TR4+ hyphenated ones).
RULES = {
    "num-dot-decimal": num_dot_decimal, "numdotdecimal": num_dot_decimal,
    "numcommadot": num_dot_decimal, "num-comma-decimal": num_comma_decimal,
    "numcommadecimal": num_comma_decimal, "numdotcomma": num_comma_decimal,
    "num-unit-decimal": num_unit_decimal, "numunitdecimal": num_unit_decimal,
    "fixed-zero": fixed("0"), "zerodash": fixed("0"), "numdash": fixed("0"),
    "fixed-empty": fixed(""), "fixed-true": fixed("true"), "fixed-false": fixed("false"),
    "booleantrue": fixed("true"), "booleanfalse": fixed("false"),
    "date-monthname-day-year-en": date_monthname_day_year_en, "datemonthdayyearen": date_monthname_day_year_en,
    "datelongmonthdayyear": date_monthname_day_year_en, "dateshortmonthdayyear": date_monthname_day_year_en,
    "date-day-monthname-year-en": date_day_monthname_year_en, "datedaymonthyearen": date_day_monthname_year_en,
    "datelongdaymonthyear": date_day_monthname_year_en, "dateshortdaymonthyear": date_day_monthname_year_en,
    "date-month-day-year": date_month_day_year, "datemonthdayyear": date_month_day_year,
    "dateslashus": date_month_day_year, "datedotus": date_month_day_year,
    "date-year-month-day": date_year_month_day, "dateyearmonthday": date_year_month_day,
    "date-monthname-day-en": date_monthname_day_en, "datemonthdayen": date_monthname_day_en,
    "datelongmonthday": date_monthname_day_en, "dateshortmonthday": date_monthname_day_en,
    "date-month-day": date_month_day, "datemonthday": date_month_day, "dateslashmonthday": date_month_day,
    "date-monthname-year-en": date_monthname_year_en, "datelongmonthyear": date_monthname_year_en,
    "dateshortmonthyear": date_monthname_year_en, "datemonthyearen": date_monthname_year_en,
}
SEC_RULES = {
    "numwordsen": num_words_en, "numinf": fixed("INF"),
    "duryear": _duration("Y"), "durmonth": _duration("M"), "durweek": _duration("W"), "durday": _duration("D"),
    "durwordsen": dur_words_en, "boolballotbox": ballot_box, "exchnameen": exchange_name,
    "entityfilercategoryen": filer_category, "stateprovnameen": plain_name,
    "countrynameen": plain_name, "edgarprovcountryen": plain_name,
}


def apply_transform(namespace, local_name, text):
    """Return the XBRL lexical value for `text`. Raises TransformError when it can't be done."""
    if namespace in IXT_NAMESPACES:
        rule = RULES.get(local_name)
    elif namespace == IXT_SEC_NAMESPACE:
        rule = SEC_RULES.get(local_name)
    else:
        rule = None
    if rule is None:
        raise TransformError(f"unsupported transform {{{namespace}}}{local_name}")
    return rule(text)
