#!/usr/bin/env python3
import argparse
import hashlib
import json
import mimetypes
import re
import time
import uuid
from datetime import datetime
from html import unescape
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urljoin, urlparse
from urllib.request import Request, urlopen

from bs4 import BeautifulSoup

BASE_URL = "https://tebingtinggikota.go.id"
LIST_URL = f"{BASE_URL}/berita/berita-umum?page={{}}"
DETAIL_PREFIX = "/berita/berita-umum/"
NAMESPACE = uuid.UUID("14f08062-a064-4b44-850f-dd9534772af1")
CATEGORY_ID = uuid.uuid5(NAMESPACE, "taxonomy:berita-umum")
USER_AGENT = "Mozilla/5.0 (compatible; TebingTinggiArchive/1.0)"


def fetch(url, retries=4):
    for attempt in range(retries):
        try:
            with urlopen(Request(url, headers={"User-Agent": USER_AGENT}), timeout=45) as response:
                return response.read(), response.headers.get_content_type()
        except (HTTPError, URLError, TimeoutError, ConnectionError):
            if attempt == retries - 1:
                raise
            time.sleep(2 ** attempt)


def clean(value):
    return re.sub(r"\s+", " ", unescape(value or "")).strip()


def parse_date_views(text):
    match = re.search(r"(\d{2}/\d{2}/\d{4}\s+\d{2}:\d{2}:\d{2}).*?(\d+)\s+VIEWS?", text, re.I | re.S)
    if not match:
        raise ValueError(f"Tanggal/views tidak ditemukan: {text[:160]}")
    return datetime.strptime(match.group(1), "%d/%m/%Y %H:%M:%S"), int(match.group(2))


def list_urls(page):
    data, _ = fetch(LIST_URL.format(page))
    soup = BeautifulSoup(data, "html.parser")
    urls = []
    for article in soup.select("article.grve-isotope-item"):
        link = article.select_one(".grve-post-title a[href]")
        if link and link["href"].startswith(DETAIL_PREFIX):
            urls.append(urljoin(BASE_URL, link["href"]))
    return urls


def tiptap_body(article):
    nodes = []
    ignored = {"h1", "script", "style", "noscript"}
    for element in article.find_all(["p", "h2", "h3", "h4", "ul", "ol", "blockquote"], recursive=True):
        if element.find_parent(["aside", "nav", "footer"]):
            continue
        if element.name in ignored or element.find_parent(class_=re.compile(r"post-meta|comment", re.I)):
            continue
        text = clean(element.get_text(" ", strip=True))
        if not text:
            continue
        node_type = "heading" if element.name.startswith("h") else "paragraph"
        node = {"type": node_type, "content": [{"type": "text", "text": text}]}
        if node_type == "heading":
            node["attrs"] = {"level": int(element.name[1])}
        nodes.append(node)
    return {"type": "doc", "content": nodes}


def parse_detail(url):
    data, _ = fetch(url)
    soup = BeautifulSoup(data, "html.parser")
    article = soup.select_one("article.grve-single-post")
    if not article:
        raise ValueError("Konten detail tidak ditemukan")
    title_node = article.select_one("h1") or soup.select_one("h1.grve-title")
    title = clean(title_node.get_text(" ", strip=True) if title_node else "")
    published_at, views = parse_date_views(article.get_text(" ", strip=True))
    images = []
    for image in article.select("img[src]"):
        image_url = urljoin(BASE_URL, image.get("data-src") or image["src"])
        if image_url not in images:
            images.append(image_url)
    body = tiptap_body(article)
    texts = [node["content"][0]["text"] for node in body["content"] if node.get("content")]
    excerpt = clean(" ".join(texts))[:320]
    return {
        "id": str(uuid.uuid5(NAMESPACE, f"post:{url}")),
        "title": title,
        "slug": url.rstrip("/").rsplit("/", 1)[-1][:180],
        "excerpt": excerpt,
        "body": body,
        "category": "Berita Umum",
        "status": "published",
        "published_at": published_at.isoformat() + "+07:00",
        "views": views,
        "source_url": url,
        "images": images,
    }


def image_extension(url, content_type):
    suffix = Path(unquote(urlparse(url).path)).suffix.lower()
    if suffix in {".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg"}:
        return suffix
    return mimetypes.guess_extension(content_type or "") or ".bin"


def download_images(post, image_dir):
    media = []
    for index, image_url in enumerate(post["images"], 1):
        media_id = uuid.uuid5(NAMESPACE, f"media:{image_url}")
        try:
            data, content_type = fetch(quote(image_url, safe=":/%?=&"))
            if not content_type.startswith("image/"):
                raise ValueError(f"Respons bukan gambar: {content_type}")
            extension = image_extension(image_url, content_type)
            filename = f"{media_id}{extension}"
            path = image_dir / filename
            if not path.exists():
                path.write_bytes(data)
            media.append({
                "id": str(media_id),
                "original_name": Path(unquote(urlparse(image_url).path)).name or filename,
                "storage_key": f"news/import/{filename}",
                "public_url": f"/media/news/import/{filename}",
                "source_url": image_url,
                "local_path": str(path),
                "mime_type": content_type or mimetypes.guess_type(filename)[0] or "application/octet-stream",
                "size_bytes": len(data),
                "alt_text": post["title"][:250],
                "position": index,
            })
        except Exception as error:
            media.append({"source_url": image_url, "error": str(error), "position": index})
    post["media"] = media
    post["featured_media_id"] = next((item["id"] for item in media if "id" in item), None)


def sql_literal(value):
    if value is None:
        return "NULL"
    return "'" + str(value).replace("'", "''") + "'"


def make_sql(posts):
    lines = ["BEGIN;", ""]
    lines.append(
        "INSERT INTO public.news_taxonomies (id, taxonomy_type, taxonomy_key, label_id, label_en, is_active, sort_order) "
        f"VALUES ({sql_literal(CATEGORY_ID)}, 'category', 'berita-umum', 'Berita Umum', 'General News', true, 6) "
        "ON CONFLICT (taxonomy_type, taxonomy_key) DO NOTHING;"
    )
    for post in posts:
        valid_media = [item for item in post.get("media", []) if "id" in item]
        for media in valid_media:
            metadata = json.dumps({"sourceUrl": media["source_url"]}, ensure_ascii=False, separators=(",", ":"))
            lines.append(
                "INSERT INTO public.media_files (id, original_name, storage_driver, storage_key, public_url, mime_type, size_bytes, alt_text, metadata) VALUES ("
                + ", ".join(map(sql_literal, [media["id"], media["original_name"], "local", media["storage_key"], media["public_url"], media["mime_type"]]))
                + f", {media['size_bytes']}, {sql_literal(media['alt_text'])}, {sql_literal(metadata)}::jsonb) ON CONFLICT (storage_key) DO NOTHING;"
            )
        body = json.dumps(post["body"], ensure_ascii=False, separators=(",", ":"))
        seo_description = post["excerpt"][:320]
        values = [post["id"], post["title"][:180], post["slug"], post["excerpt"], body, "Berita Umum", "published", post["featured_media_id"], post["title"][:180], seo_description, post["published_at"]]
        lines.append(
            "INSERT INTO public.news_posts (id, title, slug, excerpt, body, category, status, is_featured, featured_media_id, seo_title, seo_description, published_at) VALUES ("
            + ", ".join(map(sql_literal, values[:7])) + ", false, " + ", ".join(map(sql_literal, values[7:]))
            + ") ON CONFLICT (slug) DO NOTHING;"
        )
        published_content = json.dumps({
            "body": post["body"], "slug": post["slug"],
            "cover": ({"id": post["featured_media_id"], "altText": post["title"][:250], "publicUrl": valid_media[0]["public_url"]} if valid_media else None),
            "title": post["title"], "excerpt": post["excerpt"], "seoTitle": post["title"][:180],
            "sourceId": "", "categoryId": str(CATEGORY_ID), "isFeatured": False, "seoDescription": seo_description,
        }, ensure_ascii=False, separators=(",", ":"))
        translation_id = uuid.uuid5(NAMESPACE, f"translation:{post['id']}:id")
        lines.append(
            "INSERT INTO public.news_post_translations (id, news_post_id, locale, draft_content, published_content, draft_version, published_version, published_at) VALUES ("
            + ", ".join(map(sql_literal, [translation_id, post["id"], "id", published_content, published_content]))
            + f"::jsonb, 1, 1, {sql_literal(post['published_at'])}) ON CONFLICT (news_post_id, locale) DO NOTHING;".replace(sql_literal(published_content) + "::jsonb", sql_literal(published_content) + "::jsonb", 1)
        )
        viewed_on = post["published_at"][:10]
        lines.append(
            f"INSERT INTO public.news_view_daily (news_post_id, viewed_on, view_count) VALUES ({sql_literal(post['id'])}, {sql_literal(viewed_on)}, {post['views']}) ON CONFLICT (news_post_id, viewed_on) DO NOTHING;"
        )
    lines.extend(["", "COMMIT;", ""])
    return "\n".join(lines).replace("'id', '", "'id', '", 1)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--pages", type=int, default=19)
    parser.add_argument("--delay", type=float, default=0.5)
    parser.add_argument("--output", type=Path, default=Path("output"))
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    image_dir = args.output / "images"
    image_dir.mkdir(exist_ok=True)
    errors = []
    urls = []
    for page in range(1, args.pages + 1):
        try:
            found = list_urls(page)
            urls.extend(found)
            print(f"page {page}/{args.pages}: {len(found)}")
        except Exception as error:
            errors.append({"type": "list", "page": page, "error": str(error)})
        time.sleep(args.delay)
    urls = list(dict.fromkeys(urls))
    posts = []
    for index, url in enumerate(urls, 1):
        try:
            post = parse_detail(url)
            download_images(post, image_dir)
            for media in post["media"]:
                if "error" in media:
                    errors.append({"type": "image", "post_url": url, "url": media["source_url"], "error": media["error"]})
            posts.append(post)
            print(f"detail {index}/{len(urls)}: {post['slug']}")
        except Exception as error:
            errors.append({"type": "detail", "url": url, "error": str(error)})
        time.sleep(args.delay)
    (args.output / "berita.json").write_text(json.dumps(posts, ensure_ascii=False, indent=2), encoding="utf-8")
    (args.output / "errors.json").write_text(json.dumps(errors, ensure_ascii=False, indent=2), encoding="utf-8")
    (args.output / "import.sql").write_text(make_sql(posts), encoding="utf-8")
    print(json.dumps({"pages": args.pages, "urls": len(urls), "posts": len(posts), "errors": len(errors), "images": sum(len([m for m in p.get('media', []) if 'id' in m]) for p in posts)}))


if __name__ == "__main__":
    main()
