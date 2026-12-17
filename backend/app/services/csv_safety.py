"""Protection against spreadsheet formula injection in CSV downloads."""

import re

# Spreadsheet applications evaluate cells starting with these characters as formulas.
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
# A signed plain number ("-12.5", "+44 20 7946 0000") is read as a number or as text,
# never as a formula, so it is exported unchanged.
_SIGNED_NUMBER = re.compile(r"[+-][0-9][0-9 .,]*")


def spreadsheet_safe(value: object) -> object:
    """Prefix text that a spreadsheet would execute so it is shown as literal text.

    Only strings are changed: numbers, dates and decimals (including negative values),
    and strings holding a signed plain number, are written unchanged. Other text
    starting with ``+`` or ``-`` is still prefixed, because spreadsheets evaluate it
    (``-X1`` is a reference to cell X1), so such values gain a leading ``'`` in exports.
    """
    if (
        isinstance(value, str)
        and value.startswith(_FORMULA_PREFIXES)
        and not _SIGNED_NUMBER.fullmatch(value)
    ):
        return f"'{value}"
    return value
