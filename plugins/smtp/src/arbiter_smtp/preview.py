"""Read-only display of an already resolved SMTP preview."""

from __future__ import annotations

from collections import Counter
from email.header import decode_header, make_header
from html import escape
from html.parser import HTMLParser
import re
from typing import Any

from .inputs import PreviewEmailInput, PreviewReplyInput


# Rebuild a small formatting vocabulary. Never emit input tags, attributes,
# styles or navigable links verbatim, even when the client ignores the CSP.
_BLOCKS = frozenset("p div h1 h2 h3 h4 h5 h6 blockquote pre ul ol li table tr".split())
_FORMATTING = _BLOCKS | set("strong b em i u s del code sub sup th td".split())
_CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")


def _display(value: str) -> str:
    return _CONTROLS.sub("�", value.replace("\r\n", "\n").replace("\r", "\n"))


class _Body(HTMLParser):
    def __init__(self, rich: bool) -> None:
        super().__init__()
        self.rich = rich
        self.parts: list[str] = []
        self.stack: list[str] = []
        self.open_tags: Counter[str] = Counter()
        self.hidden: str | None = None
        self.link: str | None = None

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.parts.append(escape(data) if self.rich else data)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.hidden:
            return
        if tag in ("script", "style", "title"):
            self.hidden = tag
        elif tag == "a":
            self.link = dict(attrs).get("href")
        elif tag == "img":
            self.handle_data("[" + (dict(attrs).get("alt") or "Image omitted") + "]")
        elif tag in ("br", "hr"):
            self.parts.append(f"<{tag}>" if self.rich else "\n")
        elif tag in _FORMATTING:
            if self.rich:
                self.parts.append(f"<{tag}>")
                self.stack.append(tag)
                self.open_tags[tag] += 1
            elif tag in _BLOCKS:
                self.parts.append("\n• " if tag == "li" else "\n")
            elif tag in ("th", "td"):
                self.parts.append("\t")

    def handle_endtag(self, tag: str) -> None:
        if self.hidden:
            if tag == self.hidden:
                self.hidden = None
        elif tag == "a" and self.link:
            self.handle_data(f" ({self.link})")
            self.link = None
        elif self.open_tags[tag]:
            # A closing container can imply the end of a list item, row or cell.
            # Counts let us ignore unmatched end tags without scanning the stack.
            while self.stack:
                current = self.stack.pop()
                self.open_tags[current] -= 1
                self.parts.append(f"</{current}>")
                if current == tag:
                    break
        elif not self.rich and tag in _BLOCKS:
            self.parts.append("\n")


def _body(source: str, rich: bool) -> str:
    parser = _Body(rich)
    try:
        parser.feed(source)
        parser.close()
    except (AssertionError, ValueError):
        # Some Python versions reject malformed declarations. Show literal source.
        return f"<pre>{escape(source)}</pre>" if rich else source
    parser.parts.extend(f"</{tag}>" for tag in reversed(parser.stack))
    return "".join(parser.parts).strip()


def _delivery(plan: dict[str, Any]) -> list[tuple[str, str]]:
    draft = plan["draft"]
    copy, answered = plan["effects"]["sent_copy"], plan["effects"]["mark_answered"]
    rows: list[tuple[str, str]] = []
    destination = (
        draft["folder"] if draft["allowed"] else "Unavailable — " + draft["reason"]
    )
    rows.append(("Save draft", destination))
    rows.append(("Sent copy", copy["folder"] if copy["planned"] else copy["reason"]))
    if plan["source"]:
        rows.append(
            ("Mark answered", "Yes" if answered["planned"] else answered["reason"])
        )
    return rows


_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Email preview</title>
<style>
:root{color-scheme:light dark;--paper:#fff;--ink:#192333;--muted:#59677a;--line:#e3e7ed;
--soft:#f6f8fb;--accent:#4657ba;--tint:#ebefff;--ok:#18734e;--warn:#825100;--alert:#fff5d9}
@media(prefers-color-scheme:dark){
:root{--paper:#1b1e24;--ink:#edf0f5;--muted:#adb7c6;--line:#353b46;--soft:#22262e;
--accent:#b8c4ff;--tint:#323959;--ok:#7bdfb3;--warn:#ffdb88;--alert:#40321d}}
body{margin:0;background:var(--paper);color:var(--ink);font:16px/1.55 system-ui,sans-serif}
main{--pad:clamp(16px,4vw,36px);max-width:48rem;margin:auto;overflow-wrap:anywhere}
header{padding:var(--pad) var(--pad) 1.25rem;border-bottom:1px solid var(--line)}
.subject,.sender,footer{display:flex;align-items:center;gap:.85rem}
.subject,footer{justify-content:space-between}
header h1{font-size:1.4rem;line-height:1.3;font-weight:650;letter-spacing:-.02em;margin:0}
.badge{display:flex;align-items:center;gap:.4rem;background:var(--tint);color:var(--accent);
border-radius:6px;font-size:.78rem;font-weight:600;padding:.2rem .55rem;flex:none}
.sender{margin-top:1.35rem;align-items:flex-start;font-size:.94rem}
.avatar{display:grid;place-items:center;flex:none;width:2.65rem;height:2.65rem;
border-radius:50%;font-size:1.1rem;font-weight:600;color:white;background:#5163ba}
.addresses{min-width:0}
.addresses span,.recipient,footer,summary,.history,dl{color:var(--muted);font-size:.86rem}
.recipient{margin-top:.16rem;display:flex;gap:.5rem}
.recipient span{min-width:1.7rem}
.recipient bdi{color:var(--ink)}
aside{background:var(--alert);color:var(--warn);padding:.6rem .9rem;margin-top:.85rem;font-size:.9rem}
article{padding:1.5rem var(--pad);overflow:auto}
article>:first-child{margin-top:0}article>:last-child{margin-bottom:0}
pre{font:inherit;white-space:pre-wrap;margin:0}
blockquote{border-left:3px solid var(--line);padding-left:1rem;margin:1rem 0}
table{border-collapse:collapse}th,td{padding:.25rem .5rem;border:1px solid var(--line)}
summary{cursor:pointer;width:fit-content;font-weight:500}
summary:hover{color:var(--accent)}
.history{margin:0 var(--pad) 1.5rem}
.history summary{list-style:none;display:flex;align-items:center;gap:.5rem}
.history summary::-webkit-details-marker{display:none}
.history summary:before{content:"•••";letter-spacing:.12em;padding:0 .4rem;
line-height:1.15rem;border-radius:5px;background:var(--soft);border:1px solid var(--line)}
.history[open] summary:before{content:"−"}
.history div{margin-top:.9rem;overflow:auto}
footer{align-items:baseline;flex-wrap:wrap;padding:1rem var(--pad);background:var(--soft);
border-top:1px solid var(--line);font-size:.8rem}
footer details{flex:1 1 10rem;min-width:0}
dl{display:grid;grid-template-columns:auto 1fr;gap:.3rem 1rem;margin-bottom:0}
dd{margin:0;min-width:0;color:var(--ink)}
.ok{color:var(--ok)}.blocked{color:var(--warn)}
@media(max-width:440px){.addresses span.address{display:block}.subject{align-items:flex-start}
.avatar{width:2rem;height:2rem;font-size:.95rem}.sender{gap:.65rem}}
</style></head><body><main><header><div class="subject">"""

_BADGE = """<span class="badge"><svg aria-hidden="true" width="15" height="15"
viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8">
<rect x="2" y="4" width="20" height="16" rx="3"/><path d="m3 6 9 7 9-7"/>
</svg>Preview</span></div>"""


def _sender(sender: str) -> str:
    # The composer uses formataddr, which encodes non-ASCII display names.
    name, separator, address = sender.rpartition(" <")
    if separator:
        if name.lower().startswith("=?utf-8?"):
            try:
                name = str(make_header(decode_header(name)))
            except (ValueError, LookupError):
                pass  # Keep a malformed display name visible as supplied.
        label = f"<bdi>{escape(name)}</bdi>"
        mailbox = f' <span class="address"><bdi>{escape("<" + address)}</bdi></span>'
    else:
        label, mailbox = f"<bdi>{escape(sender)}</bdi>", ""
    initial = (name or sender)[:1].upper()
    return (
        f'<div class="sender"><div class="avatar" aria-hidden="true">{escape(initial)}</div>'
        f'<div class="addresses" role="group" aria-label="From"><strong>{label}</strong>{mailbox}'
    )


def render_preview(
    plan: dict[str, Any], request: PreviewEmailInput | PreviewReplyInput
) -> str:
    rich = request.preview_format == "html"
    recipients = [
        (label, ", ".join(plan[label.lower()]))
        for label in ("To", "Cc", "Bcc")
        if plan[label.lower()]
    ]
    delivery = _delivery(plan)
    send = plan["send"]
    warnings = plan["warnings"]
    text, html = request.text_body, request.html_body

    # Composition appends the quote to each supplied body. Split at the
    # original boundary, never at a marker that the author might also use.
    if html and (rich or not text):
        body = _body(html, rich)
        history = _body(plan["html_body"].removeprefix(html), rich)
    else:
        assert text
        body = f'<pre dir="auto">{escape(text)}</pre>' if rich else text
        history = plan["text_body"].removeprefix(text).lstrip("\n")
        if history and rich:
            history = f"<pre>{escape(history)}</pre>"

    if not rich:
        rows = [
            ("Account", plan["account"]),
            ("From", plan["from"]),
            *recipients,
            ("Attachments", "None"),
            ("Send", "Allowed" if send["allowed"] else "Blocked — " + send["why_not"]),
            *delivery,
        ]
        lines = ["Subject: " + plan["subject"]]
        lines.extend(f"{label}: {value}" for label, value in rows)
        lines.extend("Warning: " + warning for warning in warnings)
        lines.extend(["", body])
        if history:
            lines.extend(["", "Quoted history", history])
        return _display("\n".join(lines))

    parts = [
        _PAGE,
        f'<h1 dir="auto">{escape(plan["subject"])}</h1>',
        _BADGE,
        _sender(plan["from"]),
    ]
    for label, value in recipients:
        parts.append(
            f'<div class="recipient"><span>{label}</span><bdi>{escape(value)}</bdi></div>'
        )
    parts.append("</div></div>")
    if not send["allowed"]:
        parts.append(
            f'<aside><strong>Sending blocked</strong> · {escape(send["why_not"])}</aside>'
        )
    parts.extend(
        f"<aside><strong>Warning</strong> · {escape(warning)}</aside>"
        for warning in warnings
    )
    parts.append("</header>")
    parts.append(f'<article dir="auto">{body}</article>')
    if history:
        parts.append(
            f'<details class="history"><summary>Quoted history</summary><div dir="auto">{history}</div></details>'
        )
    parts.append("<footer><details><summary>Delivery details</summary><dl>")
    parts.extend(
        f'<dt>{label}</dt><dd dir="auto">{escape(value)}</dd>'
        for label, value in [
            ("Account", plan["account"]),
            ("Attachments", "None"),
            *delivery,
        ]
    )
    parts.append("</dl>")
    if html:
        parts.append(
            "<p>Basic formatting only. Links are inactive. Images and styles are omitted.</p>"
        )
    parts.append("</details>")
    if send["allowed"]:
        parts.append('<span class="ok">✓ Sending allowed</span>')
    else:
        parts.append('<span class="blocked">Blocked</span>')
    parts.append("</footer></main></body></html>")
    return _display("".join(parts))
