"""Safe formatting of article bodies.

Authors write plain text with a few simple conventions; the result is escaped HTML (no raw HTML is ever accepted):

    ## Heading / ### Smaller heading
    - bullet  (or * bullet)          1. numbered step
    > quote                          ```  fenced code block  ```
    **bold**   `inline code`   [label](https://example.com)   https://bare-links-are-linked-too
"""
import re

from django.utils.html import escape

# The label is limited (audit SEC-011, Dec 2026): without a limit every "[" searched to the end of the line, so the time
# grew with the square of the text - 60,000 "[" kept the whole server process busy for 20 seconds.
LINK_RE = re.compile(r"\[([^\]\n]{1,300})\]\((https?://[^\s)]+)\)|(https?://[^\s<]+)")
BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
CODE_RE = re.compile(r"(`[^`\n]+`)")
HEADING_RE = re.compile(r"^(#{1,3})\s+(.*)$")
BULLET_RE = re.compile(r"^\s*[-*]\s+(.*)$")
NUMBER_RE = re.compile(r"^\s*\d+[.)]\s+(.*)$")
TRAILING = ".,;:!?"
REL = 'rel="noopener noreferrer nofollow" target="_blank"'


def _link(match):
    label, url, bare = match.group(1), match.group(2), match.group(3)
    if label is not None:
        return f'<a href="{url}" {REL}>{label}</a>'
    end = len(bare.rstrip(TRAILING))
    bare, trailing = bare[:end], bare[end:]
    return f'<a href="{bare}" {REL}>{bare}</a>{trailing}'


def _bold_outside_links(text):
    """Links first (kept aside as placeholders), then **bold**, so bold markers inside a URL cannot break the link."""
    links = []

    def keep(match):
        links.append(_link(match))
        return f"\x00{len(links) - 1}\x00"

    text = BOLD_RE.sub(r"<strong>\1</strong>", LINK_RE.sub(keep, text.replace("\x00", "")))
    return re.sub(r"\x00(\d+)\x00", lambda m: links[int(m.group(1))], text)


def _inline(text):
    """Escape first, then add the few supported inline tags (so user text can never inject markup)."""
    parts = CODE_RE.split(escape(text))
    out = []
    for part in parts:
        if part.startswith("`") and part.endswith("`") and len(part) > 2:
            out.append(f"<code>{part[1:-1]}</code>")
        else:
            out.append(_bold_outside_links(part))
    return "".join(out)


def _is_special(line):
    return bool(line.strip().startswith("```") or HEADING_RE.match(line) or BULLET_RE.match(line)
                or NUMBER_RE.match(line) or line.startswith(">"))


def _heading_levels(lines):
    """Heading tags for the `#` counts used outside code blocks: the top level used becomes h2, the next h3, then h4.

    The article page title is the h1, so headings never skip a level whatever convention the author follows
    ("#" or "##" for the top level). The visual size stays tied to the number of `#` (class kb-h1/2/3).
    """
    used, fenced = set(), False
    for line in lines:
        if line.strip().startswith("```"):
            fenced = not fenced
        elif not fenced and HEADING_RE.match(line):
            used.add(len(HEADING_RE.match(line).group(1)))
    return {hashes: 2 + rank for rank, hashes in enumerate(sorted(used))}


def render_body(text):
    lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    levels = _heading_levels(lines)
    html, i = [], 0
    while i < len(lines):
        line = lines[i]
        if line.strip().startswith("```"):
            code, i = [], i + 1
            while i < len(lines) and not lines[i].strip().startswith("```"):
                code.append(lines[i])
                i += 1
            i += 1  # closing fence (a missing one simply ends the block at the end of the text)
            html.append(f"<pre><code>{escape(chr(10).join(code))}</code></pre>")
            continue
        if not line.strip():
            i += 1
            continue
        heading = HEADING_RE.match(line)
        if heading:
            hashes = len(heading.group(1))
            level = levels[hashes]
            html.append(f'<h{level} class="kb-h{hashes}">{_inline(heading.group(2))}</h{level}>')
            i += 1
            continue
        for regex, tag in ((BULLET_RE, "ul"), (NUMBER_RE, "ol")):
            if regex.match(line):
                items = []
                while i < len(lines) and regex.match(lines[i]):
                    items.append(f"<li>{_inline(regex.match(lines[i]).group(1))}</li>")
                    i += 1
                html.append(f"<{tag}>{''.join(items)}</{tag}>")
                break
        else:
            if line.startswith(">"):
                quote = []
                while i < len(lines) and lines[i].startswith(">"):
                    quote.append(_inline(lines[i][1:].strip()))
                    i += 1
                html.append(f"<blockquote>{'<br>'.join(quote)}</blockquote>")
            else:
                para = []
                while i < len(lines) and lines[i].strip() and not _is_special(lines[i]):
                    para.append(_inline(lines[i].strip()))
                    i += 1
                html.append(f"<p>{'<br>'.join(para)}</p>")
    return "".join(html)
