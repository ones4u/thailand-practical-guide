#!/usr/bin/env python3
"""
Subpath-aware static site builder for GitHub Pages project sites.

No third-party dependencies: reads site.json + content/ + theme/, writes docs/.
Run:  python3 build.py            (from the site folder, via the small wrapper)
      python3 _shared/build.py <site-folder>

Differences from the generic blog builder
-----------------------------------------
* GitHub Pages project sites are served from https://<user>.github.io/<repo>/
  rather than the domain root.  site.json therefore carries:

      "domain": "ones4u.github.io/<repo>"   -> canonical origin (with subpath)
      "base_path": "/<repo>"                -> prefix for every root-relative URL

  After each page is rendered, every `href="/...` and `src="/...` is rewritten
  to `href="<base_path>/...` / `src="<base_path>/...`.  Canonical/og:url and
  sitemap/feed use the full origin, which already contains the subpath.
* No cookie banner, no consent.js, no GA4 and no ad scripts (static test sites).
* Output folder is docs/ (served by GitHub Pages "main /docs").
"""

import html
import json
import re
import shutil
import sys
from datetime import date
from pathlib import Path

SHARED = Path(__file__).resolve().parent
SITE_ROOT = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else SHARED
ROOT = SITE_ROOT
CONTENT = ROOT / "content"
THEME = ROOT / "theme" if (ROOT / "theme").is_dir() else SHARED / "theme"
DIST = ROOT / "docs"

# --------------------------------------------------------------------------- #
# Markdown
# --------------------------------------------------------------------------- #

INLINE_CODE = re.compile(r"`([^`]+)`")


def _inline(text: str) -> str:
    """Inline Markdown -> HTML. Raw HTML in the source is left alone."""
    stash = []

    def keep(fragment: str) -> str:
        stash.append(fragment)
        return f"\x00{len(stash) - 1}\x00"

    # Autolinks: <https://example.com/> -> [https://example.com/](https://example.com/)
    text = re.sub(r"<(https?://[^>\s]+)>", r"[\1](\1)", text)
    text = INLINE_CODE.sub(lambda m: keep("<code>" + html.escape(m.group(1)) + "</code>"), text)
    text = re.sub(r"<[^>\n]+>", lambda m: keep(m.group(0)), text)

    text = html.escape(text, quote=False)
    text = re.sub(r"!\[([^\]]*)\]\(([^)\s]+)\)", r'<img src="\2" alt="\1" loading="lazy">', text)
    text = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", r'<a href="\2">\1</a>', text)
    text = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"<em>\1</em>", text)

    def restore(match):
        return stash[int(match.group(1))]

    return re.sub(r"\x00(\d+)\x00", restore, text)


def _table(lines, i):
    header = [c.strip() for c in lines[i].strip().strip("|").split("|")]
    out = ['<div class="table-wrap"><table>', "<thead><tr>"]
    out += [f"<th>{_inline(c)}</th>" for c in header]
    out.append("</tr></thead><tbody>")
    i += 2
    while i < len(lines) and lines[i].strip().startswith("|"):
        cells = [c.strip() for c in lines[i].strip().strip("|").split("|")]
        out.append("<tr>" + "".join(f"<td>{_inline(c)}</td>" for c in cells) + "</tr>")
        i += 1
    out.append("</tbody></table></div>")
    return "\n".join(out), i


def markdown(text: str) -> str:
    lines = text.replace("\r\n", "\n").split("\n")
    out = []
    i = 0
    para = []

    def flush_para():
        if para:
            out.append("<p>" + _inline(" ".join(para).strip()) + "</p>")
            para.clear()

    while i < len(lines):
        line = lines[i]
        stripped = line.strip()

        if not stripped:
            flush_para()
            i += 1
            continue

        if stripped.startswith("```"):
            flush_para()
            lang = stripped[3:].strip()
            i += 1
            block = []
            while i < len(lines) and not lines[i].strip().startswith("```"):
                block.append(lines[i])
                i += 1
            i += 1
            cls = f' class="language-{lang}"' if lang else ""
            out.append(f"<pre><code{cls}>" + html.escape("\n".join(block)) + "</code></pre>")
            continue

        m = re.match(r"^(#{1,4})\s+(.*)$", stripped)
        if m:
            flush_para()
            level = len(m.group(1))
            out.append(f"<h{level}>{_inline(m.group(2))}</h{level}>")
            i += 1
            continue

        if re.match(r"^(-{3,}|\*{3,}|_{3,})$", stripped):
            flush_para()
            out.append("<hr>")
            i += 1
            continue

        if stripped.startswith("|") and i + 1 < len(lines) and re.match(r"^\|?[\s:|-]+\|?$", lines[i + 1].strip()):
            flush_para()
            block, i = _table(lines, i)
            out.append(block)
            continue

        if stripped.startswith(">"):
            flush_para()
            block = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                block.append(lines[i].strip()[1:].strip())
                i += 1
            out.append("<blockquote><p>" + _inline(" ".join(block)) + "</p></blockquote>")
            continue

        if re.match(r"^[-*]\s+", stripped) or re.match(r"^\d+\.\s+", stripped):
            flush_para()
            ordered = bool(re.match(r"^\d+\.\s+", stripped))
            tag = "ol" if ordered else "ul"
            pattern = r"^\d+\.\s+" if ordered else r"^[-*]\s+"
            items = []
            while i < len(lines) and re.match(pattern, lines[i].strip()):
                items.append(re.sub(pattern, "", lines[i].strip()))
                i += 1
            out.append(f"<{tag}>" + "".join(f"<li>{_inline(it)}</li>" for it in items) + f"</{tag}>")
            continue

        if stripped.startswith("<"):
            flush_para()
            block = []
            while i < len(lines) and lines[i].strip():
                block.append(lines[i])
                i += 1
            out.append("\n".join(block))
            continue

        para.append(stripped)
        i += 1

    flush_para()
    return "\n".join(out)


# --------------------------------------------------------------------------- #
# Front matter and content loading
# --------------------------------------------------------------------------- #


def parse_front_matter(raw: str):
    meta = {}
    body = raw
    if raw.startswith("---"):
        parts = raw.split("\n---", 1)
        if len(parts) == 2:
            head = parts[0].lstrip("-").strip()
            for line in head.splitlines():
                if ":" in line:
                    key, value = line.split(":", 1)
                    value = value.strip()
                    if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'":
                        value = value[1:-1].strip()
                    if key.strip() == "tags":
                        meta["tags"] = [t.strip() for t in value.split(",") if t.strip()]
                    else:
                        meta[key.strip()] = value
            body = parts[1].lstrip("\n")
    return meta, body


def load_docs(folder: Path):
    docs = []
    if not folder.exists():
        return docs
    for path in sorted(folder.glob("*.md")):
        meta, body = parse_front_matter(path.read_text(encoding="utf-8"))
        meta["slug"] = meta.get("slug") or path.stem
        meta["body"] = body
        docs.append(meta)
    return docs


# --------------------------------------------------------------------------- #
# Templates
# --------------------------------------------------------------------------- #


def fill(template: str, values: dict) -> str:
    def sub(match):
        return str(values.get(match.group(1), ""))

    return re.sub(r"\{\{\s*([A-Z0-9_]+)\s*\}\}", sub, template)


def nav_html(site, page_slug=""):
    items = [("/", "Home"), ("/blog/", "Articles")]
    for page in site.get("nav_pages", []):
        items.append((f"/{page['slug']}/", page["label"]))
    parts = []
    for href, label in items:
        current = ' aria-current="page"' if href == page_slug else ""
        parts.append(f'<a href="{href}"{current}>{html.escape(label)}</a>')
    return "\n        ".join(parts)


def pretty_date(value):
    try:
        return date.fromisoformat(value).strftime("%d %B %Y").lstrip("0")
    except Exception:
        return value or ""


def reading_time(body: str) -> int:
    return max(1, round(len(body.split()) / 220))


# --------------------------------------------------------------------------- #
# SEO helpers: titles, descriptions, JSON-LD, related posts
# --------------------------------------------------------------------------- #

TITLE_LIMIT = 60          # <title> stays at or under this many characters
TITLE_TOTAL_LIMIT = 65    # " | Site Name" suffix only if the whole title fits
DESC_LIMIT = 155          # <meta name="description"> limit
HEADLINE_LIMIT = 110      # schema.org headline suggestion
DEFAULT_ROBOTS = "index, follow, max-image-preview:large"

_TITLE_SEPARATORS = (": ", " — ", " – ", " | ", " - ", "; ", "? ", "! ", ". ")
_DESC_SEPARATORS = ("; ", " — ", " – ", " | ", ": ", ", ")
_TRAILING_WORDS = {
    "and", "or", "with", "for", "of", "to", "in", "on", "the", "a", "an", "at", "by",
    "from", "as", "vs", "but", "nor", "that", "which", "what", "when", "how", "is", "are",
    "was", "were", "be", "into", "than", "then", "so", "its", "their", "our", "your", "this",
    "these", "those", "every", "each", "no", "not", "more", "most", "less", "least", "only",
    "also", "per", "over", "under", "after", "before", "about", "up", "out", "off", "all", "any",
    "some", "such", "if", "yet", "while", "where", "who", "whose", "why", "whether", "because",
    "until", "since", "during", "between", "among", "through", "across", "against", "toward",
    "towards", "upon", "within", "without", "may", "can", "will", "would", "could", "should",
}
_PREPOSITIONS = {
    "the", "a", "an", "of", "on", "in", "at", "to", "from", "by", "for", "than", "under",
    "over", "above", "below", "around", "about", "after", "before", "until", "since", "into",
    "per", "and", "or", "with", "between", "up", "out", "off", "as", "is", "are", "was",
    "were", "some", "every", "each", "its", "their",
}
_NUMBER_WORDS = {"one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"}
_DANGLING_CHARS = " \t,;:-–—|/·•&+=({\"'"


def _is_numberish(token: str) -> bool:
    token = token.strip("()")
    if not token:
        return False
    if token.lower() in _NUMBER_WORDS:
        return True
    return bool(re.fullmatch(r"[£$€]?\d[\d,.]*%?", token))


def _clean_tail(text: str) -> str:
    """Strip dangling punctuation, unclosed brackets and trailing connector words."""
    text = text.strip()
    while True:
        prev = text
        text = text.rstrip(_DANGLING_CHARS).strip()
        # an opening bracket that never closes is cut at the bracket
        for op, cl in (("(", ")"), ("[", "]")):
            if text.count(op) > text.count(cl):
                text = text[: text.rfind(op)].rstrip()
        # a trailing connector word ("... for", "... the") is dropped
        m = re.search(r"([A-Za-z&+]+)$", text)
        if m and m.group(1).lower() in _TRAILING_WORDS:
            text = text[: m.start()].rstrip()
            continue
        # a bare number hanging off a preposition ("... on 2", "... the £60,000") is dropped
        m = re.search(r"(\S+)\s+(\S+)$", text)
        if m and _is_numberish(m.group(2)) and m.group(1).lower() in _PREPOSITIONS:
            text = text[: m.start()].rstrip()
            continue
        if text == prev or not text:
            break
    return text


def _smart_trim(text: str, limit: int) -> str:
    """Trim to <= limit at a clause or word boundary; never mid-word or dangling."""
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    # 1) longest clause boundary that fits and is a useful hook (>= 25 chars)
    best = ""
    for sep in _TITLE_SEPARATORS:
        idx = text.find(sep)
        while idx != -1:
            prefix = text[: idx + 1].strip() if sep[0] in "?!." else text[:idx].strip()
            if 25 <= len(prefix) <= limit and len(prefix) > len(best):
                best = prefix
            idx = text.find(sep, idx + 1)
    if best:
        return _clean_tail(best)
    # 2) word boundary
    cut = text[: limit + 1]
    if " " in cut:
        cut = cut[: cut.rfind(" ")]
    else:
        cut = text[:limit]
    stem = _clean_tail(cut)
    # if the trim ends on a broken compound ("25% single-person", "a 5-week") or a bare
    # number, fall back to a clean first clause when one exists, else drop that token
    last = stem.split()[-1] if stem else ""
    if last and ("-" in last or "–" in last or "—" in last or _is_numberish(last)):
        for sep in _TITLE_SEPARATORS:
            idx = text.find(sep)
            while idx != -1:
                prefix = text[: idx + 1].strip() if sep[0] in "?!." else text[:idx].strip()
                if 15 <= len(prefix) <= limit:
                    return _clean_tail(prefix)
                idx = text.find(sep, idx + 1)
        stem = _clean_tail(" ".join(stem.split()[:-1])) or stem
    return stem or text[:limit].strip()


def _smart_description(text: str, limit: int = DESC_LIMIT) -> str:
    """Trim a summary to <= limit, preferring a sentence, then a clause, then a word."""
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    # 1) sentence boundary (keep the full stop)
    best = 0
    for m in re.finditer(r"[.!?](?=\s)", text[: limit + 1]):
        if 60 <= m.end() <= limit:
            best = m.end()
    if best:
        return text[:best].strip()
    # 2) clause boundary
    cut = 0
    for sep in _DESC_SEPARATORS:
        idx = text.find(sep)
        while idx != -1:
            if 60 <= idx <= limit and idx > cut:
                cut = idx
            idx = text.find(sep, idx + 1)
    if cut:
        stem = _clean_tail(text[:cut])
        if stem and stem[-1] not in ".!?" and len(stem) + 1 <= limit:
            stem += "."
        if stem:
            return stem
    # 3) word boundary
    chunk = text[: limit + 1]
    chunk = chunk[: chunk.rfind(" ")] if " " in chunk else text[:limit]
    stem = _clean_tail(chunk)
    if stem and stem[-1] not in ".!?" and len(stem) < limit:
        stem += "."
    return stem or chunk.strip()


def page_title(raw_title: str, site, allow_suffix: bool = True) -> str:
    """Clean <title>: trim to 60 chars, add ' | Site Name' only when the total fits 65."""
    base = _smart_trim(raw_title, TITLE_LIMIT)
    suffix = f" | {site['name']}"
    if allow_suffix and base and len(base) + len(suffix) <= TITLE_TOTAL_LIMIT:
        return base + suffix
    return base


def page_description(doc, site) -> str:
    """seo_desc front matter first, otherwise a clean <=155 char trim of description."""
    seo = (doc.get("seo_desc") or "").strip()
    if seo:
        return _smart_description(seo, DESC_LIMIT)
    desc = (doc.get("description") or "").strip()
    return _smart_description(desc or site.get("description", ""), DESC_LIMIT)


def jsonld_script(data) -> str:
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    return f'<script type="application/ld+json">{payload}</script>'


def organization_node(site, origin) -> dict:
    return {
        "@type": "Organization",
        "@id": f"{origin}/#organization",
        "name": site["name"],
        "url": f"{origin}/",
        "logo": {"@type": "ImageObject", "url": f"{origin}/assets/favicon.svg"},
            "email": site.get("email", ""),
    }


def website_node(site, origin) -> dict:
    return {
        "@type": "WebSite",
        "@id": f"{origin}/#website",
        "url": f"{origin}/",
        "name": site["name"],
        "description": site.get("description", ""),
        "inLanguage": "en",
        "publisher": {"@id": f"{origin}/#organization"},
    }


def breadcrumb_node(items) -> dict:
    return {
        "@type": "BreadcrumbList",
        "itemListElement": [
            {"@type": "ListItem", "position": i, "name": name, "item": url}
            for i, (name, url) in enumerate(items, start=1)
        ],
    }


def home_jsonld(site, origin) -> str:
    return jsonld_script({
        "@context": "https://schema.org",
        "@graph": [organization_node(site, origin), website_node(site, origin)],
    })


def post_jsonld(site, origin, post, url, headline, description, image) -> str:
    published = post.get("date", "")
    modified = post.get("date_modified") or post.get("updated") or published
    return jsonld_script({
        "@context": "https://schema.org",
        "@graph": [
            {
                "@type": "BlogPosting",
                "@id": f"{url}#article",
                "headline": headline,
                "description": description,
                "datePublished": published,
                "dateModified": modified,
                "inLanguage": "en",
                "author": {
                    "@type": "Organization",
                    "name": site.get("author", site["name"]),
                    "url": f"{origin}/",
                },
                "publisher": organization_node(site, origin),
                "mainEntityOfPage": {"@type": "WebPage", "@id": url},
                "image": {"@type": "ImageObject", "url": image, "width": 1200, "height": 630},
                "url": url,
                "isPartOf": {"@type": "Blog", "@id": f"{origin}/blog/#blog", "name": f"{site['name']} guides"},
            },
            breadcrumb_node([
                ("Home", f"{origin}/"),
                ("Guides", f"{origin}/blog/"),
                (headline, url),
            ]),
        ],
    })


def page_jsonld(origin, url, name, description, crumbs) -> str:
    return jsonld_script({
        "@context": "https://schema.org",
        "@graph": [
            {
                "@type": "WebPage",
                "@id": f"{url}#page",
                "url": url,
                "name": name,
                "description": description,
                "inLanguage": "en",
                "isPartOf": {"@id": f"{origin}/#website"},
            },
            breadcrumb_node(crumbs),
        ],
    })


def collection_jsonld(origin, url, name, description) -> str:
    return jsonld_script({
        "@context": "https://schema.org",
        "@graph": [
            {
                "@type": "CollectionPage",
                "@id": f"{url}#page",
                "url": url,
                "name": name,
                "description": description,
                "inLanguage": "en",
                "isPartOf": {"@id": f"{origin}/#website"},
            },
            breadcrumb_node([("Home", f"{origin}/"), ("Guides", url)]),
        ],
    })


def related_posts(post, posts, limit: int = 3):
    """2-3 posts sharing the most tags with this one; newest as fallback."""
    tags = {t.strip().lower() for t in post.get("tags", []) if t.strip()}
    scored = []
    for p in posts:
        if p["slug"] == post["slug"]:
            continue
        p_tags = {t.strip().lower() for t in p.get("tags", []) if t.strip()}
        scored.append((len(tags & p_tags), p.get("date", ""), p["slug"], p))
    scored.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
    picks = [x[3] for x in scored if x[0] > 0][:limit]
    if len(picks) < 2:
        for x in scored:
            if len(picks) >= 2:
                break
            if all(x[3]["slug"] != y["slug"] for y in picks):
                picks.append(x[3])
    return picks


def post_card(post, site):
    tags = "".join(f'<span class="tag">{html.escape(t)}</span>' for t in post.get("tags", []))
    return f"""
      <article class="card">
        <a class="card-link" href="/blog/{post['slug']}/">
          <p class="card-meta"><time datetime="{post.get('date','')}">{pretty_date(post.get('date',''))}</time> · {reading_time(post['body'])} min read</p>
          <h3>{html.escape(post['title'])}</h3>
          <p>{html.escape(post.get('description',''))}</p>
          <span class="card-more">Read the guide →</span>
        </a>
        <p class="tags">{tags}</p>
      </article>"""


def ebook_callout(site):
    """Post-end callout for the site's companion ebook.

    Rendered only when site.json carries an "ebook" object, so sites without
    a matching book never show a card. Payhip is the primary button; a Gumroad
    alternative is shown only when the book carries a Gumroad URL (the books
    published on Payhip alone have no gumroad key).
    """
    book = site.get("ebook")
    if not book:
        return ""
    esc = html.escape
    specs = "".join(f"<li>{esc(s)}</li>" for s in book.get("specs", []))
    specs_html = f'\n        <ul class="ebook-specs">{specs}</ul>' if specs else ""
    price = book.get("price", "")
    label = book.get("payhip_label") or (f"Buy on Payhip ({price})" if price else "Buy on Payhip")
    alt_html = ""
    if book.get("gumroad"):
        alt_html = (
            f'\n          <a class="ebook-alt" href="{esc(book["gumroad"], quote=True)}" rel="noopener">Also on Gumroad</a>'
        )
    note = book.get("note", "")
    note_html = f'\n        <p class="ebook-note">{esc(note)}</p>' if note else ""
    return f"""
      <aside class="ebook-callout" aria-label="Companion ebook">
        <p class="ebook-kicker">{esc(book.get('kicker', 'Companion ebook'))}</p>
        <h2 class="ebook-title">{esc(book['title'])}</h2>
        <p class="ebook-blurb">{esc(book.get('blurb', ''))}</p>{specs_html}
        <p class="ebook-actions">
          <a class="button ebook-buy" href="{esc(book['payhip'], quote=True)}" rel="noopener">{esc(label)}</a>{alt_html}
        </p>{note_html}
      </aside>"""




def post_card(post, site):
    tags = "".join(f'<span class="tag">{html.escape(t)}</span>' for t in post.get("tags", []))
    return f"""
      <article class="card">
        <a class="card-link" href="/blog/{post['slug']}/">
          <p class="card-meta"><time datetime="{post.get('date','')}">{pretty_date(post.get('date',''))}</time> · {reading_time(post['body'])} min read</p>
          <h3>{html.escape(post['title'])}</h3>
          <p>{html.escape(post.get('description',''))}</p>
          <span class="card-more">Read the guide →</span>
        </a>
        <p class="tags">{tags}</p>
      </article>"""


def ebook_callout(site):
    """Post-end callout for the site's companion ebook.

    Rendered only when site.json carries an "ebook" object, so a site without
    a matching book never shows a card. Payhip is the primary button; a Gumroad
    alternative is shown only when the book carries a Gumroad URL (the books
    published on Payhip alone have no gumroad key).
    """
    book = site.get("ebook")
    if not book:
        return ""
    esc = html.escape
    specs = "".join(f"<li>{esc(s)}</li>" for s in book.get("specs", []))
    specs_html = f'\n        <ul class="ebook-specs">{specs}</ul>' if specs else ""
    price = book.get("price", "")
    label = book.get("payhip_label") or (f"Buy on Payhip ({price})" if price else "Buy on Payhip")
    alt_html = ""
    if book.get("gumroad"):
        alt_html = (
            f'\n          <a class="ebook-alt" href="{esc(book["gumroad"], quote=True)}" rel="noopener">Also on Gumroad</a>'
        )
    note = book.get("note", "")
    note_html = f'\n        <p class="ebook-note">{esc(note)}</p>' if note else ""
    return f"""
      <aside class="ebook-callout" aria-label="Companion ebook">
        <p class="ebook-kicker">{esc(book.get('kicker', 'Companion ebook'))}</p>
        <h2 class="ebook-title">{esc(book['title'])}</h2>
        <p class="ebook-blurb">{esc(book.get('blurb', ''))}</p>{specs_html}
        <p class="ebook-actions">
          <a class="button ebook-buy" href="{esc(book['payhip'], quote=True)}" rel="noopener">{esc(label)}</a>{alt_html}
        </p>{note_html}
      </aside>"""


# --------------------------------------------------------------------------- #
# Build
# --------------------------------------------------------------------------- #

ROOT_REL = re.compile(r'(\b(?:href|src)=")/(?!/)')


def prefix_base(document: str, base: str) -> str:
    """Prefix every root-relative href/src with the GitHub Pages base path."""
    if not base:
        return document
    return ROOT_REL.sub(lambda m: m.group(1) + base + "/", document)


def build():
    site = json.loads((ROOT / "site.json").read_text(encoding="utf-8"))
    base = "/" + site.get("base_path", "").strip("/") if site.get("base_path") else ""
    base_tpl = (THEME / "base.html").read_text(encoding="utf-8")
    domain = site["domain"].rstrip("/")
    origin = f"https://{domain}"
    pages = load_docs(CONTENT / "pages")
    posts = load_docs(CONTENT / "posts")
    posts.sort(key=lambda p: p.get("date", ""), reverse=True)

    if DIST.exists():
        shutil.rmtree(DIST)
    DIST.mkdir(parents=True)

    def write(path: Path, content: str):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(prefix_base(content, base), encoding="utf-8")

    shutil.copytree(THEME / "assets", DIST / "assets")
    if (ROOT / "static").exists():
        shutil.copytree(ROOT / "static", DIST, dirs_exist_ok=True)
    (DIST / ".nojekyll").write_text("", encoding="utf-8")

    colors = site.get("colors", {})
    vars_css = "\n".join(f"  --{k.replace('_', '-')}: {v};" for k, v in colors.items())
    write(DIST / "assets" / "theme.css", f":root {{\n{vars_css}\n}}\n")

    initials = site.get("initials") or "".join(w[0] for w in site["name"].split()[:2]).upper()
    accent = colors.get("accent", "#1b4d3e")
    write(
        DIST / "assets" / "favicon.svg",
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" role="img" aria-label="{} logo">'
        '<rect width="64" height="64" rx="14" fill="{}"/>'
        '<text x="32" y="41" text-anchor="middle" font-family="Georgia,Times,serif" font-size="21" '
        'font-weight="700" fill="#ffffff">{}</text></svg>\n'.format(html.escape(site["name"]), accent, html.escape(initials)),
    )

    og_image = f"{origin}/og-image.png"
    og_image_alt = site.get("og_image_alt") or f"{site['name']} — {site['tagline']}"

    common = {
        "SITE_NAME": site["name"],
        "SITE_TITLE": site["title"],
        "SITE_DOMAIN": domain,
        "SITE_ORIGIN": origin,
        "TAGLINE": site["tagline"],
        "SITE_DESCRIPTION": site["description"],
        "AUTHOR": site["author"],
        "EMAIL": site["email"],
        "YEAR": str(date.today().year),
        "LOGO": site.get("logo_text", site["name"]),
        "FOOTER_NOTE": site.get("footer_note", ""),
        "NAV": nav_html(site),
        "EXTRA_HEAD": site.get("extra_head", ""),
        # SEO: robots default, social image, empty JSON-LD unless a page sets it
        "ROBOTS": DEFAULT_ROBOTS,
        "OG_IMAGE": html.escape(og_image, quote=True),
        "OG_IMAGE_ALT": html.escape(og_image_alt, quote=True),
        "JSONLD": "",
    }

    # ---- home ----
    home_extras = (CONTENT / "home.md").read_text(encoding="utf-8") if (CONTENT / "home.md").exists() else ""
    latest = "\n".join(post_card(p, site) for p in posts[:6])
    home_body = markdown(home_extras) if home_extras else ""
    home_content = f"""
    <section class="hero">
      <p class="eyebrow">{html.escape(site['eyebrow'])}</p>
      <h1>{html.escape(site['headline'])}</h1>
      <p class="lede">{html.escape(site['subheadline'])}</p>
      <p class="hero-actions"><a class="button" href="/blog/">Browse the guides</a> <a class="button ghost" href="/about/">About this site</a></p>
    </section>
    {home_body}
    <section class="section">
      <div class="section-head"><h2>Latest guides</h2><a class="section-link" href="/blog/">All articles →</a></div>
      <div class="grid">
      {latest}
      </div>
    </section>"""
    home_title = _smart_trim(site["title"], TITLE_LIMIT)
    home_desc = _smart_description(site["description"], DESC_LIMIT)
    write(
        DIST / "index.html",
        fill(
            base_tpl,
            dict(
                common,
                TITLE=html.escape(home_title, quote=True),
                DESCRIPTION=html.escape(home_desc, quote=True),
                CANONICAL=origin + "/",
                OG_TYPE="website",
                PAGE_TITLE=html.escape(site.get("headline", site["title"]), quote=True),
                CONTENT=home_content,
                BODY_CLASS="home",
                NAV=nav_html(site, "/"),
                JSONLD=home_jsonld(site, origin),
            ),
        ),
    )

    # ---- posts index ----
    all_posts = "\n".join(post_card(p, site) for p in posts)
    blog_raw_title = site.get("blog_title") or "All guides"
    blog_title = page_title(blog_raw_title, site)
    blog_desc = _smart_description(
        site.get("blog_description") or f"Every guide published on {site['name']}, newest first — each one checked against official sources and dated.",
        DESC_LIMIT,
    )
    write(
        DIST / "blog" / "index.html",
        fill(
            base_tpl,
            dict(
                common,
                TITLE=html.escape(blog_title, quote=True),
                DESCRIPTION=html.escape(blog_desc, quote=True),
                CANONICAL=origin + "/blog/",
                OG_TYPE="website",
                PAGE_TITLE="All guides",
                CONTENT=f"""
    <section class="page-head">
      <h1>All guides</h1>
      <p class="lede">Every article we have published, newest first.</p>
    </section>
    <div class="grid">
    {all_posts}
    </div>""",
                BODY_CLASS="blog",
                NAV=nav_html(site, "/blog/"),
                JSONLD=collection_jsonld(origin, origin + "/blog/", blog_title, blog_desc),
            ),
        ),
    )

    # ---- individual posts ----
    for idx, post in enumerate(posts):
        tags = "".join(f'<span class="tag">{html.escape(t)}</span>' for t in post.get("tags", []))
        related = related_posts(post, posts, 3)
        related_html = ""
        if related:
            related_html = (
                '<aside class="related"><h2>Keep reading</h2><ul>'
                + "".join(
                    f'<li><a href="/blog/{p["slug"]}/">{html.escape(p.get("seo_title") or _smart_trim(p["title"], 70))}</a></li>'
                    for p in related
                )
                + "</ul></aside>"
            )
        ebook_html = ebook_callout(site)
        content = f"""
    <article class="post">
      <header class="post-head">
        <p class="post-meta"><time datetime="{post.get('date','')}">{pretty_date(post.get('date',''))}</time> · {reading_time(post['body'])} min read</p>
        <h1>{html.escape(post['title'])}</h1>
        <p class="lede">{html.escape(post.get('description',''))}</p>
        <p class="tags">{tags}</p>
      </header>
      <div class="prose">
      {markdown(post['body'])}
      </div>
      {ebook_html}{related_html}
      <p class="disclosure-note">{site.get('disclosure_short','')}</p>
    </article>"""
        post_url = f"{origin}/blog/{post['slug']}/"
        post_headline = _smart_trim(post.get("seo_title") or post["title"], HEADLINE_LIMIT)
        post_desc = page_description(post, site)
        post_title = page_title(post.get("seo_title") or post["title"], site)
        write(
            DIST / "blog" / post["slug"] / "index.html",
            fill(
                base_tpl,
                dict(
                    common,
                    TITLE=html.escape(post_title, quote=True),
                    DESCRIPTION=html.escape(post_desc, quote=True),
                    CANONICAL=post_url,
                    OG_TYPE="article",
                    PAGE_TITLE=html.escape(post_headline, quote=True),
                    CONTENT=content,
                    BODY_CLASS="post",
                    NAV=nav_html(site, "/blog/"),
                    JSONLD=post_jsonld(site, origin, post, post_url, post_headline, post_desc, og_image),
                ),
            ),
        )

    # ---- static pages ----
    for page in pages:
        page_url = f"{origin}/{page['slug']}/"
        page_title_val = page_title(page["title"], site)
        page_desc_val = page_description(page, site)
        write(
            DIST / page["slug"] / "index.html",
            fill(
                base_tpl,
                dict(
                    common,
                    TITLE=html.escape(page_title_val, quote=True),
                    DESCRIPTION=html.escape(page_desc_val, quote=True),
                    CANONICAL=page_url,
                    OG_TYPE="website",
                    PAGE_TITLE=html.escape(page["title"], quote=True),
                    CONTENT=f"""
    <section class="page-head">
      <h1>{html.escape(page['title'])}</h1>
    </section>
    <div class="prose">
    {markdown(page['body'])}
    </div>""",
                    BODY_CLASS="page",
                    NAV=nav_html(site, f"/{page['slug']}/"),
                    JSONLD=page_jsonld(
                        origin,
                        page_url,
                        _smart_trim(page["title"], HEADLINE_LIMIT),
                        page_desc_val,
                        [("Home", f"{origin}/"), (page["title"], page_url)],
                    ),
                ),
            ),
        )

    # ---- 404 ----
    write(
        DIST / "404.html",
        fill(
            base_tpl,
            dict(
                common,
                TITLE=html.escape(page_title("Page not found", site), quote=True),
                DESCRIPTION="That page does not exist.",
                CANONICAL=origin + "/404.html",
                OG_TYPE="website",
                PAGE_TITLE="Page not found",
                ROBOTS="noindex, follow",
                CONTENT="""
    <section class="page-head">
      <h1>This page has moved on</h1>
      <p class="lede">The address you followed is not on this site. Try the guides index or head back home.</p>
      <p class="hero-actions"><a class="button" href="/">Home</a> <a class="button ghost" href="/blog/">All guides</a></p>
    </section>""",
                BODY_CLASS="page",
                NAV=nav_html(site, ""),
            ),
        ),
    )

    # ---- sitemap ----
    latest_date = posts[0].get("date", "") if posts else ""
    urls = [(origin + "/", "1.0", latest_date), (origin + "/blog/", "0.8", latest_date)]
    for page in pages:
        urls.append((f"{origin}/{page['slug']}/", "0.6", page.get("date") or page.get("updated") or ""))
    for post in posts:
        urls.append((f"{origin}/blog/{post['slug']}/", "0.9", post.get("date", "")))
    sitemap = ['<?xml version="1.0" encoding="UTF-8"?>', '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    for loc, priority, lastmod in urls:
        lastmod_xml = f"<lastmod>{lastmod}</lastmod>" if lastmod else ""
        sitemap.append(f"  <url><loc>{loc}</loc>{lastmod_xml}<changefreq>weekly</changefreq><priority>{priority}</priority></url>")
    sitemap.append("</urlset>")
    write(DIST / "sitemap.xml", "\n".join(sitemap) + "\n")

    # ---- robots ----
    write(
        DIST / "robots.txt",
        "User-agent: *\nAllow: /\n\n" f"Sitemap: {origin}/sitemap.xml\n",
    )

    # ---- RSS ----
    items = []
    for post in posts[:20]:
        items.append(
            f"""    <item>
      <title>{html.escape(post['title'])}</title>
      <link>{origin}/blog/{post['slug']}/</link>
      <guid>{origin}/blog/{post['slug']}/</guid>
      <pubDate>{post.get('date','')}</pubDate>
      <description>{html.escape(post.get('description',''))}</description>
    </item>"""
        )
    write(
        DIST / "feed.xml",
        f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>{html.escape(site['title'])}</title>
    <link>{origin}/</link>
    <description>{html.escape(site['description'])}</description>
    <language>en</language>
{chr(10).join(items)}
  </channel>
</rss>
""",
    )

    print(f"built {site['name']}: {len(posts)} posts, {len(pages)} pages -> {DIST} (base {base or '/'})")


if __name__ == "__main__":
    try:
        build()
    except Exception as exc:  # noqa: BLE001
        print(f"build failed: {exc}", file=sys.stderr)
        raise
