"""Converts the wikitext of quest walkthroughs into structured blocks.

A walkthrough is a list of blocks, stored as JSON. Every block has a `type`:

- `heading`: `level`, `spans`
- `paragraph`: `spans`
- `list_item`: `depth`, `ordered`, `spans`
- `table`: `caption`, `rows`, where a row is a list of cells with `header` and `blocks`
- `transcript`: `lines`, a list of spans per line
- `message`: `style`, `spans`
- `callout`: `style`, `title`, `blocks`
- `fight_tip`: `action`, `element`, `spans`
- `articles`: `caption`, `items`, each with a `link` and an optional `amount`
- `map`: `x`, `y`, `z`, `zoom`, `markers`
- `image` and `video`: `file`, `caption`
- `divider`

Text is stored as spans: a `text` and, only when they apply, `bold`, `italic`, `link`, `url`, `map`, `icon`, `image`
and `color`. A `link` has the `title` of an article and, if it is in the database, its `type` and `id`.
"""
from __future__ import annotations

import re
from collections import Counter
from typing import Any, TYPE_CHECKING

import mwparserfromhell
from mwparserfromhell.nodes import (
    Argument,
    Comment,
    ExternalLink,
    Heading,
    HTMLEntity,
    Tag,
    Template,
    Text,
    Wikilink,
)

from tibiawikisql.utils import convert_tibiawiki_position

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

Block = dict[str, Any]
Span = dict[str, Any]

NEWS_URL = "https://www.tibia.com/news/?subtopic=newsarchive&id="
IMAGE_EXTENSIONS = (".png", ".gif", ".jpg", ".jpeg", ".bmp", ".svg", ".webp")

file_pattern = re.compile(r"^\s*(?:file|image)\s*:\s*", re.IGNORECASE)
skipped_link_pattern = re.compile(r"^\s*(?:category|[a-z]{2}(?:-[a-z]{2})?)\s*:", re.IGNORECASE)
image_option_pattern = re.compile(
    r"^(?:thumb|thumbnail|frame|framed|frameless|border|left|right|center|centre|none|upright.*|baseline|middle|top"
    r"|bottom|text-top|text-bottom|sub|super|\d*(?:x\d+)?\s*px|(?:link|alt|class|page|lang)\s*=.*)$",
    re.IGNORECASE | re.DOTALL,
)
mapper_pattern = re.compile(r"/Mapper\?coords=([\d.]+)-([\d.]+)-(\d+)(?:-(\d+))?", re.IGNORECASE)
division_pattern = re.compile(r"#expr:\s*(\d+)\s*/\s*(\d+)\s*round\s*0")
magic_word_pattern = re.compile(r"__[A-Z]+__")
leftover_markup_pattern = re.compile(r"'{2,}")
direction_mark_pattern = re.compile("[\u200e\u200f\u202a-\u202e]")
link_trail_pattern = re.compile(r"[a-z]+")
center_pattern = re.compile(r"</?center\s*>", re.IGNORECASE)
break_pattern = re.compile(r"<\s*/?\s*br\s*/?\s*>", re.IGNORECASE)
bold_pattern = re.compile(r"(?<!')'{3}(?!')")
line_end_pattern = re.compile(r"(?:\s|\}\}|</?[a-z][^<>]*>)*$", re.IGNORECASE)


def repair_wikitext(content: str) -> str:
    """Fix common mistakes that MediaWiki tolerates, but that break the parsing of everything after them.

    Args:
        content: The wikitext to fix.

    Returns:
        The wikitext with normalized line breaks, no centering, and bold text closed at the end of every line.

    """
    content = center_pattern.sub("\n", break_pattern.sub("<br />", content))
    lines = []
    for line in content.split("\n"):
        if len(bold_pattern.findall(line)) % 2 and "'" * 4 not in line:
            end = line_end_pattern.search(line).start()
            text = line[:end]
            lines.append((text[:-3] if text.endswith("'" * 3) else text + "'" * 3) + line[end:])
        else:
            lines.append(line)
    return "\n".join(lines)


def normalize_title(title: str) -> str:
    """Normalize a title the way MediaWiki does, without its section anchor."""
    title = direction_mark_pattern.sub("", title.partition("#")[0].replace("_", " "))
    title = " ".join(title.split()).lstrip(":").strip()
    return title[:1].upper() + title[1:]


def normalize_file_name(name: str) -> str:
    """Get the normalized name of a file, without its namespace."""
    return normalize_title(file_pattern.sub("", name))


def iter_nodes(value: Any, key: str) -> Iterator[Any]:
    """Iterate over all the values stored under a key, at any depth."""
    if isinstance(value, dict):
        for name, child in value.items():
            if name == key:
                yield child
            else:
                yield from iter_nodes(child, key)
    elif isinstance(value, list):
        for child in value:
            yield from iter_nodes(child, key)


def iter_links(blocks: list[Block]) -> Iterator[dict[str, Any]]:
    """Iterate over all the article links in a list of blocks."""
    return iter_nodes(blocks, "link")


def iter_files(blocks: list[Block]) -> Iterator[str]:
    """Iterate over the names of all the files in a list of blocks."""
    yield from iter_nodes(blocks, "file")
    yield from iter_nodes(blocks, "image")


def _params(template: Template) -> dict[str, str]:
    return {str(param.name).strip(): str(param.value).strip() for param in template.params}


def _positional(params: dict[str, str]) -> list[str]:
    return [params[key] for key in sorted((k for k in params if k.isdecimal()), key=int)]


def _template_name(template: Template) -> str:
    name = str(template.name).strip().replace("_", " ").lower()
    return name.removeprefix("template:")


def _parse_int(value: str | None) -> int | None:
    return int(value) if value and value.strip().isdecimal() else None


def _position(x: str, y: str, z: str, zoom: str | None = None) -> dict[str, Any]:
    return {
        "x": convert_tibiawiki_position(x),
        "y": convert_tibiawiki_position(y),
        "z": _parse_int(z),
        "zoom": _parse_int(zoom),
    }


def _link_span(title: str, text: str | None = None) -> Span:
    title = normalize_title(title)
    return {"text": title if text is None else text, "link": {"title": title}}


def _split_lines(spans: list[Span]) -> list[list[Span]]:
    lines: list[list[Span]] = [[]]
    for span in spans:
        for i, text in enumerate(span["text"].split("\n")):
            if i:
                lines.append([])
            if text or (len(span) > 1 and "\n" not in span["text"]):
                lines[-1].append({**span, "text": text})
    return [line for line in map(_trim, lines) if line]


def _trim(spans: list[Span]) -> list[Span]:
    """Merge equally styled spans and remove the whitespace around the text."""
    merged: list[Span] = []
    for span in spans:
        if merged and span.keys() == {"text"} | (merged[-1].keys() - {"text"}) and not span.keys() & {"icon", "image"} \
                and all(span[key] == merged[-1][key] for key in span if key != "text"):
            merged[-1]["text"] += span["text"]
        else:
            merged.append(dict(span))
    for span in merged:
        span["text"] = re.sub(r"[ \t]+", " ", span["text"])
    if merged:
        merged[0]["text"] = merged[0]["text"].lstrip()
        merged[-1]["text"] = merged[-1]["text"].rstrip()
    return [span for span in merged if span["text"] or span.keys() & {"icon", "image", "color"}]


class WalkthroughParser:
    """Converts wikitext into blocks.

    Attributes:
        unsupported: How many times every template without explicit support was found.
    """

    def __init__(self) -> None:
        """Create an instance of the class."""
        self.unsupported: Counter[str] = Counter()

    def parse(self, content: str) -> list[Block]:
        """Convert wikitext into a list of blocks.

        Args:
            content: The wikitext to convert.

        Returns:
            The blocks, in the order they are displayed.

        """
        return _Converter(self).convert(repair_wikitext(content))


class _Converter:
    """Holds the state of the conversion of a single piece of wikitext."""

    def __init__(self, parser: WalkthroughParser) -> None:
        self.parser = parser
        self.blocks: list[Block] = []
        self.spans: list[Span] = []
        self.line: Block | None = None
        self.after_break = False

    # region Text

    def convert(self, content: str) -> list[Block]:
        self.visit(content, {})
        self.flush()
        return self.blocks

    def nested(self, content: str) -> list[Block]:
        return _Converter(self.parser).convert(content)

    def inline(self, content: str) -> list[Span]:
        """Convert wikitext into spans, keeping only the text of any block inside it."""
        spans: list[Span] = []
        for block in self.nested(content):
            block_spans = block.get("spans") or block.get("caption") or []
            if block["type"] in ("image", "video"):
                block_spans = [{"text": "", "image": block["file"]}, *block_spans]
            elif block["type"] == "transcript":
                block_spans = [span for line in block["lines"] for span in [*line, {"text": "\n"}]]
            if spans and block_spans:
                spans.append({"text": "\n"})
            spans.extend(block_spans)
        return spans

    def flush(self) -> None:
        """Finish the current paragraph or list item."""
        line, spans = self.line, _trim(self.spans)
        self.line, self.spans, self.after_break = None, [], False
        while spans and not spans[-1].keys() - {"text"} and not spans[-1]["text"].strip():
            spans.pop()
        if not spans:
            return
        if line:
            self.blocks.append({**line, "spans": spans})
        elif all("image" in span and not span["text"] and "link" not in span for span in spans):
            self.blocks.extend({"type": "image", "file": span["image"], "caption": []} for span in spans)
        else:
            self.blocks.append({"type": "paragraph", "spans": spans})

    def add_block(self, block: Block) -> None:
        self.flush()
        self.blocks.append(block)

    def add_span(self, span: Span, style: Span) -> None:
        self.after_break = False
        self.spans.append({**span, **style})

    def add_text(self, text: str, style: Span) -> None:
        text = leftover_markup_pattern.sub("", magic_word_pattern.sub("", text))
        if self.after_break:
            text = text.lstrip(" \n") if text.strip() else ""
        if not text:
            return
        if self.spans and "link" in self.spans[-1] and self.spans[-1]["text"]:
            trail = link_trail_pattern.match(text)
            if trail:
                self.spans[-1]["text"] += trail.group()
                text = text[trail.end():]
        if self.line:
            text, newline, rest = text.partition("\n")
        else:
            text, newline, rest = re.match(r"(.*?)(?:(\n[ \t]*\n)(.*))?$", text, re.DOTALL).groups()
            text = text.replace("\n", " ")
        if text:
            self.add_span({"text": text}, style)
        if newline:
            self.flush()
            self.add_text(rest, style)

    # endregion

    # region Nodes

    def visit(self, content: Any, style: Span) -> None:
        if isinstance(content, str):
            content = mwparserfromhell.parse(content.replace("{{!}}", "|"))
        for node in content.nodes:
            self.visit_node(node, style)

    def visit_node(self, node: Any, style: Span) -> None:
        if isinstance(node, Text):
            self.add_text(str(node.value), style)
        elif isinstance(node, HTMLEntity):
            self.add_span({"text": node.normalize().replace("\xa0", " ")}, style)
        elif isinstance(node, Wikilink):
            self.visit_link(node, style)
        elif isinstance(node, ExternalLink):
            self.visit_external_link(node, style)
        elif isinstance(node, Heading):
            self.add_block({"type": "heading", "level": node.level, "spans": self.inline(str(node.title))})
        elif isinstance(node, Tag):
            self.visit_tag(node, style)
        elif isinstance(node, Template):
            self.visit_template(node, style)
        elif not isinstance(node, (Comment, Argument)):
            self.add_text(str(node), style)

    def visit_link(self, node: Wikilink, style: Span) -> None:
        title = str(node.title)
        if file_pattern.match(title):
            self.visit_file(title, str(node.text) if node.text is not None else "", style)
        elif not skipped_link_pattern.match(title):
            text = "".join(span["text"] for span in self.inline(str(node.text))) if node.text is not None else None
            if text is None:
                text = title.strip().lstrip(":")
            if normalize_title(title):
                self.add_span(_link_span(title, text), style)
            else:
                self.add_text(text.lstrip("#"), style)

    def visit_file(self, title: str, options: str, style: Span) -> None:
        file = normalize_file_name(title)
        caption = self.parse_caption(options)
        is_video = not file.lower().endswith(IMAGE_EXTENSIONS)
        if is_video or caption:
            self.add_block({"type": "video" if is_video else "image", "file": file, "caption": caption})
        else:
            self.add_span({"text": "", "image": file}, style)

    def parse_caption(self, options: str) -> list[Span]:
        """Get the caption of a file, which is the last of its options that is not a display setting."""
        captions = [o for o in map(str.strip, self.split_options(options)) if o and not image_option_pattern.match(o)]
        return self.inline(captions[-1]) if captions else []

    @staticmethod
    def split_options(options: str) -> list[str]:
        """Split by pipes, ignoring the ones inside links and templates."""
        parts = [""]
        depth = 0
        for part in re.split(r"(\[\[|\]\]|\{\{|\}\}|\|)", options):
            if part == "|" and depth == 0:
                parts.append("")
                continue
            if part in ("[[", "{{"):
                depth += 1
            elif part in ("]]", "}}"):
                depth -= 1
            parts[-1] += part
        return parts

    def visit_external_link(self, node: ExternalLink, style: Span) -> None:
        url = str(node.url)
        text = "".join(span["text"] for span in self.inline(str(node.title))) if node.title is not None else url
        match = mapper_pattern.search(url)
        target = {"map": _position(*match.groups())} if match else {"url": url}
        self.add_span({"text": text, **target}, style)

    def visit_tag(self, node: Tag, style: Span) -> None:
        name = str(node.tag).strip().lower()
        if name == "br":
            if self.spans:
                self.add_span({"text": "\n"}, {})
                self.after_break = True
        elif name in ("li", "dd", "dt") and node.wiki_markup:
            self.start_list_item(str(node.wiki_markup))
        elif name == "li":
            self.start_list_item("*")
            self.visit(node.contents, style)
            self.flush()
        elif name == "hr":
            self.add_block({"type": "divider"})
        elif name == "table":
            self.visit_table(node)
        elif name == "gallery":
            self.visit_gallery(str(node.contents))
        elif name in ("b", "strong"):
            self.visit(node.contents, {**style, "bold": True})
        elif name in ("i", "em"):
            self.visit(node.contents, {**style, "italic": True})
        elif re.fullmatch(r"h[1-6]", name):
            self.add_block({"type": "heading", "level": int(name[1]), "spans": self.inline(str(node.contents))})
        elif name in ("div", "center", "blockquote", "pre", "ul", "ol", "p"):
            self.flush()
            self.visit(node.contents, style)
            self.flush()
        elif node.contents is not None:
            self.visit(node.contents, style)

    def start_list_item(self, markup: str) -> None:
        if self.line and not _trim(self.spans):
            if markup == ":" and self.line["type"] == "list_item":
                return
            self.line = {**self.line, "depth": self.line["depth"] + 1, "ordered": markup == "#"}
            return
        if markup == ":" and self.spans:
            self.add_text(": ", {})
            return
        self.flush()
        self.line = {"type": "list_item", "depth": 1, "ordered": markup == "#"}

    def visit_table(self, table: Tag) -> None:
        caption: list[Span] = []
        rows: list[list[Block]] = []
        loose: list[Block] = []

        def add_cell(node: Tag, row: list[Block]) -> None:
            content = str(node.contents).strip()
            if content.startswith("+") and not rows and not row:
                caption.extend(self.inline(content[1:]))
            else:
                row.append({"header": str(node.tag).strip().lower() == "th", "blocks": self.nested(content)})

        def add_rows(nodes: list[Any]) -> None:
            for node in nodes:
                if not isinstance(node, Tag):
                    continue
                tag = str(node.tag).strip().lower()
                if tag in ("td", "th"):
                    add_cell(node, loose)
                elif tag == "tr":
                    if loose:
                        rows.append(loose.copy())
                        loose.clear()
                    row: list[Block] = []
                    for cell in node.contents.nodes:
                        if isinstance(cell, Tag) and str(cell.tag).strip().lower() in ("td", "th"):
                            add_cell(cell, row)
                    if row:
                        rows.append(row)
                elif tag in ("tbody", "thead"):
                    add_rows(node.contents.nodes)

        add_rows(table.contents.nodes)
        if loose:
            rows.append(loose)
        if rows:
            self.add_block({"type": "table", "caption": caption, "rows": rows})

    def visit_gallery(self, content: str) -> None:
        self.flush()
        for line in content.splitlines():
            name, _, options = line.partition("|")
            if not name.strip():
                continue
            file = normalize_file_name(name)
            self.blocks.append({
                "type": "image" if file.lower().endswith(IMAGE_EXTENSIONS) else "video",
                "file": file,
                "caption": self.parse_caption(options),
            })

    # endregion

    # region Templates

    def visit_template(self, node: Template, style: Span) -> None:
        name = _template_name(node)
        if name in IGNORED_TEMPLATES:
            return
        params = _params(node)
        if name in ("kw", "key press"):
            self.visit(params.get("1", ""), {**style, "bold": True})
        elif name in INLINE_TEMPLATES:
            for span in INLINE_TEMPLATES[name](params):
                self.add_span(span, style)
        elif name in BLOCK_TEMPLATES:
            BLOCK_TEMPLATES[name](self, params)
        elif name.startswith(":"):
            self.add_block({"type": "paragraph", "spans": [_link_span(name_with_case(node))]})
        elif name.startswith("#lsth:"):
            self.add_block({"type": "paragraph", "spans": [_link_span(name_with_case(node).partition(":")[2])]})
        elif division_pattern.search(name):
            dividend, divisor = map(int, division_pattern.search(name).groups())
            self.add_span({"text": f"{round(dividend / divisor):,}"}, style)
        else:
            self.parser.unsupported[name] += 1
            for value in params.values():
                self.visit(value, style)
                self.add_text(" ", style)

    def add_transcript(self, params: dict[str, str]) -> None:
        lines = [line for value in _positional(params) for line in _split_lines(self.transcript_spans(value))]
        if lines:
            self.add_block({"type": "transcript", "lines": lines})

    def transcript_spans(self, content: str) -> list[Span]:
        spans: list[Span] = []
        for block in self.nested(content):
            if block["type"] in ("image", "video"):
                spans.append({"text": "", "image": block["file"]})
            spans.extend(block.get("spans") or block.get("caption") or [])
            for line in block.get("lines", ()):
                spans.extend([*line, {"text": "\n"}])
            spans.append({"text": "\n"})
        return spans

    def add_message(self, style: str, *contents: str) -> None:
        for content in contents:
            spans = self.inline(content) or [{"text": content}]
            self.add_block({"type": "message", "style": style, "spans": spans})

    def add_callout(self, style: str, title: str, *contents: str) -> None:
        self.add_block({
            "type": "callout",
            "style": style,
            "title": self.inline(title),
            "blocks": [block for content in contents for block in self.nested(content)],
        })

    def add_contents(self, *contents: str) -> None:
        self.flush()
        for content in contents:
            self.blocks.extend(self.nested(content))

    def add_fight_tip(self, params: dict[str, str]) -> None:
        self.add_block({
            "type": "fight_tip",
            "action": params.get("type", "").lower(),
            "element": params.get("element", ""),
            "spans": self.inline(params.get("text", "")),
        })

    def add_articles(self, caption: str, items: list[tuple[str, str | None]]) -> None:
        self.add_block({
            "type": "articles",
            "caption": self.inline(caption),
            "items": [
                {"link": {"title": normalize_title(title)}} | ({"amount": amount} if amount else {})
                for title, amount in items if title
            ],
        })

    def add_obtained_items(self, params: dict[str, str]) -> None:
        values = _positional(params)
        self.add_articles("", list(zip(values[::2], [*values[1::2], None], strict=False)))

    def add_minimap(self, params: dict[str, str]) -> None:
        markers = []
        for key, value in params.items():
            if not re.fullmatch(r"mark\d+", key):
                continue
            x, y, z, icon, *_ = [*value.split(","), "", "", "", ""]
            if x.strip() and y.strip():
                position = _position(x, y, z)
                markers.append({"x": position["x"], "y": position["y"], "z": position["z"], "icon": icon.strip()})
        position = _position(params.get("x", ""), params.get("y", ""), params.get("z", ""), params.get("zoom"))
        self.add_block({"type": "map", **position, "markers": markers})

    def add_image(self, file: str, caption: str) -> None:
        if file:
            self.add_block({"type": "image", "file": normalize_file_name(file), "caption": self.inline(caption)})

    def add_statistics(self, params: dict[str, str]) -> None:
        rows = [value.rpartition(",")[::2] for value in _positional(params)]
        if params.get("total"):
            rows.append(("Total", params["total"]))
        self.add_block({
            "type": "table",
            "caption": self.inline(params.get("action", "")),
            "rows": [[{"header": False, "blocks": self.nested(cell.strip())} for cell in row] for row in rows],
        })

    def add_see_also(self, params: dict[str, str]) -> None:
        links = [_link_span(title) for title in _positional(params)]
        spans = [{"text": "See also: "}]
        for i, link in enumerate(links):
            spans.extend([{"text": ", "}, link] if i else [link])
        self.add_block({"type": "paragraph", "spans": spans})

    def add_raid_messages(self, params: dict[str, str]) -> None:
        values = _positional(params)
        for time, message in zip(values[::2], values[1::2], strict=False):
            self.add_message("raid", f"{time}: {message}")

    def add_ability(self, params: dict[str, str]) -> None:
        details = ", ".join(filter(None, [params.get("2"), params.get("element")]))
        self.add_contents(f"{params.get('1', '')} ({details})" if details else params.get("1", ""))

    # endregion


def name_with_case(node: Template) -> str:
    """Get the name of a template as written in the article."""
    return str(node.name).strip()


def _mapper_coordinates(params: dict[str, str]) -> list[Span]:
    text = params.get("text") or "here"
    if "1" not in params or "2" not in params:
        return [{"text": text}]
    return [{"text": text, "map": _position(params["1"], params["2"], params.get("3", ""), params.get("4"))}]


def _icon_link(params: dict[str, str]) -> list[Span]:
    title = normalize_title(params.get("1", ""))
    amount = params.get("count") or params.get("2")
    span = {"text": "", "icon": True, "link": {"title": title}}
    return [span, {"text": f" x{amount} "}] if amount and amount.isdecimal() else [span]


def _text(params: dict[str, str]) -> list[Span]:
    return [{"text": params.get("1", "")}]


IGNORED_TEMPLATES = {"clear", "spoiler", "stub", "review", "deprecated", "merge", "anchor"}
"""Templates that only affect the wiki's layout or maintenance."""

INLINE_TEMPLATES: dict[str, Callable[[dict[str, str]], list[Span]]] = {
    "mapper coords": _mapper_coordinates,
    "ilink": _icon_link,
    "item tile": _icon_link,
    "icon": _text,
    "character": _text,
    "yes no": _text,
    "map marker": _text,
    "gp": lambda _: [{"text": "gp"}],
    "color box": lambda p: [{"text": "", "color": p.get("1", "")}],
    "post": lambda p: [{"text": p.get("2", p.get("1", ""))}],
    "officialnewsarchive": lambda p: [{"text": p.get("2", "news"), "url": NEWS_URL + p.get("1", "")}],
    "update": lambda p: [_link_span(f"Updates/{p.get('1', '')}", p.get("1", ""))],
    "spoiler section": lambda p: [_link_span(p.get("1", ""), p.get("2") or p.get("1", ""))],
}

BLOCK_TEMPLATES: dict[str, Callable[[_Converter, dict[str, str]], None]] = {
    "infobox transcript": _Converter.add_transcript,
    "fighttip": _Converter.add_fight_tip,
    "fighttips": lambda c, p: c.add_contents(*_positional(p)),
    "minimap": _Converter.add_minimap,
    "message": lambda c, p: c.add_message(p.get("type", ""), p.get("1", "")),
    "server message": lambda c, p: c.add_message("server", p.get("1", "")),
    "sound": lambda c, p: c.add_message("sound", p.get("1", "")),
    "npc quote": lambda c, p: c.add_message("npc", f"{p.get('NPC', '')}: {p.get('msg', '')}"),
    "mwc messages": lambda c, p: c.add_message("world_change", *filter(None, _positional(p))),
    "raid message": _Converter.add_raid_messages,
    "creaturelist": lambda c, p: c.add_articles(p.get("caption", ""), [(v, None) for v in _positional(p)]),
    "itemlist": lambda c, p: c.add_articles(p.get("caption", ""), [(v, None) for v in _positional(p)]),
    "equips set": lambda c, p: c.add_articles("", [(v, None) for v in p.values()]),
    "item obtained": _Converter.add_obtained_items,
    "seealso": _Converter.add_see_also,
    "mainarticle": _Converter.add_see_also,
    "general statistics": _Converter.add_statistics,
    "ability": _Converter.add_ability,
    "spoiler image": lambda c, p: c.add_image(p.get("1", ""), p.get("2", "")),
    "spoiler image2": lambda c, p: [
        c.add_image(p.get(f"img{i}.src", ""), p.get(f"img{i}.desc", "")) for i in (1, 2)
    ],
    "warning": lambda c, p: c.add_callout("warning", "", *_positional(p)),
    "messagebox": lambda c, p: c.add_callout("notice", p.get("caption", ""), p.get("message", ""), *_positional(p)),
    "description": lambda c, p: c.add_callout("description", "", *_positional(p)),
    "book": lambda c, p: c.add_callout("book", p.get("booktype", ""), p.get("content", "")),
    "show-hide": lambda c, p: c.add_callout("collapsible", p.get("title", ""), p.get("content", "")),
    "additional information": lambda c, p: c.add_callout(
        "collapsible", p.get("name", ""), p.get("text", ""), *_positional(p),
    ),
    "box right": lambda c, p: c.add_contents(p.get("content", "")),
    "legend": lambda c, p: c.add_contents(*_positional(p)),
    "dash": lambda c, p: c.add_contents(*_positional(p)),
}
