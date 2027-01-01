"""
Pinterest pin images (1000x1500) and feed.xml upkeep.

The feed holds only posts that cite sources (see cites_sources), newest 50.

  python automation/build_feed.py
      Bring feed.xml in line with posts/: drop posts that cite no sources, add
      sourced posts that are missing, give every item its own pin.

  python automation/build_feed.py PI-101=bedroom-temperature-sleep.html ...
      Make queue pins in images/pins/queue/ from each linked post's title.

publish_scheduler.py calls update_feed() after it publishes.
Pin text is only the post's own heading or <title>. Nothing is posted anywhere.
"""
import copy
import html
import io
import re
import sys
import unicodedata
import zlib
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import format_datetime, parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlparse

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
# a post whose title or description says this stays out of the feed
FEED_BLOCKED = re.compile(r"\btested\b|\bexpert|\bwe test|\breviewed\b|\bproven\b", re.I)
# health authorities and research indexes; makers, shops and media sites do not count
SOURCE_DOMAINS = (
    "gov", "edu", "ac.uk", "nhs.uk", "nhs.scot", "who.int", "europepmc.org", "doi.org",
    "cochranelibrary.com", "aasm.org", "acog.org", "acpjournals.org", "healthychildren.org",
    "mayoclinic.org", "clevelandclinic.org", "arthritis.org", "arthritis.ca",
    "arthritis-uk.org", "orthoinfo.org", "cancer.org", "bonehealthandosteoporosis.org",
    "eczema.org.uk", "theros.org.uk", "mskcc.org", "aao.org", "poison.org",
)
# a "Sources" or "References" heading or bold label, followed by its list
SOURCE_LIST = re.compile(
    r"<(h[2-4]|strong)\b[^>]*>\s*(?:[^<]{0,6}\s)?"
    r"(?:sources(?:\s*(?:&amp;|&|and)\s*further reading)?|references)\s*:?\s*</\1>\s*"
    r"(?:</p>\s*)?(?:<p\b[^>]*>[^<]*</p>\s*)?<(ul|ol)\b.*?</\2>",
    re.S | re.I,
)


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


# ── Sources ───────────────────────────────────────────────────────────────────
SECTION_PATHS = {"", "pmc", "niosh", "travel", "indoor-air-quality-iaq"}


def _is_source(url):
    """A specific page on a source domain, not its home page or a search."""
    parts = urlparse(url)
    host = (parts.hostname or "").lower()
    if not any(host == d or host.endswith("." + d) for d in SOURCE_DOMAINS):
        return False
    return re.sub(r"/index\.html?$", "", parts.path.strip("/").lower()) not in SECTION_PATHS and not re.search(r"(^|&)(term|q|query)=", parts.query)


def cites_sources(page):
    """True if the page's Sources / References list links to at least one source."""
    return any(
        _is_source(html.unescape(url))
        for block in SOURCE_LIST.finditer(page)
        for url in re.findall(r"href=[\"'](https?://[^\"']+)", block.group(0))
    )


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


def _description(page):
    m = re.search(r"<meta\s+name=[\"']description[\"']\s+content=([\"'])(.*?)\1", page, re.S | re.I)
    return _clean(m.group(2)) if m else ""


def _new_item(filename, pin, page, when):
    url = f"{BASE_URL}/posts/{filename}"
    item = ET.Element("item")
    ET.SubElement(item, "title").text = page_heading(page) or page_title(page)
    ET.SubElement(item, "link").text = url
    ET.SubElement(item, "description").text = _description(page)
    ET.SubElement(item, "pubDate").text = format_datetime(when)
    ET.SubElement(item, "guid", isPermaLink="true").text = url
    ET.SubElement(item, "enclosure", _enclosure_attributes(pin))
    return item


def _feed_page(filename, root):
    """Return the post's HTML if it belongs in the feed, otherwise None."""
    page = (root / "posts" / filename).read_text(encoding="utf-8")
    if re.search(r"<meta[^>]+content=[\"'][^\"']*noindex", page, re.I):
        return None
    return page if cites_sources(page) else None


def _published(page, fallback):
    m = re.search(r'"datePublished"\s*:\s*"(\d{4}-\d{2}-\d{2})', page)
    if not m:
        return fallback
    return datetime.fromisoformat(m.group(1)).replace(tzinfo=timezone.utc)


def _snapshot(items):
    return [[(child.tag, child.text, child.attrib) for child in item] for item in items]


def update_feed(new_files=(), root=PROJECT_ROOT):
    """Keep the newest 50 posts that cite sources, each with its own pin.

    Items already in the feed keep their date and guid while their post still
    qualifies; title and description follow the page. Posts named in new_files
    are dated now; other missing posts are added with their datePublished. A pin
    image that already exists is not redrawn.
    """
    feed_path = root / "feed.xml"
    ET.register_namespace("atom", ATOM)
    tree = ET.parse(feed_path)
    channel = tree.getroot().find("channel")
    old = channel.findall("item")
    existing = {item.findtext("link").rsplit("/", 1)[1]: item for item in old}
    now = datetime.now(timezone.utc)

    candidates = []
    for path in (root / "posts").glob("*.html"):
        filename = path.name
        try:
            page = _feed_page(filename, root)
            if page is None:
                continue
            item = existing.get(filename)
            if item is not None:
                when = parsedate_to_datetime(item.findtext("pubDate"))
            else:
                when = now if filename in new_files else _published(page, now)
            candidates.append((when, filename, page, item))
        except Exception as e:
            print(f"  WARN: {filename} left out of feed.xml: {e}")
    candidates.sort(key=lambda c: (c[0], c[1]), reverse=True)

    before = _snapshot(old)
    items = []
    for when, filename, page, item in candidates:
        if len(items) == FEED_LIMIT:
            break
        title, description = page_heading(page) or page_title(page), _description(page)
        if FEED_BLOCKED.search(f"{title} {description}"):
            print(f"  {filename} left out of feed.xml: claim wording in title or description.")
            continue
        try:
            pin = ensure_pin(filename, root)
            if item is None:
                item = _new_item(filename, pin, page, when)
            else:
                # a copy, so that the comparison with the old items stays honest
                item = copy.deepcopy(item)
                item.find("title").text = title
                item.find("description").text = description
                item.find("enclosure").attrib.update(_enclosure_attributes(pin))
        except Exception as e:
            print(f"  WARN: {filename} left out of feed.xml: {e}")
            continue
        items.append(item)

    if _snapshot(items) == before:
        print("  feed.xml unchanged.")
        return

    for item in old:
        channel.remove(item)
    channel.extend(items)
    channel.find("lastBuildDate").text = format_datetime(now)
    ET.indent(tree)
    buffer = io.BytesIO()
    tree.write(buffer, encoding="utf-8", xml_declaration=True)
    feed_path.write_bytes(buffer.getvalue() + b"\n")
    print(f"  feed.xml updated ({len(items)} items).")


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
