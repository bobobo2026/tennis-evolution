#!/usr/bin/env python3
"""Validate static site SEO/GEO invariants: sitemap, hreflang symmetry, canonicals,
JSON-LD/FAQPage sync, internal links, verification metas, robots.txt and _headers."""

from __future__ import annotations

import html
import json
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

SITE_ORIGIN = "https://tennis-evolution.pages.dev"
GOOGLE_VERIFY = "H6fHbKiQbid4d66Bje9ZLJmSi1JFiVIyOr3LYJg5z9U"
BING_VERIFY = "411B14DBC28133618DA8509306435292"

FAQ_REQUIRED = {
    "index.html",
    "zh/index.html",
    "guides/ai-agent-tennis-highlights/index.html",
    "guides/best-tennis-highlight-apps/index.html",
    "guides/ffmpeg-concat-audio-desync/index.html",
    "guides/ffmpeg-iphone-hdr-hlg/index.html",
    "guides/ffmpeg-lossless-trim-iphone-video/index.html",
    "guides/iphone-tennis-highlight-video/index.html",
    "compare/swingvision/index.html",
    "compare/tennis-cut/index.html",
    "zh/guides/ai-agent-jian-wangqiu/index.html",
    "zh/guides/wangqiu-jijin-app-duibi/index.html",
    "zh/guides/wangqiu-jijin-zidong-jianji/index.html",
}

GUIDE_AND_COMPARE = FAQ_REQUIRED - {"index.html", "zh/index.html"}
NON_INDEXABLE = {"404.html", "thanks/index.html", "zh/thanks/index.html"}


def rel_to_url(rel: str) -> str:
    if rel == "index.html":
        return f"{SITE_ORIGIN}/"
    if rel.endswith("/index.html"):
        return f"{SITE_ORIGIN}/{rel[: -len('index.html')]}"
    return f"{SITE_ORIGIN}/{rel}"


def url_to_rel(url: str) -> str:
    path = url.removeprefix(SITE_ORIGIN)
    if path == "/":
        return "index.html"
    if path.endswith("/"):
        return f"{path.lstrip('/')}index.html"
    return path.lstrip("/")


def validate(site_dir: Path) -> list[str]:
    errors: list[str] = []

    def fail(msg: str) -> None:
        errors.append(msg)

    # 1. Verification metas on homepage
    home_html = (site_dir / "index.html").read_text(encoding="utf-8")
    if f'name="google-site-verification" content="{GOOGLE_VERIFY}"' not in home_html:
        fail("index.html missing or modified google-site-verification meta")
    if f'name="msvalidate.01" content="{BING_VERIFY}"' not in home_html:
        fail("index.html missing or modified msvalidate.01 meta")

    # 2. 404.html, robots.txt, _headers
    p404 = site_dir / "404.html"
    if not p404.exists():
        fail("Missing site/404.html (required to disable Cloudflare Pages SPA fallback)")
    elif "noindex" not in p404.read_text(encoding="utf-8"):
        fail("site/404.html must include noindex robots meta")

    robots = (site_dir / "robots.txt").read_text(encoding="utf-8")
    if f"Sitemap: {SITE_ORIGIN}/sitemap.xml" not in robots:
        fail("robots.txt missing canonical Sitemap line")
    if robots.count("Disallow: /zh/thanks/") < 2:
        fail("robots.txt should disallow /zh/thanks/ in both default and AI bot blocks")

    headers = (site_dir / "_headers").read_text(encoding="utf-8")
    if "Content-Type: application/xml; charset=utf-8" not in headers:
        fail("_headers missing explicit UTF-8 XML Content-Type for /sitemap.xml")

    # 3. Parse sitemap.xml
    sm_raw = (site_dir / "sitemap.xml").read_bytes()
    if sm_raw.startswith(b"\xef\xbb\xbf"):
        fail("sitemap.xml must not start with UTF-8 BOM")
    sm_root = ET.fromstring(sm_raw)
    ns = {
        "sm": "http://www.sitemaps.org/schemas/sitemap/0.9",
        "xhtml": "http://www.w3.org/1999/xhtml",
    }
    sm_urls: dict[str, set[tuple[str, str]]] = {}
    for u in sm_root.findall("sm:url", ns):
        loc_el = u.find("sm:loc", ns)
        if loc_el is None or not loc_el.text:
            fail("sitemap.xml has <url> without <loc>")
            continue
        loc = loc_el.text.strip()
        if loc in sm_urls:
            fail(f"Duplicate URL in sitemap.xml: {loc}")
        alts = {
            (a.attrib["hreflang"], a.attrib["href"])
            for a in u.findall("xhtml:link", ns)
            if a.attrib.get("rel") == "alternate"
        }
        sm_urls[loc] = alts
        target = site_dir / url_to_rel(loc)
        if not target.exists():
            fail(f"sitemap.xml URL does not map to file: {loc} -> {target}")

    # Verify hreflang symmetry inside sitemap.xml
    for loc, alts in sm_urls.items():
        if not alts:
            continue
        langs = {lang for lang, _ in alts}
        if "x-default" not in langs:
            fail(f"sitemap.xml hreflang missing x-default on {loc}")
        for _, target_url in alts:
            if target_url not in sm_urls:
                fail(f"sitemap.xml hreflang target missing from urlset: {target_url}")
            elif sm_urls[target_url] != alts:
                fail(f"sitemap.xml hreflang mismatch between {loc} and {target_url}")

    # 4. Validate every HTML file
    all_html = sorted(p.relative_to(site_dir).as_posix() for p in site_dir.rglob("*.html"))
    indexable = [rel for rel in all_html if rel not in NON_INDEXABLE]
    expected_sm = {rel_to_url(rel) for rel in indexable}
    if set(sm_urls) != expected_sm:
        missing = expected_sm - set(sm_urls)
        extra = set(sm_urls) - expected_sm
        if missing:
            fail(f"Indexable pages missing from sitemap.xml: {sorted(missing)}")
        if extra:
            fail(f"Unexpected URLs in sitemap.xml: {sorted(extra)}")

    for rel in all_html:
        txt = (site_dir / rel).read_text(encoding="utf-8")
        # Relative assets check
        bad_rel = re.findall(
            r'(?:src|poster|data-src-[a-z]+|data-poster-[a-z]+)=["\'](assets/[^"\']+)["\']', txt
        )
        if bad_rel:
            fail(f"{rel}: found relative asset paths (use /assets/...): {bad_rel}")

        # Internal link/src target check
        for attr_val in re.findall(r'(?:href|src|poster)=["\'](/[^"\']*)["\']', txt):
            path_part = attr_val.split("#", 1)[0].split("?", 1)[0]
            if not path_part or path_part.startswith("/api/"):
                continue
            if path_part == "/":
                target = site_dir / "index.html"
            elif path_part.endswith("/"):
                target = site_dir / path_part.lstrip("/") / "index.html"
            else:
                target = site_dir / path_part.lstrip("/")
            if not target.exists():
                fail(f"{rel}: broken internal link/asset {attr_val} -> {target}")

        if rel in NON_INDEXABLE:
            continue

        # Single title, description, canonical
        titles = re.findall(r"<title>(.*?)</title>", txt, re.S)
        if len(titles) != 1 or not titles[0].strip():
            fail(f"{rel}: expected exactly 1 non-empty <title>, got {len(titles)}")

        descs = re.findall(
            r'<meta[^>]+name=["\']description["\'][^>]+content=["\']([^"\']*)["\']', txt
        )
        if len(descs) != 1 or not descs[0].strip():
            fail(f"{rel}: expected exactly 1 non-empty meta description, got {len(descs)}")

        canons = re.findall(r'<link[^>]+rel=["\']canonical["\'][^>]+href=["\']([^"\']*)["\']', txt)
        expected_url = rel_to_url(rel)
        if canons != [expected_url]:
            fail(f"{rel}: canonical {canons} != expected [{expected_url}]")

        # HTML hreflang matches sitemap.xml
        head = txt.split("</head>", 1)[0]
        html_alts = set(
            re.findall(
                r'<link[^>]+rel=["\']alternate["\'][^>]+hreflang=["\']([^"\']+)["\'][^>]+href=["\']([^"\']+)["\']',
                head,
            )
        )
        if html_alts != sm_urls.get(expected_url, set()):
            fail(
                f"{rel}: HTML hreflang {html_alts} != sitemap hreflang {sm_urls.get(expected_url)}"
            )

        # JSON-LD checks
        blocks = re.findall(
            r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', txt, re.S
        )
        if not blocks:
            fail(f"{rel}: missing JSON-LD structured data")
            continue
        graph_nodes: list[dict] = []
        for raw in blocks:
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError as exc:
                fail(f"{rel}: invalid JSON-LD: {exc}")
                continue
            if isinstance(obj, dict) and "@graph" in obj:
                graph_nodes.extend(n for n in obj["@graph"] if isinstance(n, dict))
            elif isinstance(obj, list):
                graph_nodes.extend(n for n in obj if isinstance(n, dict))
            elif isinstance(obj, dict):
                graph_nodes.append(obj)

        types = [n.get("@type") for n in graph_nodes]
        if rel in FAQ_REQUIRED:
            faq_nodes = [n for n in graph_nodes if n.get("@type") == "FAQPage"]
            if len(faq_nodes) != 1:
                fail(f"{rel}: expected exactly 1 FAQPage JSON-LD node, found {len(faq_nodes)}")
            else:
                entities = faq_nodes[0].get("mainEntity") or []
                if len(entities) < 3:
                    fail(f"{rel}: FAQPage has fewer than 3 questions ({len(entities)})")
                schema_qs = []
                for q in entities:
                    name = (q.get("name") or "").strip()
                    ans = ((q.get("acceptedAnswer") or {}).get("text") or "").strip()
                    if not name or not ans:
                        fail(f"{rel}: empty FAQ question or answer in JSON-LD")
                    if "`" in ans:
                        fail(f"{rel}: raw markdown backtick in FAQ JSON-LD answer: {name}")
                    schema_qs.append(name)
                html_qs = [
                    html.unescape(re.sub(r"<[^>]+>", "", m)).strip()
                    for m in re.findall(r'<span class="faq-q">(.*?)</span>', txt, re.S)
                ]
                if schema_qs != html_qs:
                    fail(
                        f"{rel}: FAQPage JSON-LD questions != HTML faq-q ({len(schema_qs)} vs {len(html_qs)})"
                    )
                for ans_html in re.findall(r'<div class="faq-a">(.*?)</div>', txt, re.S):
                    if "`" in ans_html:
                        fail(f"{rel}: raw markdown backtick in HTML faq-a")

        if rel in ("guides/index.html", "zh/guides/index.html"):
            if "CollectionPage" not in types or "BreadcrumbList" not in types:
                fail(f"{rel}: hub page missing CollectionPage or BreadcrumbList JSON-LD")

        if rel in GUIDE_AND_COMPARE:
            body = txt.split("<main", 1)[1] if "<main" in txt else txt
            peer_links = {
                href
                for href in re.findall(r'href="(/[^"#]*)"', body)
                if (
                    href.startswith("/guides/")
                    or href.startswith("/compare/")
                    or href.startswith("/zh/guides/")
                )
                and href not in ("/guides/", "/zh/guides/", "/" + rel.removesuffix("index.html"))
            }
            if len(peer_links) < 4:
                fail(
                    f"{rel}: expected >=4 peer guide/compare cross-links, found {len(peer_links)}: {sorted(peer_links)}"
                )

    return errors


def main() -> int:
    site_dir = (
        Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent / "site"
    )
    errs = validate(site_dir)
    if errs:
        print(f"FAIL ({len(errs)} issues):")
        for e in errs:
            print(f"  - {e}")
        return 1
    html_count = len(list(site_dir.rglob("*.html")))
    print(
        f"PASS: validated {html_count} HTML files, sitemap.xml, hreflang symmetry, JSON-LD/FAQ sync, internal links, robots.txt, _headers, verification metas."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
