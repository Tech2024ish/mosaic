"""Protection against spreadsheet formula injection in CSV downloads."""

# Spreadsheet applications evaluate cells starting with these characters as formulas.
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def spreadsheet_safe(value: object) -> object:
    """Prefix text that a spreadsheet would execute so it is shown as literal text.

    Only strings are changed: numbers, dates and decimals (including negative values)
    are written unchanged.
    """
    if isinstance(value, str) and value.startswith(_FORMULA_PREFIXES):
        return f"'{value}"
    return value
