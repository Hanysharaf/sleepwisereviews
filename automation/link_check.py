"""SWR link and SEO check. Reads the repo and reports; only --fix-sitemap-dates writes a file.

Standard library only. Companion to audit_nightly.py, which covers affiliate tags, OG tags and FAQ schema;
this one covers how pages link to each other and what Google reads first.

  python automation/link_check.py                 daily link check (short)
  python automation/link_check.py --full          Monday SEO check (links + titles, sitemap dates, sources)
  python automation/link_check.py --json out.json save every list, not only the counts
  python automation/link_check.py --compare old.json   say what got worse since that file
  python automation/link_check.py --fix-sitemap-dates  bring sitemap.xml dates up to the last real change of a page

Exit code 1 = something a visitor or Google hits today (dead link, dead sitemap address, page left out of
the sitemap, page nothing links to). Everything else is information and exits 0.
"""
import argparse
import html as htmllib
import json
import re
import subprocess
import sys
from collections import defaultdict
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parent.parent
HOST = "sleepwisereviews.com"
BASE = "https://" + HOST
OLD_HOSTS = ("hanysharaf.github.io", "www." + HOST)
SHARE = ("facebook.com", "twitter.com", "x.com", "pinterest.com", "linkedin.com", "reddit.com", "instagram.com",
         "wa.me", "whatsapp.com", "t.me", "tiktok.com", "youtube.com", "youtu.be", "threads.net")
SHOP = ("amazon.", "amzn.to", "awin1.com", "shareasale.com", "googletagmanager.com", "fonts.g", "mailerlite.",
        "sibforms.com", "brevo.com")
VAGUE = {"click here", "here", "read more", "learn more", "this article", "this post", "more", "link", "see more"}
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
FURNITURE = re.compile(r"(^|[\s-])(nav|breadcrumb|site-header|site-footer|footer|menu)([\s-]|$)", re.I)


class Page(HTMLParser):
    """Links with their place on the page, plus the head tags Google reads."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack, self.links, self.ids, self.h = [], [], set(), []
        self.title, self.desc, self.canon, self.robots, self.refresh = "", None, None, "", ""
        self.ld, self._ld, self._a, self._t, self._h = [], None, None, False, None

    def furniture(self):
        return any(f for _, f in self.stack)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if a.get("id"):
            self.ids.add(a["id"])
        if a.get("name") and tag == "a":
            self.ids.add(a["name"])
        if tag == "meta":
            n = (a.get("name") or "").lower()
            if n == "description":
                self.desc = a.get("content") or ""
            elif n == "robots":
                self.robots = (a.get("content") or "").lower()
            if (a.get("http-equiv") or "").lower() == "refresh":
                self.refresh = a.get("content") or ""
        elif tag == "link" and (a.get("rel") or "") == "canonical":
            self.canon = a.get("href")
        elif tag == "script" and a.get("type") == "application/ld+json":
            self._ld = []
        elif tag == "title" and not self.title:
            self._t = True
        elif re.fullmatch("h[1-6]", tag):
            self._h = [int(tag[1]), ""]
        elif tag == "a" and a.get("href") is not None:
            self._a = [a["href"].strip(), "", self.furniture()]
            self.links.append(self._a)
        if tag not in VOID:
            f = tag in ("nav", "footer") or bool(FURNITURE.search(a.get("class") or ""))
            self.stack.append((tag, f))

    def handle_endtag(self, tag):
        if tag == "script" and self._ld is not None:
            self.ld.append("".join(self._ld))
            self._ld = None
        elif tag == "title":
            self._t = False
        elif tag == "a":
            self._a = None
        elif self._h and tag == "h%d" % self._h[0]:
            self.h.append(tuple(self._h))
            self._h = None
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break

    def handle_data(self, d):
        if self._ld is not None:
            self._ld.append(d)
        if self._t:
            self.title += d
        if self._a is not None:
            self._a[1] += d
        if self._h is not None:
            self._h[1] += d


def load():
    files = list(ROOT.glob("*.html"))
    for d in ("pages", "posts", "posts/category"):
        files += (ROOT / d).glob("*.html")
    out = {}
    for f in sorted(files):
        p = Page()
        p.raw = f.read_text(encoding="utf-8", errors="replace")
        p.feed(p.raw)
        out[f.relative_to(ROOT).as_posix()] = p
    return out


def resolve(src, href):
    """-> (kind, repo path, fragment); kind is internal, old, outside or skip"""
    if not href or href.startswith(("mailto:", "tel:", "javascript:", "data:", "sms:")):
        return "skip", None, ""
    u = urlsplit(href if not href.startswith("//") else "https:" + href)
    if u.scheme or u.netloc:
        if u.netloc.lower() in OLD_HOSTS:
            return "old", None, ""
        if u.netloc.lower() != HOST:
            return "outside", None, ""
        path = u.path or "/"
    elif not u.path:
        return "internal", src, u.fragment
    else:
        path = u.path
        if not path.startswith("/"):
            path = "/" + (Path(src).parent / path).as_posix()
    parts = []
    for s in unquote(path).split("/"):
        if s == "..":
            parts = parts[:-1]
        elif s not in ("", "."):
            parts.append(s)
    rel = "/".join(parts)
    if (ROOT / rel).is_dir():
        rel = (rel + "/index.html").lstrip("/")
    return "internal", rel, u.fragment


def is_stub(p):
    return "noindex" in p.robots or bool(p.refresh) or "This guide has moved" in p.raw


def git_dates():
    """Date of the last real change of every page: 20 or more changed lines in a commit that touched fewer
    than 100 files. Sitewide wording and footer edits don't count, so the sitemap stays believable.
    Empty in a shallow clone (run git fetch --unshallow first)."""
    try:
        if subprocess.run(["git", "rev-parse", "--is-shallow-repository"], cwd=ROOT, capture_output=True,
                          text=True).stdout.strip() != "false":
            return {}
        o = subprocess.run(["git", "log", "--first-parent", "--format=@%cs", "--numstat", "--", "posts", "pages",
                            "*.html"], cwd=ROOT, capture_output=True, text=True, encoding="utf-8").stdout
    except OSError:
        return {}
    dates = {}
    for commit in o.split("@")[1:]:
        lines = commit.splitlines()
        rows = [x.split("\t") for x in lines[1:] if x.count("\t") == 2]
        if len(rows) >= 100:
            continue
        for add, cut, name in rows:
            if add.isdigit() and int(add) + int(cut) >= 20:
                dates.setdefault(name, lines[0])
    return dates


def fix_sitemap_dates():
    f = ROOT / "sitemap.xml"
    dates, n = git_dates(), 0

    def one(m):
        nonlocal n
        rel = resolve("index.html", htmllib.unescape(re.search(r"<loc>\s*(.*?)\s*</loc>", m.group(0)).group(1)))[1]
        old = re.search(r"<lastmod>([^<]*)</lastmod>", m.group(0))
        if old and dates.get(rel, "") > old.group(1)[:10]:
            n += 1
            return m.group(0).replace(old.group(0), "<lastmod>%s</lastmod>" % dates[rel])
        return m.group(0)

    text = f.read_bytes().decode("utf-8")
    f.write_bytes(re.sub(r"<url>.*?</url>", one, text, flags=re.S).encode("utf-8"))
    print("sitemap.xml: %d dates updated" % n if dates else "shallow clone: run git fetch --unshallow first")


def check(full):
    pages = load()
    live = {k for k, p in pages.items() if not is_stub(p) and not k.endswith("404.html")}
    posts = {k for k in live if re.fullmatch(r"posts/[^/]+\.html", k) and not k.endswith("/index.html")}
    r = defaultdict(list)
    inbound, body_out, hub = defaultdict(set), defaultdict(set), defaultdict(set)
    for src in sorted(live):
        p = pages[src]
        seen = defaultdict(int)
        for href, text, furniture in p.links:
            kind, rel, frag = resolve(src, href)
            text = re.sub(r"\s+", " ", text).strip()
            if kind == "old":
                r["old_address"].append([src, href, text])
            if kind != "internal":
                continue
            if not (ROOT / rel).exists():
                queued = (ROOT / "scheduled" / Path(rel).name).exists()
                r["dead_links_queued" if queued else "dead_links"].append([src, href, text])
                continue
            if rel in pages and is_stub(pages[rel]) and rel != src:
                r["links_to_moved_pages"].append([src, href, text])
            if frag and rel in pages and unquote(frag) not in pages[rel].ids:
                r["dead_jump_links"].append([src, href, text])
            if rel == src or furniture:
                continue
            if text.lower().strip(" .>→»") in VAGUE:
                r["vague_link_text"].append([src, href, text])
            if rel in posts:
                if src in posts:
                    inbound[rel].add(src)
                    body_out[src].add(rel)
                elif "category" in src or src == "posts/index.html" or src == "health-conditions.html":
                    hub[rel].add(src)
                seen[rel] += 1
        for f in re.findall(r'<(?:link|script|img|source)\b[^>]*?\s(?:href|src)="([^"]+)"', p.raw, re.I):
            kind, rel, _ = resolve(src, f)
            if kind == "internal" and not (ROOT / rel).exists():
                r["missing_files"].append([src, f])
    for k in sorted(posts):
        n = len(inbound[k])
        if n == 0:
            r["no_post_links_here"].append(k)
        if n < 3:
            r["under_3_links_in"].append([k, n])
        if len(body_out[k]) < 3:
            r["under_3_links_out"].append([k, len(body_out[k])])
        if not {h for h in hub[k] if h != "posts/index.html"}:
            r["not_on_a_category_page"].append(k)
        if not hub[k] and n == 0:
            r["orphans"].append(k)

    sm = (ROOT / "sitemap.xml").read_text(encoding="utf-8")
    entries = {}
    for blk in re.findall(r"<url>(.*?)</url>", sm, re.S):
        loc = htmllib.unescape(re.search(r"<loc>\s*(.*?)\s*</loc>", blk).group(1))
        m = re.search(r"<lastmod>(.*?)</lastmod>", blk)
        kind, rel, _ = resolve("index.html", loc)
        if rel in entries:
            r["sitemap_duplicates"].append(loc)
        entries[rel] = m.group(1)[:10] if m else ""
        if kind != "internal" or not (ROOT / rel).exists():
            r["sitemap_dead"].append(loc)
        elif rel in pages and is_stub(pages[rel]):
            r["sitemap_moved_pages"].append(loc)
    r["not_in_sitemap"] = sorted(k for k in posts if k not in entries)

    if full:
        titles, descs = defaultdict(list), defaultdict(list)
        dates = git_dates()
        if not dates:
            r["not_checked"].append("sitemap dates: shallow clone, run git fetch --unshallow first")
        for k in sorted(live):
            p = pages[k]
            t, d = re.sub(r"\s+", " ", p.title).strip(), (p.desc or "").strip()
            titles[t.lower()].append(k)
            if d:
                descs[d.lower()].append(k)
            if not t:
                r["no_title"].append(k)
            if len(t) > 60:
                r["title_over_60"].append([k, len(t)])
            if not d:
                r["no_description"].append(k)
            elif len(d) > 165:
                r["description_over_165"].append([k, len(d)])
            want = BASE + "/" + re.sub(r"(^|/)index\.html$", r"\1", k)
            if not p.canon:
                r["no_canonical"].append(k)
            elif p.canon not in (want, BASE + "/" + k):
                r["canonical_points_elsewhere"].append([k, p.canon])
            if sum(1 for lv, _ in p.h if lv == 1) != 1:
                r["not_exactly_one_h1"].append(k)
            for b in p.ld:
                try:
                    json.loads(b)
                except ValueError:
                    r["broken_schema"].append(k)
            if "{{" in p.raw and re.search(r"\{\{[A-Z_]+\}\}", p.raw):
                r["template_leftovers"].append(k)
            if k in entries and dates.get(k) and entries[k] < dates[k]:
                r["sitemap_date_older_than_page"].append([k, entries[k], dates[k]])
        for name, m in (("duplicate_titles", titles), ("duplicate_descriptions", descs)):
            r[name] = sorted(v for v in m.values() if len(v) > 1)
        for k in sorted(posts):
            out = set()
            for href, _, furniture in pages[k].links:
                kind = resolve(k, href)[0]
                net = urlsplit(href).netloc.lower()
                if kind == "outside" and not furniture and net and not any(x in net for x in SHARE + SHOP):
                    out.add(net)
            if not out:
                r["no_outside_source"].append(k)
    info = {"pages": len(live), "posts": len(posts), "sitemap": len(entries),
            "inbound": {k: len(inbound[k]) for k in sorted(posts)}}
    return info, dict(r)


LABELS = [
    ("dead_links", "Dead links", 1), ("sitemap_dead", "Dead addresses in the sitemap", 1),
    ("sitemap_moved_pages", "Moved pages still in the sitemap", 1), ("sitemap_duplicates", "Sitemap duplicates", 1),
    ("not_in_sitemap", "Articles missing from the sitemap", 1), ("orphans", "Articles nothing links to", 1),
    ("dead_links_queued", "Links to articles still in the scheduled folder", 1),
    ("old_address", "Links to an old site address", 1), ("links_to_moved_pages", "Links to moved pages", 1),
    ("missing_files", "Missing pictures, styles or scripts", 0), ("dead_jump_links", "Jump links with no target", 0),
    ("no_post_links_here", "Articles no other article links to", 0),
    ("under_3_links_in", "Articles with fewer than 3 articles linking in", 0),
    ("under_3_links_out", "Articles linking out to fewer than 3 articles", 0),
    ("not_on_a_category_page", "Articles on no category page", 0), ("vague_link_text", "Vague link text", 0),
    ("no_title", "Pages with no title", 0), ("duplicate_titles", "Duplicate titles (groups)", 0),
    ("title_over_60", "Titles over 60 characters", 0), ("no_description", "Pages with no description", 0),
    ("duplicate_descriptions", "Duplicate descriptions (groups)", 0),
    ("description_over_165", "Descriptions over 165 characters", 0), ("no_canonical", "No canonical address", 0),
    ("canonical_points_elsewhere", "Canonical points to another address", 0),
    ("not_exactly_one_h1", "Not exactly one main heading", 0), ("broken_schema", "Schema that doesn't parse", 0),
    ("template_leftovers", "Template leftovers", 0),
    ("sitemap_date_older_than_page", "Sitemap date older than the page", 0),
    ("no_outside_source", "Articles with no outside source link", 0),
]
FULL_ONLY = {k for k, _, _ in LABELS[[k for k, _, _ in LABELS].index("no_title"):]}


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--full", action="store_true")
    ap.add_argument("--json")
    ap.add_argument("--compare")
    ap.add_argument("--show", type=int, default=5, help="examples per problem")
    ap.add_argument("--fix-sitemap-dates", action="store_true")
    a = ap.parse_args()
    if a.fix_sitemap_dates:
        fix_sitemap_dates()
        return 0
    info, r = check(a.full)
    old = json.loads(Path(a.compare).read_text(encoding="utf-8")) if a.compare else None
    print("SWR %s: %d pages, %d articles, %d sitemap addresses"
          % ("full SEO check" if a.full else "link check", info["pages"], info["posts"], info["sitemap"]))
    bad = worse = 0
    for key, label, urgent in LABELS:
        if key in FULL_ONLY and not a.full:
            continue
        rows = r.get(key, [])
        note = ""
        if old and key in old["counts"]:
            d = len(rows) - old["counts"][key]
            note = " (was %d)" % old["counts"][key] if d else " (same)"
            worse += d > 0
        print("%s %-52s %d%s" % ("!!" if urgent and rows else "  ", label, len(rows), note))
        if urgent and rows:
            bad += 1
            for x in rows[:a.show]:
                print("     ", " | ".join(map(str, x)) if isinstance(x, list) else x)
    for x in r.get("not_checked", []):
        print("NOT CHECKED: " + x)
    print("RESULT: %s%s" % ("%d kinds of problem to fix" % bad if bad else "no urgent link problem",
                            "; %d counts got worse" % worse if old else ""))
    if a.json:
        counts = {k: len(r.get(k, [])) for k, _, _ in LABELS if a.full or k not in FULL_ONLY}
        Path(a.json).write_text(json.dumps({"info": info, "counts": counts, "lists": r}, indent=1), encoding="utf-8")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
