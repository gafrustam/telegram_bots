"""The agents answer in Markdown; Telegram shows it as is, stars and pipes included. This turns it into Telegram's
HTML: bold, italics, code, links, headings, lists, quotes. Telegram has no tables: a narrow one stays a table in
monospace, a wider one would wrap on a phone, so it becomes lines or cards.

to_parts(text) -> [(html, plain)]: messages of at most LIMIT visible characters, each with its plain text to send
instead if Telegram refuses the markup. Used by the bot and by the scripts that write to its chat."""
import html
import re

LIMIT = 3900          # visible characters per message: Telegram takes 4096 after the markup is parsed
PRE_WIDTH = 34        # monospace characters a phone shows on one line
SHORT_CELL = 12       # a table whose values are all this short reads well as one line per row

FENCE = re.compile(r"^\s*(`{3,}|~{3,})\s*([\w+#.-]*)\s*$")
HEADING = re.compile(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
RULE = re.compile(r"^\s{0,3}([-*_])(\s*\1){2,}\s*$")
BULLET = re.compile(r"^(\s*)[-*+]\s+(\[[ xX]\]\s+)?(.*)$")
NUMBERED = re.compile(r"^(\s*)(\d{1,3}[.)])\s+(.*)$")
QUOTE = re.compile(r"^\s{0,3}>\s?(.*)$")
TABLE_SEP = re.compile(r"^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$")

ESCAPED = re.compile(r"\\([\\`*_{}\[\]()#+\-.!|~>])")
CODE = re.compile(r"(`+)(.+?)\1", re.S)
LINK = re.compile(r"\[([^\]\n]+)\]\((\s*(?:https?://|tg://|mailto:)[^)\s]+)\s*\)")
URL = re.compile(r"(?:https?://|tg://)[^\s<>\"*]+")
INLINE = (
    (re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*(?!\*)", re.S), r"<b>\1</b>"),  # «**a *b***»: the last two close it
    (re.compile(r"(?<!\w)__(?=\S)(.+?)(?<=\S)__(?!\w)", re.S), r"<b>\1</b>"),
    (re.compile(r"~~(?=\S)(.+?)(?<=\S)~~", re.S), r"<s>\1</s>"),
    (re.compile(r"(?<![\w*])\*(?=[^\s*])(.+?)(?<=[^\s*])\*(?![\w*])", re.S), r"<i>\1</i>"),
    (re.compile(r"(?<![\w_])_(?=[^\s_])(.+?)(?<=[^\s_])_(?![\w_])", re.S), r"<i>\1</i>"),
)
TAG = re.compile(r"<[^>]+>")
TAG_NAME = re.compile(r"<(/?)([a-z]+)[^>]*>")
SLOT = re.compile("\x00(\\d+)\x00")


def esc(text: str) -> str:
    return html.escape(text, quote=False)


def nested(markup: str) -> bool:
    """Tags close in the order they opened: Telegram refuses a message where they cross."""
    stack = []
    for m in TAG_NAME.finditer(markup):
        if not m.group(1):
            stack.append(m.group(2))
        elif not stack or stack.pop() != m.group(2):
            return False
    return not stack


def visible(markup: str) -> int:
    return len(html.unescape(TAG.sub("", markup)))


def inline(text: str) -> str:
    """One line or paragraph: code and links are kept aside first, so that their stars and underscores stay."""
    kept: list[str] = []

    def keep(markup: str) -> str:
        kept.append(markup)
        return f"\x00{len(kept) - 1}\x00"

    def styled(text: str) -> str:
        text = plain_text = esc(text)
        for pattern, repl in INLINE:
            text = pattern.sub(repl, text)
        return text if nested(text) else plain_text   # stars that pair up across each other: none of them, then

    text = ESCAPED.sub(lambda m: keep(esc(m.group(1))), text.replace("\x00", ""))
    text = CODE.sub(lambda m: keep(f"<code>{esc(m.group(2).strip() or m.group(2))}</code>"), text)
    text = LINK.sub(lambda m: keep(f'<a href="{html.escape(m.group(2).strip(), quote=True)}">{styled(m.group(1))}</a>'), text)
    text = URL.sub(lambda m: keep(esc(m.group(0))), text)
    text = styled(text)
    while SLOT.search(text):           # a link's text may hold a slot of its own: code or an escaped character
        text = SLOT.sub(lambda m: kept[int(m.group(1))], text)
    return text


def plain(text: str) -> str:
    """The cell as it reads, for widths and monospace: no stars, backticks or link syntax."""
    text = ESCAPED.sub(r"\1", text)
    text = CODE.sub(lambda m: m.group(2), text)
    text = LINK.sub(r"\1", text)
    for pattern, _ in INLINE:
        text = pattern.sub(r"\1", text)
    return text.strip()


def cells(line: str) -> list[str]:
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|") and not line.endswith("\\|"):
        line = line[:-1]
    return [c.strip() for c in re.split(r"(?<!\\)\|", line)]


def unbold(text: str) -> str:
    text = text.strip()
    for mark in ("**", "__"):
        if text.startswith(mark) and text.endswith(mark) and len(text) > 2 * len(mark):
            return text[len(mark):-len(mark)]
    return text


def table(header: list[str], rows: list[list[str]], quoted: bool) -> list[tuple[str, str]]:
    """Units of a table: one monospace block, or a line per row, or a card per row."""
    n = max([len(header)] + [len(r) for r in rows])
    header = header + [""] * (n - len(header))
    rows = [r + [""] * (n - len(r)) for r in rows]
    flat = [[plain(c) for c in r] for r in [header, *rows]]
    widths = [max(len(r[k]) for r in flat) for k in range(n)]
    source = "\n".join(" | ".join(r) for r in flat)
    if not rows:
        return [("<b>" + esc(" · ".join(flat[0])) + "</b>", " · ".join(flat[0]))]
    if not quoted and sum(widths) + 2 * (n - 1) <= PRE_WIDTH:
        def line(r: list[str]) -> str:
            return "  ".join(c.rjust(w) if re.fullmatch(r"[-+]?[\d\s.,%]+", c) else c.ljust(w)
                             for c, w in zip(r, widths)).rstrip()
        body = [line(flat[0]), "─" * (sum(widths) + 2 * (n - 1)), *(line(r) for r in flat[1:])]
        return [(f"<pre>{esc(chr(10).join(body))}</pre>", source)]
    if n > 1 and all(len(c) <= SHORT_CELL for r in flat[1:] for c in r[1:]):
        units = [("<b>" + esc(" · ".join(h for h in flat[0])) + "</b>", " · ".join(flat[0]))]
        for raw, text in zip(rows, flat[1:]):
            units.append((" · ".join(inline(c) if c else "—" for c in raw), " · ".join(text)))
        return units
    units = []
    for i, (raw, text) in enumerate(zip(rows, flat[1:])):
        title = inline(unbold(raw[0])) or "—"
        if header[0] and len(text[0]) <= 4:
            title = f"{inline(unbold(header[0]))} {title}"
        lines = [f"<b>{title}</b>"]
        lines += [(f"{inline(h)}: " if flat[0][k] else "") + inline(c)
                  for k, (h, c) in enumerate(zip(header, raw)) if k and c]
        if i:
            units.append(("", ""))
        units.append(("\n".join(lines), "\n".join(
            [text[0]] + [(f"{flat[0][k]}: " if flat[0][k] else "") + c for k, c in enumerate(text) if k and c])))
    return units


def units(text: str, quoted: bool = False) -> list[tuple[str, str]]:
    """The text as (html, plain) pieces, one per line or block. `quoted`: it goes inside a blockquote, where a
    monospace block may not go."""
    lines = text.replace("\r\n", "\n").split("\n")
    out: list[tuple[str, str]] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if m := FENCE.match(line):
            mark, lang = m.group(1), m.group(2)
            j = i + 1
            while j < len(lines) and not lines[j].strip().startswith(mark[0] * len(mark)):
                j += 1
            body = lines[i + 1:j]
            source = "\n".join(lines[i:j + 1])
            i = j + 1
            if quoted:
                out += [(f"<code>{esc(b)}</code>" if b.strip() else "", b) for b in body]
            else:
                out.append(("<pre>" + (f'<code class="language-{esc(lang)}">' if lang else "") + esc("\n".join(body))
                            + ("</code>" if lang else "") + "</pre>", source))
            continue
        if ("|" in line and i + 1 < len(lines) and TABLE_SEP.match(lines[i + 1])
                and "-" in lines[i + 1] and "|" in lines[i + 1]):
            header = cells(line)
            rows = []
            j = i + 2
            while j < len(lines) and "|" in lines[j] and lines[j].strip():
                rows.append(cells(lines[j]))
                j += 1
            out += table(header, rows, quoted)
            i = j
            continue
        if not quoted and QUOTE.match(line):
            group = []
            while i < len(lines) and (m := QUOTE.match(lines[i])):
                group.append(m.group(1))
                i += 1
            out.append(("<blockquote>" + "\n".join(inline(g) for g in group) + "</blockquote>", "\n".join(group)))
            continue
        i += 1
        if m := HEADING.match(line):
            out.append((f"<b>{inline(unbold(m.group(2)))}</b>", m.group(2)))
        elif RULE.match(line):
            out.append(("──────────", "──────────"))
        elif m := BULLET.match(line):
            level = min(len(m.group(1).expandtabs(4)) // 2, 3)
            box = {"[ ]": "☐ ", "[x]": "☑ ", "[X]": "☑ "}.get((m.group(2) or "").strip(), "")
            lead = "   " * level + ("•" if level == 0 else "◦") + " " + box
            out.append((lead + inline(m.group(3)), lead + plain(m.group(3))))
        elif m := NUMBERED.match(line):
            lead = "   " * min(len(m.group(1).expandtabs(4)) // 2, 3) + m.group(2) + " "
            out.append((lead + inline(m.group(3)), lead + plain(m.group(3))))
        else:
            out.append((inline(line), line))
    return out


def split(unit: tuple[str, str], limit: int) -> list[tuple[str, str]]:
    """A piece too long for one message: a code block by its lines, anything else by words."""
    markup, source = unit
    if markup.startswith("<pre>"):
        lang = re.match(r'<pre>(<code class="[^"]*">)?', markup).group(1) or ""
        body = html.unescape(TAG.sub("", markup))
        out, block = [], []
        for line in body.split("\n"):
            while len(line) > limit:
                out.append(line[:limit])
                line = line[limit:]
            if sum(len(x) + 1 for x in block) + len(line) > limit:
                out.append("\n".join(block))
                block = []
            block.append(line)
        out.append("\n".join(block))
        close = "</code>" if lang else ""
        return [(f"<pre>{lang}{esc(b)}{close}</pre>", b) for b in out if b]
    words, out, piece = source.split(" "), [], ""
    for word in words:
        while len(word) > limit:
            out.append(word[:limit])
            word = word[limit:]
        if piece and len(piece) + 1 + len(word) > limit:
            out.append(piece)
            piece = word
        else:
            piece = f"{piece} {word}" if piece else word
    out.append(piece)
    return [(inline(p), p) for p in out if p]


def to_parts(text: str, limit: int = LIMIT, quoted: bool = False) -> list[tuple[str, str]]:
    """Messages of (html, plain), none longer than `limit` visible characters. `quoted`: see units()."""
    pieces: list[tuple[str, str]] = []
    for unit in units(text, quoted):
        pieces += split(unit, limit) if visible(unit[0]) > limit else [unit]
    parts: list[tuple[str, str]] = []
    markup, source, size, blanks = [], [], 0, 0
    for piece_html, piece_plain in pieces:
        if not piece_plain.strip():
            blanks += 1
            if blanks > 1 or not markup:   # no stacks of empty lines, none at the start of a message
                continue
        else:
            blanks = 0
        width = visible(piece_html) + 1
        if markup and size + width > limit:
            parts.append(("\n".join(markup).strip(), "\n".join(source).strip()))
            markup, source, size = [], [], 0
            if not piece_plain.strip():
                continue
        markup.append(piece_html)
        source.append(piece_plain)
        size += width
    if markup:
        parts.append(("\n".join(markup).strip(), "\n".join(source).strip()))
    return [p for p in parts if p[1]] or [(esc(text.strip() or "(пусто)"), text.strip() or "(пусто)")]


def to_html(text: str, quoted: bool = False) -> str:
    """The whole text as one piece of HTML (the caller has made sure it fits)."""
    return "\n".join(markup for markup, _ in units(text, quoted)).strip()
