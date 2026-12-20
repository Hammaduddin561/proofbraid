"""Small fan-in package for offline dependent-recall eval."""


def format_error(code: int, detail: str) -> str:
    """Shared helper many callers depend on."""
    return f"E{code}: {detail}"


def validate(value: int) -> int:
    if value < 0:
        raise ValueError(format_error(1, "negative"))
    return value
