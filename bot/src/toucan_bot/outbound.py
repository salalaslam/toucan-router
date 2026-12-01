"""Prepare what a bot message carries beyond plain text: tags and an inline image.

Tags: `@[ENTRA_ID]` in the text becomes `<at>Display Name</at>` plus a mention entity, for
people in the chat's stored roster only. Plain "@Full Name", or "@First" when one member has
that first name, is tagged the same way: Teams shows typed "@Name" text as text and notifies
nobody.

Images: Teams shows a base64 data URI attachment inline in personal and group chats. It accepts
static PNG, JPEG and GIF up to 1024x1024 and does not play animations, so the image is
downscaled, re-encoded and size-capped here, before anything is sent.
"""

from __future__ import annotations

import base64
import html
import io
import re
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError

MAX_SIDE = 1024
# Raw bytes; base64 adds a third. Kept under the largest data URI Teams has accepted.
MAX_BYTES = 700_000
MAX_INPUT_BYTES = 30_000_000
MAX_INPUT_PIXELS = 50_000_000


TAG = re.compile(r'@\[([^\[\]]*)\]')
GUID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}')


class TagError(ValueError):
    """A tag cannot be turned into a Teams mention in this chat."""


@dataclass(frozen=True)
class Mention:
    member_id: str
    aad_id: str
    name: str

    @property
    def text(self) -> str:
        return f"<at>{html.escape(self.name, quote=False)}</at>"


def render(text: str, mentions: list[Mention] = ()) -> str:
    """Render Markdown locally so Teams cannot turn soft breaks into backslashes."""
    from markdown_it import MarkdownIt
    from uuid import uuid4

    # Mention markup must survive escaping and Markdown in display names unchanged.
    replacements = {}
    for mention in mentions:
        marker = uuid4().hex
        while marker in text:
            marker = uuid4().hex
        text = text.replace(mention.text, marker)
        replacements[marker] = mention.text
    rendered = MarkdownIt('commonmark', {'breaks': True, 'html': False, 'linkify': True}).enable('linkify').render(text)
    for marker, mention in replacements.items():
        rendered = rendered.replace(marker, mention)
    # Use explicit HTML breaks throughout the activity. Keep code-block
    # whitespace as entities and omit HTML layout whitespace.
    rendered = re.sub(r"<pre>.*?</pre>", lambda m: m[0].replace("\n", "&#10;"), rendered, flags=re.S)
    return rendered.replace("\n", "")


def tags(text: str, members) -> tuple[str, list[Mention]]:
    """Replace each `@[ENTRA_ID]` with a mention of that chat member.

    `members` holds roster rows with `id` (Teams user ID), `aad_id` and `name`. Any tag that
    is not a member's Entra ID refuses the whole message, so nothing goes out half-tagged.
    """
    roster = {(m['aad_id'] or '').lower(): m for m in members if m['aad_id']}
    found: dict[str, Mention] = {}
    text = _plain_names(text, roster.values())

    def swap(match):
        aad = match.group(1).strip().lower()
        if not GUID.fullmatch(aad):
            raise TagError(f"tag @[{match.group(1)}] is not an Entra object ID")
        member = roster.get(aad)
        if member is None or not member['name']:
            raise TagError(f"{aad} is not in this chat's member list; it may have joined after the last roster refresh")
        mention = found.setdefault(aad, Mention(member['id'], aad, member['name']))
        return mention.text

    return TAG.sub(swap, text), list(found.values())


def _norm(name: str) -> str:
    return ' '.join(name.split()).casefold()


def _plain_names(text: str, members) -> str:
    """Turn "@Full Name" (or "@First" when only one member has that first name) into `@[ENTRA_ID]`."""
    by_name, firsts = {}, {}
    for m in members:
        if m['name'] and m['name'].strip():
            by_name[_norm(m['name'])] = m['aad_id']
            firsts.setdefault(_norm(m['name']).split()[0], []).append(m['aad_id'])
    for first, ids in firsts.items():
        if len(set(ids)) == 1:
            by_name.setdefault(first, ids[0])
    if not by_name:
        return text
    alternatives = sorted((r'\s+'.join(map(re.escape, n.split())) for n in by_name), key=len, reverse=True)
    pattern = re.compile(r'(?<![\w@\[<])@(' + '|'.join(alternatives) + r')(?![\w-])', re.IGNORECASE)
    return pattern.sub(lambda match: f'@[{by_name[_norm(match.group(1))]}]', text)


class ImageError(ValueError):
    """The file cannot be sent as an inline Teams image."""


@dataclass(frozen=True)
class Prepared:
    name: str
    content_type: str
    data: bytes
    width: int
    height: int

    def data_uri(self) -> str:
        return f"data:{self.content_type};base64,{base64.b64encode(self.data).decode('ascii')}"


def prepare(path, *, max_side: int = MAX_SIDE, max_bytes: int = MAX_BYTES) -> Prepared:
    path = Path(path)
    if not path.is_file():
        raise ImageError("image file does not exist")
    if path.stat().st_size > MAX_INPUT_BYTES:
        raise ImageError("image file is too large to read")
    try:
        with Image.open(path) as img:
            if img.width * img.height > MAX_INPUT_PIXELS:
                raise ImageError("image has too many pixels")
            if getattr(img, "is_animated", False) and getattr(img, "n_frames", 1) > 1:
                raise ImageError("animated images do not play in Teams; send a still image")
            img.load()
            img = ImageOps.exif_transpose(img)
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as error:
        raise ImageError("file is not a readable image") from error
    img.thumbnail((max_side, max_side), Image.LANCZOS)
    alpha = img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info)
    stem = path.stem or "image"
    png = _encode_png(img.convert("RGBA" if alpha else "RGB"))
    if len(png) <= max_bytes:
        return Prepared(stem + ".png", "image/png", png, img.width, img.height)
    # Too big as PNG (usually a photo): JPEG on white, lowering quality, then size.
    flat = img.convert("RGBA")
    background = Image.new("RGB", flat.size, "white")
    background.paste(flat, mask=flat.getchannel("A"))
    while True:
        for quality in (85, 75, 65, 55):
            data = _encode_jpeg(background, quality)
            if len(data) <= max_bytes:
                return Prepared(stem + ".jpg", "image/jpeg", data, background.width, background.height)
        if min(background.size) <= 64:
            raise ImageError("image cannot be made small enough for Teams")
        background = background.resize((max(1, background.width * 3 // 4), max(1, background.height * 3 // 4)), Image.LANCZOS)


def _encode_png(img) -> bytes:
    out = io.BytesIO()
    img.save(out, "PNG", optimize=True)
    return out.getvalue()


def _encode_jpeg(img, quality) -> bytes:
    out = io.BytesIO()
    img.save(out, "JPEG", quality=quality, optimize=True, progressive=True)
    return out.getvalue()
