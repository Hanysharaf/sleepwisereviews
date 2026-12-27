"""
Pinterest pin images (1000x1500) and feed.xml upkeep.

  python automation/build_feed.py
      Make any missing pin for the posts in feed.xml and point each item's
      enclosure at its own pin.

  python automation/build_feed.py PI-101=bedroom-temperature-sleep.html ...
      Make queue pins in images/pins/queue/ from each linked post's title.

publish_scheduler.py calls update_feed() after it publishes.
Pin text is only the post's own heading or <title>. Nothing is posted anywhere.
"""
import html
import io
import re
import sys
import unicodedata
import zlib
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).parent.parent
BASE_URL = "https://sleepwisereviews.com"
FEED_LIMIT = 50
ATOM = "http://www.w3.org/2005/Atom"

SIZE = (1000, 1500)
# (background, panel) - all dark, so white and gold text stay readable
PALETTES = [
    ("#0a1628", "#111e33"),
    ("#14102e", "#1f1942"),
    ("#06222a", "#0c3340"),
    ("#241225", "#341b36"),
]
GOLD = "#e3c265"
WHITE = "#ffffff"
SERIF = ["georgiab.ttf", "DejaVuSerif-Bold.ttf", "LiberationSerif-Bold.ttf"]
SANS = ["segoeuib.ttf", "DejaVuSans-Bold.ttf", "LiberationSans-Bold.ttf"]
BLOCKED = re.compile(r"\btested\b|\bexpert|\bwe test", re.I)


# ── Post text ─────────────────────────────────────────────────────────────────
def _clean(text):
    text = html.unescape(re.sub(r"<[^>]+>", "", text))
    text = re.sub(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F]", "", text)
    return re.sub(r"\s+", " ", text).strip()


def _first(pattern, page):
    m = re.search(pattern, page, re.S | re.I)
    return _clean(m.group(1)) if m else ""


def page_heading(page):
    return _first(r"<h1[^>]*>(.*?)</h1>", page)


def page_title(page):
    title = _first(r"<title>(.*?)</title>", page)
    return re.sub(r"\s*[|\-\u2013\u2014]\s*Sleep\s?Wise\s?Reviews\s*$", "", title, flags=re.I)


def pin_title(page):
    """The shorter of the post's own H1 and <title>."""
    options = [t for t in (page_heading(page), page_title(page)) if t and not BLOCKED.search(t)]
    if not options:
        raise ValueError("no usable H1 or <title>")
    return min(options, key=len)


# ── Pin image ─────────────────────────────────────────────────────────────────
def _truetype(names, size):
    from PIL import ImageFont

    for name in names:
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return None


def _font(names, size):
    from PIL import ImageFont

    return _truetype(names, size) or ImageFont.load_default(size)


def _ascii(text):
    """Pillow's built-in font draws accents and dashes as empty boxes."""
    text = text.translate(str.maketrans({
        "\u2013": "-", "\u2014": "-", "\u2018": "'", "\u2019": "'",
        "\u201c": '"', "\u201d": '"', "\u2026": "...",
    }))
    text = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    text.encode("ascii")  # anything left would be a box: fail, so the post is skipped
    return text


def _wrap(draw, text, font, width):
    lines = []
    for word in text.split():
        trial = f"{lines[-1]} {word}" if lines else word
        if lines and draw.textlength(trial, font=font) <= width:
            lines[-1] = trial
        else:
            lines.append(word)
    return lines


def make_pin(title, key, dest):
    from PIL import Image, ImageDraw

    if _truetype(SERIF, 40) is None:
        title = _ascii(title)
    background, panel = PALETTES[zlib.crc32(key.encode()) % len(PALETTES)]
    img = Image.new("RGB", SIZE, background)
    draw = ImageDraw.Draw(img)

    # crescent moon
    draw.ellipse((430, 110, 570, 250), fill=GOLD)
    draw.ellipse((470, 90, 610, 230), fill=background)

    draw.rounded_rectangle((50, 340, 950, 1270), radius=36, fill=panel)

    for size in range(104, 43, -4):
        font = _font(SERIF, size)
        lines = _wrap(draw, title, font, 800)
        step = int(size * 1.28)
        fits_wide = all(draw.textlength(line, font=font) <= 800 for line in lines)
        if fits_wide and step * len(lines) <= 800:
            break

    y = 805 - step * len(lines) // 2
    for line in lines:
        draw.text((500, y + step // 2), line, font=font, fill=WHITE, anchor="mm")
        y += step

    draw.rectangle((420, 1325, 580, 1333), fill=GOLD)
    draw.text((500, 1385), "SleepWise Reviews", font=_font(SANS, 46), fill=WHITE, anchor="mm")
    draw.text((500, 1445), "sleepwisereviews.com", font=_font(SANS, 34), fill=GOLD, anchor="mm")

    buffer = io.BytesIO()
    img.save(buffer, "PNG", optimize=True)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(buffer.getvalue())


def ensure_pin(filename, root):
    """Return the pin path for a post, creating it if it does not exist yet."""
    dest = root / "images" / "pins" / f"{Path(filename).stem}.png"
    if not dest.exists():
        page = (root / "posts" / filename).read_text(encoding="utf-8")
        make_pin(pin_title(page), Path(filename).stem, dest)
    return dest


# ── feed.xml ──────────────────────────────────────────────────────────────────
def _enclosure_attributes(pin):
    return {
        "url": f"{BASE_URL}/images/pins/{pin.name}",
        "length": str(pin.stat().st_size),
        "type": "image/png",
    }


def _new_item(filename, pin, page, when):
    url = f"{BASE_URL}/posts/{filename}"
    item = ET.Element("item")
    ET.SubElement(item, "title").text = page_heading(page) or page_title(page)
    ET.SubElement(item, "link").text = url
    description = re.search(r"<meta\s+name=[\"']description[\"']\s+content=([\"'])(.*?)\1", page, re.S | re.I)
    ET.SubElement(item, "description").text = _clean(description.group(2)) if description else ""
    ET.SubElement(item, "pubDate").text = format_datetime(when)
    ET.SubElement(item, "guid", isPermaLink="true").text = url
    ET.SubElement(item, "enclosure", _enclosure_attributes(pin))
    return item


def update_feed(new_files=(), root=PROJECT_ROOT):
    """Add newly published posts on top, keep 50, give every item its own pin.

    Existing items keep their title, description, date and guid.
    """
    feed_path = root / "feed.xml"
    ET.register_namespace("atom", ATOM)
    tree = ET.parse(feed_path)
    channel = tree.getroot().find("channel")
    before = ET.tostring(tree.getroot())
    known = {item.findtext("link") for item in channel.findall("item")}
    now = datetime.now(timezone.utc)

    for filename in new_files:
        if f"{BASE_URL}/posts/{filename}" in known:
            continue
        try:
            page = (root / "posts" / filename).read_text(encoding="utf-8")
            if re.search(r"<meta[^>]+content=[\"'][^\"']*noindex", page, re.I):
                continue
            item = _new_item(filename, ensure_pin(filename, root), page, now)
        except Exception as e:
            print(f"  WARN: {filename} left out of feed.xml: {e}")
            continue
        first = next(i for i, child in enumerate(channel) if child.tag == "item")
        channel.insert(first, item)
        known.add(f"{BASE_URL}/posts/{filename}")

    for extra in channel.findall("item")[FEED_LIMIT:]:
        channel.remove(extra)

    for item in channel.findall("item"):
        filename = item.findtext("link").rsplit("/", 1)[1]
        try:
            pin = ensure_pin(filename, root)
        except Exception as e:
            print(f"  WARN: no pin for {filename}, item left as it was: {e}")
            continue
        enclosure = item.find("enclosure")
        enclosure.attrib.update(_enclosure_attributes(pin))

    if ET.tostring(tree.getroot()) == before:
        print("  feed.xml unchanged.")
        return

    channel.find("lastBuildDate").text = format_datetime(now)
    ET.indent(tree)
    buffer = io.BytesIO()
    tree.write(buffer, encoding="utf-8", xml_declaration=True)
    feed_path.write_bytes(buffer.getvalue() + b"\n")
    print(f"  feed.xml updated ({len(channel.findall('item'))} items).")


def main(args):
    if not args:
        update_feed()
        return
    for arg in args:
        name, filename = arg.split("=", 1)
        page = (PROJECT_ROOT / "posts" / filename).read_text(encoding="utf-8")
        title = pin_title(page)
        make_pin(title, name, PROJECT_ROOT / "images" / "pins" / "queue" / f"{name}.png")
        print(f"{name}\t{filename}\t{title}")


if __name__ == "__main__":
    main(sys.argv[1:])
