"""Callers of format_error — gold dependents for retrieval eval."""

from .core import format_error, validate


def handle_missing(name: str) -> str:
    return format_error(404, f"missing {name}")


def handle_denied(name: str) -> str:
    return format_error(403, f"denied {name}")


def handle_broken(name: str) -> str:
    return format_error(500, f"broken {name}")


def checked(value: int) -> int:
    return validate(value)
