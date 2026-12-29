"""公开静态页只读路由（纯新增，不覆盖任何现有接口）。

注册路径：/robots.txt、/sitemap*.xml、/og/daily.svg、
/daily/<date>/、/stock/<code>/、/guide/、/guide/<slug>/、/manual/<slug>/、/posts/<slug>/。
只从 DATA_DIR/site/public 下按固定文件名 index.html 读取已发布产物，
配合 safe_slug 校验，杜绝路径穿越与未发布内容泄漏。
"""
from __future__ import annotations

import re

from fastapi import HTTPException
from fastapi.responses import FileResponse

from data_paths import safe_slug
from site_publish import PUBLIC, SITEMAP_PARTS

PAGE_HEADERS = {"Cache-Control": "public, max-age=300"}
ASSET_HEADERS = {"Cache-Control": "public, max-age=600"}


def _file(path, media: str, headers: dict):
    try:
        real = path.resolve()
        real.relative_to(PUBLIC.resolve())
    except (ValueError, OSError):
        raise HTTPException(404, "页面不存在")
    if not real.is_file():
        raise HTTPException(404, "页面不存在")
    return FileResponse(real, media_type=media, headers=headers)


def _page(sec: str, slug: str):
    try:
        s = safe_slug(slug, "页面标识")
    except ValueError:
        raise HTTPException(404, "页面不存在")
    return _file(PUBLIC / sec / s / "index.html", "text/html; charset=utf-8", PAGE_HEADERS)


def mount(app) -> None:
    """向现有 FastAPI app 追加只读路由；一行调用，不改根路径与 UA 切换。"""
    def robots():
        return _file(PUBLIC / "robots.txt", "text/plain; charset=utf-8", ASSET_HEADERS)

    def sitemap_index():
        return _file(PUBLIC / "sitemap.xml", "application/xml; charset=utf-8", ASSET_HEADERS)

    def sitemap_part(part: str):
        if part not in SITEMAP_PARTS:
            raise HTTPException(404, "页面不存在")
        return _file(PUBLIC / f"sitemap-{part}.xml", "application/xml; charset=utf-8", ASSET_HEADERS)

    def og_daily():
        return _file(PUBLIC / "og" / "daily.svg", "image/svg+xml", ASSET_HEADERS)

    def og_asset(asset: str):
        if not re.fullmatch(r"daily(?:-\d{4}-\d{2}-\d{2})?\.png", asset):
            raise HTTPException(404, "页面不存在")
        return _file(PUBLIC / "og" / asset, "image/png", ASSET_HEADERS)

    def daily(date: str):
        return _page("daily", date)

    def stock(code: str):
        return _page("stock", code)

    def guide_index():
        return _file(PUBLIC / "guide" / "index.html", "text/html; charset=utf-8", PAGE_HEADERS)

    def guide(slug: str):
        return _page("guide", slug)

    def manual(slug: str):
        return _page("manual", slug)

    def post(slug: str):
        return _page("posts", slug)

    routes = [
        ("/robots.txt", robots),
        ("/sitemap.xml", sitemap_index),
        ("/sitemap-{part}.xml", sitemap_part),
        ("/og/daily.svg", og_daily),
        ("/og/{asset}", og_asset),
        ("/daily/{date}", daily), ("/daily/{date}/", daily),
        ("/stock/{code}", stock), ("/stock/{code}/", stock),
        ("/guide", guide_index), ("/guide/", guide_index),
        ("/guide/{slug}", guide), ("/guide/{slug}/", guide),
        ("/manual/{slug}", manual), ("/manual/{slug}/", manual),
        ("/posts/{slug}", post), ("/posts/{slug}/", post),
    ]
    for path, fn in routes:
        app.add_api_route(path, fn, methods=["GET", "HEAD"], include_in_schema=False)


__all__ = ["mount"]
