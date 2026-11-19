#!/usr/bin/env python3
"""
site_src/build.py — build pipeline for jebrinton.github.io

Usage (from repo root):
    python site_src/build.py              # build all pages + regenerate CSS
    python site_src/build.py --page home  # build just index.html
    python site_src/build.py --check      # dry-run (no writes)
    python site_src/build.py --drafts     # also render draft pages into _drafts/ (local preview)
    python site_src/build.py --images     # generate optimized WebP photos
    python site_src/build.py --favicon    # regenerate favicon files

Source of truth:
    site_src/design.md         front matter → CSS tokens
    site_src/content/<pg>.md   YAML front matter + markdown body → <pg>.html
    site_src/static.css        layout CSS (appended to generated vars/font-faces)

Output:
    assets/site.css            generated CSS (overwritten each build)
    <repo-root>/<page>.html    generated HTML (overwritten each build)
    feed.xml                   RSS feed of published blog posts

Drafts:
    `draft: true` in a page's front matter keeps it out of the site: no HTML is
    written to the repo root and its nav link disappears. The build never deletes
    files, so remove an already-published <page>.html by hand when drafting a page.

Hand-edits to output files are clobbered on next build. Edit sources instead.
"""
from __future__ import annotations

import argparse
from html.parser import HTMLParser
import math
from datetime import date, datetime, timezone
from email.utils import format_datetime
import json
import re
import sys
from pathlib import Path
from urllib.parse import unquote, urljoin
from xml.sax.saxutils import escape as xml_escape

import yaml
from jinja2 import ChainableUndefined, Environment, FileSystemLoader, select_autoescape
import markdown as md_lib
from markdown.preprocessors import Preprocessor
import markdown.extensions

ROOT      = Path(__file__).resolve().parent.parent
SITE_SRC  = Path(__file__).resolve().parent
CONTENT   = SITE_SRC / "content"
TEMPLATES = SITE_SRC / "templates"
ASSETS    = ROOT / "assets"
NATURE    = ASSETS / "nature"
PHOTOS    = ASSETS / "photos"
DRAFTS    = ROOT / "_drafts"        # git-ignored preview output for draft pages

SITE_URL         = "https://jbrin.me"
FEED_TITLE       = "Jacob Brinton — Blog"
FEED_DESCRIPTION = "Blog posts by Jacob Brinton."
FEED_LIMIT       = 30

PAGES = [
    # (page_slug,  output_file,    active_nav)
    ("index",   "index.html",   "home"),
    ("about",   "about.html",   "about"),
    ("blog",    "blog.html",    "blog"),
    ("travels", "travels.html", "travels"),
    ("offline", "offline.html", "offline"),
    ("resume",  "resume.html",  "resume"),
]


# ─── Design token parsing ──────────────────────────────────────────────────────

def parse_design_tokens() -> dict:
    text = (SITE_SRC / "design.md").read_text("utf-8")
    m = re.match(r"^---\n(.*?)\n---", text, re.DOTALL)
    if not m:
        raise ValueError("design.md: no YAML front matter found")
    return yaml.safe_load(m.group(1))


# ─── CSS generation ────────────────────────────────────────────────────────────

def _css_font_path(path: str) -> str:
    """Make a font path relative to assets/site.css (strip leading 'assets/')."""
    if path.startswith("assets/"):
        return path[len("assets/"):]
    return path


def generate_css(tokens: dict) -> str:
    parts: list[str] = []

    # @font-face blocks
    for role in ("heading", "body"):
        font = tokens["fonts"][role]
        for f in font["files"]:
            sources = ",\n       ".join(
                f"url('{_css_font_path(f[key])}') format('{fmt}')"
                for key, fmt in (("woff2", "woff2"), ("woff", "woff"), ("otf", "opentype"))
                if key in f
            )
            parts.append(
                f"@font-face {{\n"
                f"  font-family: '{font['family']}';\n"
                f"  font-weight: {f['weight']};\n"
                f"  font-style: {f.get('style', 'normal')};\n"
                f"  font-display: swap;\n"
                f"  src: {sources};\n"
                f"}}"
            )

    # :root custom properties
    c  = tokens["colors"]
    ty = tokens["type"]
    mo = tokens["motion"]
    la = tokens["layout"]
    root_lines = [
        f"  --paper: {c['paper']};",
        f"  --paper-soft: {c['paper-soft']};",
        f"  --ink: {c['ink']};",
        f"  --ink-soft: {c['ink-soft']};",
        f"  --accent: {c['accent']};",
        f"  --rule: {c['rule']};",
        f"  --link-underline: {c['link-underline']};",
        f"  --heading-stack: {tokens['fonts']['heading']['stack']};",
        f"  --body-stack: {tokens['fonts']['body']['stack']};",
        f"  --base-size: {ty['base-size']};",
        f"  --line-height: {ty['line-height']};",
        f"  --measure: {ty['measure']};",
        f"  --h1-size: {ty['scale']['h1']};",
        f"  --h2-size: {ty['scale']['h2']};",
        f"  --h3-size: {ty['scale']['h3']};",
        f"  --motion-duration: {mo['duration']};",
        f"  --content-max: {la['content-max']};",
        f"  --page-pad: {la['page-pad']};",
    ]
    parts.append(":root {\n" + "\n".join(root_lines) + "\n}")

    # Static layout CSS partial
    static = SITE_SRC / "static.css"
    if static.exists():
        parts.append(static.read_text("utf-8"))

    header = (
        "/* AUTO-GENERATED by site_src/build.py — do not hand-edit.\n"
        " * Edit site_src/design.md (tokens) or site_src/static.css (layout). */\n"
    )
    return header + "\n\n".join(parts)


# ─── Markdown pipeline ─────────────────────────────────────────────────────────

PILL_RE = re.compile(r"\{pill:\s*([^|}]+?)(?:\s*\|\s*([^}]*?))?\s*\}")


class PillPreprocessor(Preprocessor):
    """Convert {pill: src} and {pill: src | alt} to inline img spans."""

    def run(self, lines: list[str]) -> list[str]:
        return [PILL_RE.sub(self._sub, line) for line in lines]

    @staticmethod
    def _sub(m: re.Match) -> str:
        src = m.group(1).strip()
        alt = (m.group(2) or "").strip()
        return (
            f'<span class="pill">'
            f'<img src="{src}" alt="{alt}" loading="lazy" decoding="async">'
            f'</span>'
        )


class PillExtension(md_lib.Extension):
    def extendMarkdown(self, md: md_lib.Markdown) -> None:
        md.preprocessors.register(PillPreprocessor(md), "pill", 200)


def _local_image_size(src: str) -> tuple[int, int] | None:
    """Pixel size of an image stored in this repo; None for remote or missing files."""
    if re.match(r"[a-z][a-z0-9+.-]*:|//", src, re.I):
        return None
    rel = re.sub(r"^(\.\./|/)+", "", unquote(src.split("?")[0].split("#")[0]))
    path = ROOT / rel
    if not path.is_file():
        return None
    try:
        from PIL import Image as PILImage
        with PILImage.open(path) as img:
            return img.size
    except Exception:
        return None


def _inject_img_attrs(html: str) -> str:
    """Give every <img> lazy loading and async decoding, plus intrinsic
    width/height for local files so the page reserves space before they load."""
    def _fix(m: re.Match) -> str:
        # Markdown emits `<img ... />`; drop the slash so attributes append cleanly.
        tag = m.group(0)[:-1].rstrip().rstrip("/").rstrip()
        if "width=" not in tag and "height=" not in tag:
            src = re.search(r'\bsrc="([^"]+)"', tag)
            size = _local_image_size(src.group(1)) if src else None
            if size:
                tag += f' width="{size[0]}" height="{size[1]}"'
        if "loading=" not in tag:
            tag += ' loading="lazy"'
        if "decoding=" not in tag:
            tag += ' decoding="async"'
        return tag + ">"

    return re.sub(r"<img\b[^>]*>", _fix, html)


def render_markdown(body: str) -> str:
    md = md_lib.Markdown(
        extensions=[
            "footnotes",
            "attr_list",
            "tables",
            "smarty",
            PillExtension(),
        ],
        extension_configs={
            "smarty": {
                "smart_quotes": True,
                "smart_dashes": True,
                "smart_ellipses": True,
            }
        },
    )
    html = md.convert(body)
    return _inject_img_attrs(html)


# ─── Front matter parsing ──────────────────────────────────────────────────────

def parse_front_matter(text: str) -> tuple[dict, str]:
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            fm = yaml.safe_load(text[4:end]) or {}
            return fm, text[end + 5:]
    return {}, text


# ─── Photo manifest (for srcset support after --images) ───────────────────────

def load_photo_manifest() -> dict:
    manifest = PHOTOS / "manifest.json"
    if manifest.exists():
        return json.loads(manifest.read_text("utf-8"))
    return {}


def enrich_photos(photos: list[dict], manifest: dict) -> list[dict]:
    """Add srcset and aspect-ratio data from manifest if available."""
    enriched = []
    for p in photos:
        p = dict(p)
        name = Path(p["src"]).name
        if name in manifest:
            info = manifest[name]
            w1600 = f"assets/photos/{info['webp_1600']}"
            w800  = f"assets/photos/{info['webp_800']}"
            p["srcset"] = f"{w800} 800w, {w1600} 1600w"
            p["src"]    = w1600   # prefer WebP src
            if info.get("width") and info.get("height"):
                p["width"] = info["width"]
                p["height"] = info["height"]
        enriched.append(p)
    return enriched


# ─── Page rendering ────────────────────────────────────────────────────────────

def make_env() -> Environment:
    return Environment(
        loader=FileSystemLoader(str(TEMPLATES)),
        autoescape=select_autoescape(["html", "htm", "xml"]),
        undefined=ChainableUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
    )


def page_is_draft(slug: str) -> bool:
    """A page with `draft: true` in its front matter is not published."""
    md_path = CONTENT / f"{slug}.md"
    if not md_path.exists():
        return False
    front, _ = parse_front_matter(md_path.read_text("utf-8"))
    return bool(front.get("draft", False))


def render_page(env: Environment, slug: str, active: str, manifest: dict,
                base_href: str = "") -> str:
    if slug == "index":
        gallery = json.loads((CONTENT / "home-gallery.json").read_text("utf-8"))
        return env.get_template("home.html.j2").render(active="home", gallery=gallery)

    if slug == "blog":
        return env.get_template("blog.html.j2").render(
            active="blog", title="Blog", posts=load_blog_posts(), root_path="")

    md_path = CONTENT / f"{slug}.md"
    if not md_path.exists():
        raise FileNotFoundError(f"Missing content file: {md_path}")

    text = md_path.read_text("utf-8")
    fm, body = parse_front_matter(text)
    body_html = render_markdown(body)

    # Enrich photos list with WebP srcset if manifest exists
    if "photos" in fm and manifest:
        fm["photos"] = enrich_photos(fm["photos"], manifest)

    ctx = {
        "source_slug": slug,
        "active": fm.pop("active", active),
        "body_html": body_html,
        "base_href": base_href,
        **fm,
    }
    template = env.get_template("_base.html.j2")
    return template.render(**ctx)


def write_if_changed(html: str, out: Path, check_only: bool) -> bool:
    existing = out.read_text("utf-8") if out.exists() else ""
    if existing == html:
        return False
    if not check_only:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(html, "utf-8")
    return True


class ArticleText(HTMLParser):
    """Extract searchable prose while keeping block boundaries readable."""
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)

    def handle_endtag(self, tag):
        if tag in {"p", "div", "li", "h1", "h2", "h3", "h4", "blockquote"}:
            self.parts.append("\n")

    def text(self):
        return "\n".join(re.sub(r"[\t ]+", " ", line).strip()
                         for line in "".join(self.parts).splitlines() if line.strip())


def load_blog_posts() -> list[dict]:
    """Published essays, newest first. Drafts are excluded from all output."""
    posts = []
    for path in sorted((CONTENT / "blog").glob("*.md")):
        front, body = parse_front_matter(path.read_text("utf-8"))
        if front.get("draft", False):
            continue
        if not front.get("title") or not front.get("date"):
            raise ValueError(f"{path.name}: title and date are required")
        published = date.fromisoformat(str(front["date"]))
        # Filenames determine URLs; prevent paths from escaping the blog folder.
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", path.stem):
            raise ValueError(f"{path.name}: use a lowercase, hyphenated filename")
        body_html = render_markdown(body)
        prose = ArticleText()
        prose.feed(body_html)
        text = prose.text()
        crossposts = list(front.get("crossposts", []))
        if front.get("source_url") and not any(p["url"] == front["source_url"] for p in crossposts):
            crossposts.append({"name": front.get("source_name", "LessWrong"), "url": front["source_url"]})
        order = {"LessWrong": 0, "EA Forum": 1, "Substack": 2}
        crossposts.sort(key=lambda p: order.get(p["name"], 3))
        updated = date.fromisoformat(str(front["updated"])) if front.get("updated") else None
        posts.append({
            **front,
            "slug": path.stem,
            "date_iso": published.isoformat(),
            "date_label": f"{published.strftime('%B')} {published.day}, {published.year}",
            "body_html": body_html,
            "text": text,
            "reading_minutes": max(1, math.ceil(len(text.split()) / 225)),
            "crossposts": crossposts,
            "updated_label": f"{updated.strftime('%B')} {updated.day}, {updated.year}" if updated and updated > published else None,
            "url": f"blog/{path.stem}.html",
        })
    return sorted(posts, key=lambda post: (post["date_iso"], post["slug"]), reverse=True)


# ─── RSS feed ──────────────────────────────────────────────────────────────────

_XML_INVALID = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f]")


def render_feed(posts: list[dict]) -> str:
    """RSS 2.0 with full post bodies. Output depends only on the posts, so
    rebuilding without a content change leaves feed.xml untouched."""
    def rfc822(day: date) -> str:
        # Posts carry a date and no time; noon UTC keeps that date in every timezone.
        return format_datetime(datetime(day.year, day.month, day.day, 12, tzinfo=timezone.utc))

    def absolutize(html: str, base: str) -> str:
        # Readers show the body away from the site, so links, images and
        # footnote anchors all have to be absolute.
        return re.sub(r'\b(href|src)="([^"]*)"',
                      lambda m: f'{m.group(1)}="{urljoin(base, m.group(2))}"', html)

    days = [date.fromisoformat(p["date_iso"]) for p in posts]
    days += [date.fromisoformat(str(p["updated"])) for p in posts if p.get("updated")]
    items = []
    for post in posts[:FEED_LIMIT]:
        link = f"{SITE_URL}/{post['url']}"
        body = _XML_INVALID.sub("", absolutize(post["body_html"], link))
        body = body.replace("]]>", "]]]]><![CDATA[>")
        excerpt = " ".join(post["text"].split())
        if len(excerpt) > 280:
            excerpt = excerpt[:280].rsplit(" ", 1)[0] + "…"
        authors = ", ".join(post.get("authors") or ["Jacob Brinton"])
        items.append(
            "    <item>\n"
            f"      <title>{xml_escape(str(post['title']))}</title>\n"
            f"      <link>{xml_escape(link)}</link>\n"
            f'      <guid isPermaLink="true">{xml_escape(link)}</guid>\n'
            f"      <pubDate>{rfc822(date.fromisoformat(post['date_iso']))}</pubDate>\n"
            f"      <dc:creator>{xml_escape(authors)}</dc:creator>\n"
            f"      <description>{xml_escape(excerpt)}</description>\n"
            f"      <content:encoded><![CDATA[{body}]]></content:encoded>\n"
            "    </item>"
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom"'
        ' xmlns:content="http://purl.org/rss/1.0/modules/content/"'
        ' xmlns:dc="http://purl.org/dc/elements/1.1/">\n'
        "  <channel>\n"
        f"    <title>{xml_escape(FEED_TITLE)}</title>\n"
        f"    <link>{SITE_URL}/blog.html</link>\n"
        f"    <description>{xml_escape(FEED_DESCRIPTION)}</description>\n"
        "    <language>en</language>\n"
        + (f"    <lastBuildDate>{rfc822(max(days))}</lastBuildDate>\n" if days else "")
        + f'    <atom:link href="{SITE_URL}/feed.xml" rel="self" type="application/rss+xml"/>\n'
        + "\n".join(items) + ("\n" if items else "")
        + "  </channel>\n</rss>\n"
    )


# ─── Image optimization ────────────────────────────────────────────────────────

def optimize_images(force: bool = False) -> None:
    try:
        from PIL import Image as PILImage
    except ImportError:
        print("  ! Pillow not installed. Run: pip install Pillow", file=sys.stderr)
        return

    PHOTOS.mkdir(parents=True, exist_ok=True)
    manifest: dict = {}
    manifest_path = PHOTOS / "manifest.json"
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text("utf-8"))

    sources = sorted(p for p in NATURE.iterdir()
                     if p.suffix.lower() in (".jpg", ".jpeg", ".png")
                     and not p.name.startswith("need_edit_"))

    for src in sources:
        name = src.stem
        out_1600 = PHOTOS / f"{name}_1600.webp"
        out_800  = PHOTOS / f"{name}_800.webp"
        if not force and out_1600.exists() and out_800.exists():
            continue

        print(f"  → {src.name}", end=" ", flush=True)
        with PILImage.open(src) as img:
            orig_w, orig_h = img.size
            img_rgb = img.convert("RGB")

            def _resize_write(out_path: Path, max_w: int) -> None:
                if orig_w > max_w:
                    scale = max_w / orig_w
                    new_size = (max_w, int(orig_h * scale))
                    resized = img_rgb.resize(new_size, PILImage.LANCZOS)
                else:
                    resized = img_rgb
                resized.save(str(out_path), "WEBP", quality=82, method=6)

            _resize_write(out_1600, 1600)
            _resize_write(out_800, 800)

            # Record dimensions from the 1600 version
            with PILImage.open(out_1600) as out_img:
                w, h = out_img.size

        manifest[src.name] = {
            "webp_1600": out_1600.name,
            "webp_800":  out_800.name,
            "width":     w,
            "height":    h,
        }
        print("done")

    manifest_path.write_text(json.dumps(manifest, indent=2), "utf-8")
    print(f"  Manifest written → {manifest_path.relative_to(ROOT)}")


# ─── Favicon generation ────────────────────────────────────────────────────────

def generate_favicon() -> None:
    try:
        from PIL import Image as PILImage, ImageDraw, ImageFont
    except ImportError:
        print("  ! Pillow not installed. Run: pip install Pillow", file=sys.stderr)
        return

    font_path = (
        ASSETS / "fonts" / "Comico_Complete" / "Fonts" / "WEB" / "fonts"
        / "Comico-Regular.ttf"
    )
    if not font_path.exists():
        print(f"  ! Font not found: {font_path}", file=sys.stderr)
        return

    VERMILLION = (226, 85, 61)
    PAPER      = (244, 241, 234)

    def _make_icon(size: int, bg: tuple | None = None) -> PILImage.Image:
        img = PILImage.new("RGBA", (size, size), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        if bg:
            draw.rectangle([0, 0, size, size], fill=bg + (255,))
        font_size = int(size * 0.55)
        try:
            font = ImageFont.truetype(str(font_path), font_size)
        except Exception:
            font = ImageFont.load_default()
        text = "JB"
        bbox = draw.textbbox((0, 0), text, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        x = (size - tw) // 2 - bbox[0]
        y = (size - th) // 2 - bbox[1]
        draw.text((x, y), text, fill=VERMILLION + (255,), font=font)
        return img

    # favicon-32.png
    ico32 = _make_icon(32, PAPER)
    ico32.save(str(ROOT / "favicon-32.png"), "PNG")

    # apple-touch-icon.png (180x180)
    touch = _make_icon(180, PAPER)
    touch.save(str(ROOT / "apple-touch-icon.png"), "PNG")

    # favicon.ico (multi-size)
    ico16 = _make_icon(16, PAPER)
    ico48 = _make_icon(48, PAPER)
    ico16.save(
        str(ROOT / "favicon.ico"),
        format="ICO",
        sizes=[(16, 16), (32, 32), (48, 48)],
        append_images=[ico32, ico48],
    )

    print("  Favicon files written: favicon.ico, favicon-32.png, apple-touch-icon.png")


# ─── Main ──────────────────────────────────────────────────────────────────────

def main() -> int:
    parser = argparse.ArgumentParser(description="Build jebrinton.github.io.")
    parser.add_argument("--page",
                        choices=[p[0] for p in PAGES],
                        help="Build only this page (default: all).")
    parser.add_argument("--check", action="store_true",
                        help="Dry-run: report changes without writing.")
    parser.add_argument("--drafts", action="store_true",
                        help="Also render draft pages into _drafts/ for local preview.")
    parser.add_argument("--images", action="store_true",
                        help="Generate optimized WebP photos in assets/photos/.")
    parser.add_argument("--favicon", action="store_true",
                        help="(Re)generate favicon files.")
    args = parser.parse_args()

    if args.images:
        print("Optimizing images...")
        optimize_images()
        if not args.page and not args.favicon:
            return 0

    if args.favicon:
        print("Generating favicon...")
        generate_favicon()
        if not args.page and not args.images:
            return 0

    # Generate CSS
    tokens = parse_design_tokens()
    css = generate_css(tokens)
    css_path = ASSETS / "site.css"
    css_changed = write_if_changed(css, css_path, args.check)
    verb = "would update" if (args.check and css_changed) else ("updated" if css_changed else "no-op")
    print(f"  {'✓' if not css_changed else '✓'} site.css  → assets/site.css  [{'changed' if css_changed else 'unchanged'}] ({verb})")

    # Load photo manifest (used by travels page for srcset)
    manifest = load_photo_manifest()

    # Build pages
    env = make_env()
    drafts = {p[0] for p in PAGES if page_is_draft(p[0])}
    # Templates read these: the nav hides draft pages, every head links the feed.
    env.globals.update(draft_pages=drafts, site_url=SITE_URL, feed_title=FEED_TITLE)
    pages_to_build = [p for p in PAGES if args.page is None or p[0] == args.page]
    any_changes = css_changed

    for slug, out_name, active in pages_to_build:
        is_draft = slug in drafts
        if is_draft and not args.drafts:
            stale = "; delete it to unpublish" if (ROOT / out_name).exists() else ""
            note = f"{out_name} still exists{stale}" if stale else "use --drafts to preview"
            print(f"  – {slug:<10} draft, not built ({note})")
            continue
        try:
            # Draft previews sit one folder down, so <base> points them back at the root.
            html = render_page(env, slug, active, manifest,
                               base_href="../" if is_draft else "")
        except Exception as e:
            print(f"  ✗ {slug}: render failed — {type(e).__name__}: {e}", file=sys.stderr)
            return 2

        out_path = (DRAFTS if is_draft else ROOT) / out_name
        shown = f"_drafts/{out_name}" if is_draft else out_name
        changed = write_if_changed(html, out_path, args.check)
        any_changes = any_changes or changed
        status = "changed" if changed else "unchanged"
        verb = "would update" if (args.check and changed) else ("updated" if changed else "no-op")
        print(f"  ✓ {slug:<10} → {shown:<18} [{status}] ({verb})")

    if args.page in (None, "blog"):
        posts = load_blog_posts()
        search_index = [{"title": p["title"], "slug": p["slug"], "url": "/" + p["url"],
                         "date": p["date_iso"], "authors": p.get("authors", ["Jacob Brinton"]),
                         "kind": p.get("kind", "essay"), "excerpt": p["text"][:240],
                         "text": p["text"], "crossposts": p["crossposts"]} for p in posts]
        changed = write_if_changed(json.dumps(search_index, ensure_ascii=False, indent=2) + "\n",
                                   ROOT / "blog-search.json", args.check)
        any_changes = any_changes or changed
        changed = write_if_changed(render_feed(posts), ROOT / "feed.xml", args.check)
        any_changes = any_changes or changed
        print(f"  ✓ feed.xml [{'changed' if changed else 'unchanged'}]")
        for post in posts:
            html = env.get_template("blog-post.html.j2").render(
                active="blog", root_path="../", post=post, title=post["title"])
            changed = write_if_changed(html, ROOT / post["url"], args.check)
            any_changes = any_changes or changed
            print(f"  ✓ {post['url']} [{'changed' if changed else 'unchanged'}]")

    if args.check and any_changes:
        print("\n(--check) Output would change. Run without --check to apply.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
