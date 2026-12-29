from __future__ import annotations

import html
import re
from uuid import uuid4

_MARKDOWN_LINK = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_CODE_BLOCK = re.compile(r"```(?:[A-Za-z0-9_+-]+)?[ \t]*\n?([\s\S]*?)```")
_INLINE_CODE = re.compile(r"(?<!`)`([^`\n]+)`(?!`)")
_NESTED_BOLD_ITALIC = re.compile(r"\*\*(.+?)\*(.+?)\*\*\*", re.DOTALL)
_BOLD = re.compile(r"\*\*(?=\S)(.+?\S)\*\*", re.DOTALL)
_ITALIC = re.compile(r"(?<!\*)\*(?!\*)(?=\S)([^*\n]*\S)(?<!\*)\*(?!\*)")
_PROTECTED_TOKEN = re.compile(r"MODEL_BOT_PROTECTED_[a-f0-9]{32}_TOKEN")


def telegram_html(text: str) -> str:
    if not isinstance(text, str):
        text = str(text)
    protected: dict[str, str] = {}

    def protect(value: str) -> str:
        token = f"MODEL_BOT_PROTECTED_{uuid4().hex}_TOKEN"
        protected[token] = value
        return token

    text = _CODE_BLOCK.sub(
        lambda match: protect(f"<pre><code>{html.escape(match.group(1))}</code></pre>"),
        text,
    )
    text = _INLINE_CODE.sub(
        lambda match: protect(f"<code>{html.escape(match.group(1))}</code>"),
        text,
    )
    text = _MARKDOWN_LINK.sub(
        lambda match: protect(
            f'<a href="{html.escape(match.group(2), quote=True)}">'
            f"{html.escape(match.group(1))}</a>"
        ),
        text,
    )

    def render_inline(source: str, depth: int = 0) -> str:
        if depth >= 32:
            return html.escape(source)
        source = _NESTED_BOLD_ITALIC.sub(
            lambda match: protect(
                "<b>"
                + render_inline(match.group(1), depth + 1)
                + "<i>"
                + render_inline(match.group(2), depth + 1)
                + "</i></b>"
            ),
            source,
        )
        source = _BOLD.sub(
            lambda match: protect(
                "<b>" + render_inline(match.group(1), depth + 1) + "</b>"
            ),
            source,
        )
        source = _ITALIC.sub(
            lambda match: protect(
                "<i>" + render_inline(match.group(1), depth + 1) + "</i>"
            ),
            source,
        )
        return html.escape(source)

    rendered = render_inline(text)

    def expand_protected(source: str, depth: int = 0) -> str:
        if depth >= 32:
            return source
        return _PROTECTED_TOKEN.sub(
            lambda match: expand_protected(
                protected.get(match.group(), match.group()), depth + 1
            ),
            source,
        )

    return expand_protected(rendered)
