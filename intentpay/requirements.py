"""Verify numeric requirements against the buyer's own words."""

import re
from decimal import Decimal

from .models import Criteria, DomainError

NUMERALS = {
    "один": 1, "одна": 1, "одно": 1, "одну": 1, "одной": 1, "одним": 1,
    "два": 2, "две": 2, "двое": 2, "двоих": 2, "двух": 2, "двумя": 2, "вдвоем": 2,
    "три": 3, "трое": 3, "троих": 3, "трех": 3, "тремя": 3, "втроем": 3,
    "четыре": 4, "четверо": 4, "четырех": 4, "четырьмя": 4, "вчетвером": 4, "пять": 5, "шесть": 6,
    "пяти": 5, "шести": 6, "семь": 7, "семи": 7, "восемь": 8, "восьми": 8,
    "девять": 9, "девяти": 9, "десять": 10, "десяти": 10, "одиннадцать": 11,
    "двенадцать": 12, "тринадцать": 13, "четырнадцать": 14, "пятнадцать": 15,
    "шестнадцать": 16, "семнадцать": 17, "восемнадцать": 18, "девятнадцать": 19,
    "двадцать": 20, "тридцать": 30, "сорок": 40, "пятьдесят": 50,
    "шестьдесят": 60, "семьдесят": 70, "восемьдесят": 80, "девяносто": 90,
    "сто": 100, "двести": 200, "триста": 300, "четыреста": 400, "пятьсот": 500,
    "шестьсот": 600, "семьсот": 700, "восемьсот": 800, "девятьсот": 900,
}
NUMBER_WORD = r"(?:" + "|".join(NUMERALS) + r")\b"
NUMBER = rf"\d+(?: \d{{3}}(?!\d))*(?:[.,]\d+)?|{NUMBER_WORD}(?: {NUMBER_WORD}){{0,2}}"
WORD = r"[a-zа-я]+"
THOUSANDS = r"тыс(?:яч\w*)?\.?|[kк]\b"
CURRENCY = r"₽|руб\w*"
BUDGET = re.compile(r"\b(?:бюджет\w*|потолок|предел|потратить|лимит\w*)\s*[:—–-]?\s*"
                    rf"(?:до\s+|только\s+|не более\s+)?(?P<value>{NUMBER})\b"
                    rf"(?:\s*(?P<scale>{THOUSANDS}))?")
CEILING = re.compile(rf"\b(?:до|не более|не больше)\s+(?P<value>{NUMBER})\b"
                     rf"\s*(?:(?P<scale>{THOUSANDS})|{CURRENCY})")
MONEY_MENTION = re.compile(rf"\b(?P<value>{NUMBER})\b\s*(?:(?P<scale>{THOUSANDS})|{CURRENCY})")
AMOUNT = re.compile(rf"\b(?P<value>{NUMBER})\b(?:\s*(?P<scale>{THOUSANDS}))?")
QUANTITY = re.compile(rf"(?=\b(?P<value>{NUMBER})\b\s+(?P<words>{WORD}(?:[- ]{WORD}){{0,2}}))")
CAPACITY = re.compile(rf"\b(?:минимум(?:\s+на)?|не менее|на|с)\s+(?P<value>{NUMBER})\b"
                      r"\s+(?:порт\w*|вход\w*|канал\w*|мест\w*|чаш\w*|человек\w*|порци\w*)")
REMOVAL = re.compile(r"\b(?:без|вместо|убери\w*|не нуж\w*)\s+(?:[a-zа-я]+\s+)?$")


def normalize(text):
    return " ".join(text.lower().replace("ё", "е").split())


def number(match):
    value = match["value"]
    if value[0].isdecimal():
        return Decimal(value.replace(" ", "").replace(",", "."))
    parts = [NUMERALS[word] for word in value.split()]
    ranks = [len(str(part)) if part >= 20 else 1 for part in parts]
    if any(left <= right for left, right in zip(ranks, ranks[1:])):
        raise DomainError("buyer_quantity_or_budget_ambiguous")
    return Decimal(sum(parts))


def money(match):
    return number(match) * (100_000 if match["scale"] else 100)


def stem(word):
    return word[:5] if len(word) >= 5 else word


def role_words(products):
    roles = {}
    for product in products:
        name = re.split(r"\b(?:для|на|с|к|в|под|из)\b", normalize(product["name"]), maxsplit=1)[0]
        words = re.findall(WORD, name)[:3] + re.findall(WORD, product["role"])
        for word in words:
            if len(word) >= 4 and not word.endswith(("ая", "яя", "ый", "ий", "ой", "ые", "ие")):
                roles.setdefault(stem(word), set()).add(product["role"])
    return {word: next(iter(names)) for word, names in roles.items() if len(names) == 1}


def verify_requirements(criteria: Criteria, budget_source, user_messages, products):
    messages = [normalize(text) for text in user_messages]
    source = normalize(budget_source)
    quoted = re.compile(rf"(?<!\w){re.escape(source)}(?!\w)")
    if not source or not any(quoted.search(text) for text in messages):
        raise DomainError("budget_source_not_from_buyer")
    values = {money(match) for match in AMOUNT.finditer(source)}
    if values != {criteria.budget_minor}:
        raise DomainError("buyer_budget_conflict")
    for text in reversed(messages):
        explicit = {money(match) for pattern in (BUDGET, CEILING) for match in pattern.finditer(text)}
        if not explicit:
            explicit = {money(match) for match in MONEY_MENTION.finditer(text)}
        if explicit:
            if explicit != {criteria.budget_minor}:
                raise DomainError("buyer_budget_conflict")
            break
    else:
        raise DomainError("buyer_budget_missing")

    words = role_words(products)
    quantities, capacities, wanted_roles = {}, {}, set()
    all_numbers = set()
    for text in messages:
        all_numbers.update(number(match) for match in AMOUNT.finditer(text) if not match["scale"])
        current = {}
        for match in re.finditer(WORD, text):
            if role := words.get(stem(match[0])):
                if REMOVAL.search(text[:match.start()]):
                    wanted_roles.discard(role)
                    quantities.pop(role, None)
                    capacities.pop(role, None)
                else:
                    wanted_roles.add(role)
        for match in QUANTITY.finditer(text):
            following = re.findall(WORD, match["words"])
            if following[0] in {"и", "или", "на", "для", "в", "с"} or following[0].startswith("тыс"):
                continue
            for word in following:
                if word in {"и", "или", "на", "для", "в", "с"}:
                    break
                if role := words.get(stem(word)):
                    current.setdefault(role, set()).add(number(match))
                    break
        quantities.update(current)
        current_capacity = {}
        for match in CAPACITY.finditer(text):
            clause = re.split(r"[,;.!?]", text[:match.start()])[-1]
            anchors = re.findall(WORD, clause)[-4:]
            for word in reversed(anchors):
                if role := words.get(stem(word)):
                    current_capacity.setdefault(role, set()).add(number(match))
                    break
        capacities.update(current_capacity)
    needs = {need.role: need for need in criteria.needs}
    if not wanted_roles <= needs.keys():
        raise DomainError("buyer_composition_conflict")
    for role, counts in quantities.items():
        if role not in needs or counts != {needs[role].quantity}:
            raise DomainError("buyer_quantity_conflict")
    for role, minimums in capacities.items():
        if role not in needs or minimums != {needs[role].min_capacity}:
            raise DomainError("buyer_capacity_conflict")
    for need in criteria.needs:
        if any(value != 1 and value not in all_numbers for value in (need.quantity, need.min_capacity)):
            raise DomainError("buyer_quantity_conflict")
