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
    write(
        DIST / "index.html",
        fill(
            base_tpl,
            dict(
                common,
                TITLE=site["title"],
                DESCRIPTION=site["description"],
                CANONICAL=origin + "/",
                OG_TYPE="website",
                PAGE_TITLE=site.get("headline", site["title"]),
                CONTENT=home_content,
                BODY_CLASS="home",
                NAV=nav_html(site, "/"),
            ),
        ),
    )

    # ---- posts index ----
    all_posts = "\n".join(post_card(p, site) for p in posts)
    write(
        DIST / "blog" / "index.html",
        fill(
            base_tpl,
            dict(
                common,
                TITLE=f"All guides | {site['title']}",
                DESCRIPTION=f"Every guide published on {site['name']}.",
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
            ),
        ),
    )

    # ---- individual posts ----
    for idx, post in enumerate(posts):
        tags = "".join(f'<span class="tag">{html.escape(t)}</span>' for t in post.get("tags", []))
        related = [p for p in posts if p["slug"] != post["slug"]][:2]
        related_html = ""
        if related:
            related_html = (
                '<aside class="related"><h2>Keep reading</h2><ul>'
                + "".join(f'<li><a href="/blog/{p["slug"]}/">{html.escape(p["title"])}</a></li>' for p in related)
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
        write(
            DIST / "blog" / post["slug"] / "index.html",
            fill(
                base_tpl,
                dict(
                    common,
                    TITLE=f"{post['title']} | {site['title']}",
                    DESCRIPTION=post.get("description", site["description"]),
                    CANONICAL=f"{origin}/blog/{post['slug']}/",
                    OG_TYPE="article",
                    PAGE_TITLE=post["title"],
                    CONTENT=content,
                    BODY_CLASS="post",
                    NAV=nav_html(site, "/blog/"),
                ),
            ),
        )

    # ---- static pages ----
    for page in pages:
        write(
            DIST / page["slug"] / "index.html",
            fill(
                base_tpl,
                dict(
                    common,
                    TITLE=f"{page['title']} | {site['title']}",
                    DESCRIPTION=page.get("description", site["description"]),
                    CANONICAL=f"{origin}/{page['slug']}/",
                    OG_TYPE="website",
                    PAGE_TITLE=page["title"],
                    CONTENT=f"""
    <section class="page-head">
      <h1>{html.escape(page['title'])}</h1>
    </section>
    <div class="prose">
    {markdown(page['body'])}
    </div>""",
                    BODY_CLASS="page",
                    NAV=nav_html(site, f"/{page['slug']}/"),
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
                TITLE=f"Page not found | {site['title']}",
                DESCRIPTION="That page does not exist.",
                CANONICAL=origin + "/404.html",
                OG_TYPE="website",
                PAGE_TITLE="Page not found",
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
    urls = [(origin + "/", "1.0"), (origin + "/blog/", "0.8")]
    for page in pages:
        urls.append((f"{origin}/{page['slug']}/", "0.6"))
    for post in posts:
        urls.append((f"{origin}/blog/{post['slug']}/", "0.9"))
    sitemap = ['<?xml version="1.0" encoding="UTF-8"?>', '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    for loc, priority in urls:
        sitemap.append(f"  <url><loc>{loc}</loc><changefreq>weekly</changefreq><priority>{priority}</priority></url>")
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
