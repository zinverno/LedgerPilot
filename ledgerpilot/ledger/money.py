import re

MAX_SQLITE_INT = 2**63 - 1


def _units(value: str, places: int) -> int:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,19}(?:\.[0-9]{1,9})?", value):
        raise ValueError("Ожидалась неотрицательная десятичная строка с допустимой точностью")
    whole, _, fraction = value.partition(".")
    if len(fraction) > places:
        raise ValueError("Лишние десятичные знаки")
    result = int(whole + fraction.ljust(places, "0"))
    if result > MAX_SQLITE_INT:
        raise ValueError("Сумма превышает диапазон SQLite INTEGER")
    return result


def kopecks(rubles: str) -> int:
    return _units(rubles, 2)


def nanorubles(rubles: str) -> int:
    return _units(rubles, 9)


def format_rubles(amount: int) -> str:
    whole, fraction = divmod(abs(amount), 100)
    return f"{'-' if amount < 0 else ''}{whole}.{fraction:02d}"
