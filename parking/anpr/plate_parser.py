import re


REGIONS = {
    "01": "Бишкек",
    "02": "г. Ош",
    "03": "Баткенская область",
    "04": "Джалал-Абадская область",
    "05": "Нарынская область",
    "06": "Ошская область",
    "07": "Таласская область",
    "08": "Чуйская область",
    "09": "Иссык-Кульская область",
    "10": "Легализованный автомобиль",
    "11": "Временная регистрация",
}

_CYRILLIC_LOOKALIKES = str.maketrans({
    "А": "A", "В": "B", "Е": "E", "К": "K", "М": "M",
    "Н": "H", "О": "O", "Р": "P", "С": "C", "Т": "T",
    "У": "Y", "Х": "X", "І": "I",
})

_DIGIT_POSITION_FIXES = str.maketrans({"O": "0", "I": "1", "B": "8", "S": "5"})
_LETTER_POSITION_FIXES = str.maketrans({"0": "O", "1": "I", "8": "B", "5": "S"})


MODERN_PATTERN = re.compile(r"^(0[1-9]|10|11)(\d{3})([A-Z]{2,3})$")


OLD_FIVE_PATTERN = re.compile(r"^(\d{5})([A-Z]{2})$")
OLD_PATTERN = re.compile(r"^([A-Z])(\d{4})([A-Z]{1,2})$")


def normalize_plate(text: str) -> str:
    """
    Удаляет пробелы и посторонние символы.

    Например:
    '01 506 AVD' -> '01506AVD'
    """
    if not isinstance(text, str):
        return ""
    return re.sub(r"[^A-Z0-9]", "", text.upper().translate(_CYRILLIC_LOOKALIKES))


def _correct_modern_confusables(candidate: str) -> tuple[str, bool]:
    """Apply only position-specific OCR substitutions to the known 8-char format."""
    if len(candidate) != 8:
        return candidate, False

    corrected = candidate[:2].translate(_DIGIT_POSITION_FIXES)
    corrected += candidate[2:5].translate(_DIGIT_POSITION_FIXES)
    corrected += candidate[5:8].translate(_LETTER_POSITION_FIXES)
    return corrected, corrected != candidate


def _correct_legacy_confusables(candidate: str) -> tuple[str, bool]:
    if OLD_FIVE_PATTERN.fullmatch(candidate):
        corrected = candidate[:5].translate(_DIGIT_POSITION_FIXES)
        corrected += candidate[5:].translate(_LETTER_POSITION_FIXES)
    elif OLD_PATTERN.fullmatch(candidate) or (
            len(candidate) in (6, 7) and candidate[:1].isalpha()
            and candidate[1:5].isalnum() and candidate[5:].isalnum()):
        corrected = candidate[0].translate(_LETTER_POSITION_FIXES)
        corrected += candidate[1:5].translate(_DIGIT_POSITION_FIXES)
        corrected += candidate[5:].translate(_LETTER_POSITION_FIXES)
    else:
        return candidate, False
    return corrected, corrected != candidate


def parse_plate(texts: str | list[str]) -> dict | None:
    """
    Проверяет номер и определяет регион.

    Принимает:
        str       - результат распознавания номера
        list[str] - фрагменты OCR

    Возвращает:
        словарь с данными номера или None.
    """

    # 1. Приводим вход к одному формату
    if isinstance(texts, str):
        texts = [texts]

    parts = []
    unicode_correction_applied = False

    # 2. Очищаем OCR-текст
    for text in texts:
        if not isinstance(text, str):
            continue
        translated = text.upper().translate(_CYRILLIC_LOOKALIKES)
        unicode_correction_applied |= translated != text.upper()
        # Do not silently delete unknown letters: that can accidentally turn
        # unrelated Cyrillic text into one of the legacy ASCII patterns.
        if any(char.isalpha() and not char.isascii() for char in translated):
            return None
        token = normalize_plate(translated)

        # Пропускаем обозначение страны
        if token == "KG":
            continue

        # Убираем KG перед номером или регионом
        if token.startswith("KG"):
            remaining = token[2:]

            if (remaining in REGIONS or MODERN_PATTERN.fullmatch(remaining)
                    or OLD_FIVE_PATTERN.fullmatch(remaining) or OLD_PATTERN.fullmatch(remaining)):
                token = remaining

        if token:
            parts.append(token)

    if not parts:
        return None

    # 3. Only join OCR fragments in their original reading order. Reordering
    # fragments can turn unrelated text into a syntactically valid plate.
    joined = "".join(parts)
    candidates = [joined]
    if len(parts) > 1 and parts[-1] == "KG":
        candidates.append("".join(parts[:-1]))

    # Region tokens may be reported as a separate OCR fragment to the left.
    # Preserve their order and only recognize a known region in that position.
    if len(parts) > 1 and parts[0] in REGIONS:
        candidates.append(parts[0] + "".join(parts[1:]))

    if joined.startswith("KG"):
        candidates.append(joined[2:])
    # Some OCR outputs place the printed country mark between the region and
    # serial. Remove it only in that exact surrounding format.
    candidates.append(re.sub(
        r"^((?:0[1-9]|10|11))KG(?=\d{3}[A-Z]{3}$)", r"\1", joined
    ))

    for candidate in dict.fromkeys(candidates):

        modern_candidate, corrections_applied = _correct_modern_confusables(candidate)
        modern = MODERN_PATTERN.fullmatch(modern_candidate)

        if modern:
            code, digits, letters = modern.groups()
            if code not in REGIONS:
                continue

            return {
                "plate_number": modern_candidate,
                "country": "KG",
                "region_code": code,
                "region": REGIONS[code],
                "corrections_applied": corrections_applied or unicode_correction_applied,
            }

        legacy_candidate, legacy_corrections = _correct_legacy_confusables(candidate)
        old_five = OLD_FIVE_PATTERN.fullmatch(legacy_candidate)

        if old_five:
            return {
                "plate_number": legacy_candidate,
                "country": "KG",
                "region_code": None,
                "region": None,
                "corrections_applied": legacy_corrections or unicode_correction_applied,
            }

        old = OLD_PATTERN.fullmatch(legacy_candidate)

        if old:
            return {
                "plate_number": legacy_candidate,
                "country": "KG",
                "region_code": None,
                "region": None,
                "corrections_applied": legacy_corrections or unicode_correction_applied,
            }


    return None
