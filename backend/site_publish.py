"""公开静态页的待发布区 / 原子发布 / robots 与 sitemap。

目录布局（全部位于 DATA_DIR/site 下，不对外直接挂载）：
  stage/     EOD 渲染产物，未到发布时间前不可访问
  public/    已发布页面，由 backend/static_site.py 按显式路由对外提供
  archive/   每日不可变归档（解决 focus_pool.json 每天覆盖、隔天读不到）

发布是纯文件复制 + 覆盖，不做任何删除：历史 URL 一旦公开就保持可达。
"""
from __future__ import annotations

import os
import shutil
from datetime import datetime, timezone
from pathlib import Path

from data_paths import DATA_DIR
from site_render import SITE_BASE

BASE = Path(DATA_DIR) / "site"
STAGE = BASE / "stage"
PUBLIC = BASE / "public"
ARCHIVE = BASE / "archive"

SECTIONS = ("daily", "stock", "guide", "manual", "posts", "og")
SITEMAP_PARTS = ("daily", "stock", "guide", "manual", "posts")


def write_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(content)
    os.replace(tmp, path)


def write_bytes_atomic(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "wb") as f:
        f.write(content)
    os.replace(tmp, path)


def write_json_atomic(path: Path, obj) -> None:
    import json
    write_atomic(path, json.dumps(obj, ensure_ascii=False, separators=(",", ":")))


def read_json(path: Path, default=None):
    import json
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def archive_path(date: str) -> Path:
    return ARCHIVE / f"{date}.json"


def save_archive(date: str, obj: dict) -> bool:
    """写入当天不可变归档；已存在则保持原样（同日重跑不篡改历史）。"""
    p = archive_path(date)
    if p.exists():
        return False
    write_json_atomic(p, obj)
    return True


def archive_dates() -> list[str]:
    try:
        return sorted(p.stem for p in ARCHIVE.glob("*.json")
                      if len(p.stem) == 10 and p.stem[4] == "-" and p.stem[7] == "-")
    except OSError:
        return []


def publish_sections(sections=SECTIONS, public_dir: Path | None = None) -> list[str]:
    """把 stage 下指定栏目发布到 public；返回实际写入的相对路径列表。"""
    pub = public_dir or PUBLIC
    pub.mkdir(parents=True, exist_ok=True)
    written = []
    for sec in sections:
        src = STAGE / sec
        if not src.is_dir():
            continue
        for p in sorted(src.rglob("*")):
            if p.is_file():
                rel = p.relative_to(STAGE)
                dst = pub / rel
                if dst.exists() and dst.read_bytes() == p.read_bytes():
                    continue
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(p, dst)
                written.append(rel.as_posix())
    return written


def _urls_for(public_dir: Path, sec: str) -> list[tuple[str, str]]:
    root = public_dir / sec
    if not root.is_dir():
        return []
    out = []
    for p in sorted(root.glob("*/index.html")):
        slug = p.parent.name
        stamp = datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc).strftime("%Y-%m-%d")
        out.append((f"/{sec}/{slug}/", stamp))
    return out


def build_sitemaps(public_dir: Path | None = None, base_url: str = SITE_BASE) -> list[str]:
    pub = public_dir or PUBLIC
    base = base_url.rstrip("/")
    made = []
    index_urls = []
    for sec in SITEMAP_PARTS:
        urls = _urls_for(pub, sec)
        if not urls:
            continue
        lines = ['<?xml version="1.0" encoding="UTF-8"?>',
                 '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
        for loc, lastmod in urls:
            lines.append(f"  <url><loc>{base}{loc}</loc><lastmod>{lastmod}</lastmod></url>")
        lines.append("</urlset>")
        name = f"sitemap-{sec}.xml"
        write_atomic(pub / name, "\n".join(lines) + "\n")
        made.append(name)
        index_urls.append(f"{base}/{name}")
    lines = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    for u in index_urls:
        lines.append(f"  <sitemap><loc>{u}</loc></sitemap>")
    lines.append("</sitemapindex>")
    write_atomic(pub / "sitemap.xml", "\n".join(lines) + "\n")
    made.append("sitemap.xml")
    return made


def write_robots(public_dir: Path | None = None, base_url: str = SITE_BASE) -> str:
    """生成 robots.txt：公开页全量放行，后台接口与接口文档一律禁止抓取。

    /api/* 多为仅 POST 端点，Googlebot 用 GET 抓会得到 405，在 Search Console
    里累积成「其他 4xx」噪音；/docs 与 /openapi.json 暴露全部接口清单，也是
    爬虫发现这些地址的来源，一并屏蔽。
    """
    pub = public_dir or PUBLIC
    base = base_url.rstrip("/")
    text = (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /api/\n"
        "Disallow: /docs\n"
        "Disallow: /redoc\n"
        "Disallow: /openapi.json\n"
        f"\nSitemap: {base}/sitemap.xml\n"
    )
    write_atomic(pub / "robots.txt", text)
    return text


__all__ = ["BASE", "STAGE", "PUBLIC", "ARCHIVE", "SECTIONS", "SITEMAP_PARTS",
           "write_atomic", "write_bytes_atomic", "write_json_atomic", "read_json", "archive_path",
           "save_archive", "archive_dates", "publish_sections",
           "build_sitemaps", "write_robots"]
