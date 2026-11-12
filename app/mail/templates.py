"""Render outbound subject/body from app/templates/email/*.txt (string.Template syntax)."""
from pathlib import Path
from string import Template

TEMPLATE_DIR = Path(__file__).resolve().parent.parent / "templates" / "email"


def render_body(template: str, ctx: dict) -> str:
    text = (TEMPLATE_DIR / f"{template}.txt").read_text(encoding="utf-8")
    return Template(text).safe_substitute({k: ("" if v is None else v) for k, v in ctx.items()})


def render_subject(number: str, subject: str, reply: bool = False) -> str:
    """Outbound subject is always `[TKT-YYYY-NNNNN] <subject>` (prefixed `Re: ` for replies)."""
    base = f"[{number}] {subject}".strip()
    return f"Re: {base}" if reply else base
