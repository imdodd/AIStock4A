"""公开静态页纯函数渲染器（推广阶段 · 核心零依赖）。

只把 EOD 已经落盘的结果渲染成服务端写死正文的 HTML / SVG / PNG，不联网、
不读前端模板、不改动任何现有业务接口。所有页面共享同一套 SEO 头、
内联样式与免责声明，避免把服务端实现细节暴露到公开页面。
PNG 分享图用可选 Pillow 生成；缺失时自动降级 SVG，不影响 EOD 主流程。
"""
from __future__ import annotations

import html
import io
import json
import re
from datetime import datetime

SITE_NAME = "AIStock4A"
SITE_TAGLINE = "A 股温斯坦阶段与利弗莫尔关键点盘后跟踪"
SITE_KEYWORDS = ("A股,股市,股票,量化,量化选股,温斯坦阶段,利弗莫尔关键点,"
                 "板块轮动,盘后复盘,综合仓位,相似曲线,AIStock4A")
SITE_BASE = "https://www.aistock4a.online"
REPO_URL = "https://github.com/imdodd/AIStock4A"
TWITTER_SITE = ""  # 注册真实 X 账号后填 "@handle"，留空则不输出 twitter:site
DEFAULT_OG_IMAGE = "/og/daily.svg"  # build_static_site 生成 PNG 后切换为 /og/daily.png
DISCLAIMER = ("本页面为盘后历史快照回溯，非实时行情，不构成任何买卖建议或收益承诺；"
              "数据来自公开市场信息，口径与生成时间见下方说明，据此操作风险自担。")

CSS = """
/* 配色与系统主界面一致：默认暗色，light 走暖橙日间风格；红涨绿跌按 A 股口径 */
:root{--bg:#0f131b;--card:#151b26;--card2:#1a2230;--ink:#d5dbe6;--muted:#8a93a6;
--line:#232c3b;--brand:#4d8dff;--up:#e74c3c;--down:#2ecc71;--warn:#f5a623;
--soft:#1f2a3d;--softblue:#8ab6ff;--tag:#232c3b;--tagink:#c3cddd;
--topbar:#11161f;--banner:#182334;--bannerink:#93c5fd;--bannerborder:#334155;
--disclaimer:#2a2318;--disclaimerink:#fbbf24;--disclaimerborder:#5c451a;
--shade:rgba(0,0,0,.24);color-scheme:dark}
html[data-theme="light"]{--bg:#f2ede6;--card:#fff;--card2:#faf7f3;--ink:#26221e;
--muted:#7a726a;--line:#e6ddd2;--brand:#ff6b1a;--up:#e0392b;--down:#12996b;
--warn:#e08a00;--soft:#fff4eb;--softblue:#c2520a;--tag:#f3f4f6;--tagink:#374151;
--topbar:linear-gradient(100deg,#ec7240,#e05d20);--banner:#fff4eb;
--bannerink:#c2520a;--bannerborder:#fed7aa;--disclaimer:#fffbeb;
--disclaimerink:#92400e;--disclaimerborder:#fde68a;--shade:rgba(120,86,52,.08);
color-scheme:light}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.7 -apple-system,
BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif}
html[data-theme="light"] body{background-image:linear-gradient(180deg,rgba(224,93,32,.08),rgba(224,93,32,0) 56px)}
a{color:var(--brand);text-decoration:none}a:hover{text-decoration:underline}
.wrap{max-width:1500px;margin:0 auto;padding:0 24px}
header{background:var(--topbar);border-bottom:1px solid var(--line)}
html[data-theme="light"] header{border-bottom:none;box-shadow:0 2px 12px rgba(180,80,20,.16)}
.hd{display:flex;align-items:center;justify-content:space-between;gap:16px;min-height:62px}
.brand{font-weight:700;font-size:18px;letter-spacing:.02em;color:var(--ink)}
.brand small{display:block;font-weight:400;font-size:11px;color:var(--muted);letter-spacing:0}
.nav{display:flex;gap:16px;align-items:center;font-size:13px;white-space:nowrap}
html[data-theme="light"] .brand,html[data-theme="light"] .brand small{color:#fff}
html[data-theme="light"] .brand small{opacity:.9}
html[data-theme="light"] .nav a{color:rgba(255,255,255,.9)}
html[data-theme="light"] .nav a:hover{color:#fff}
.theme-switch{display:flex;gap:2px;padding:2px;background:var(--card2);
border:1px solid var(--line);border-radius:7px;flex:0 0 auto}
.theme-switch button{border:0;border-radius:5px;background:transparent;color:var(--muted);
font:12px/1 inherit;padding:5px 8px;cursor:pointer}
.theme-switch button:hover{color:var(--ink);background:rgba(77,141,255,.12)}
.theme-switch button.active{color:var(--softblue);background:rgba(77,141,255,.2);font-weight:700}
.theme-switch button:disabled{opacity:.45;cursor:not-allowed}
html[data-theme="light"] .theme-switch{background:rgba(255,255,255,.18);border-color:rgba(255,255,255,.42)}
html[data-theme="light"] .theme-switch button{color:rgba(255,255,255,.86)}
html[data-theme="light"] .theme-switch button:hover{color:#fff;background:rgba(255,255,255,.16)}
html[data-theme="light"] .theme-switch button.active{color:#c2520a;background:#fff}
.btn{display:inline-block;padding:8px 16px;border-radius:7px;background:var(--brand);
color:#fff!important;font-size:14px;font-weight:600;text-decoration:none!important}
.btn.ghost{background:var(--soft);color:var(--brand)!important}
html[data-theme="light"] .btn{background:#fff;color:#c2520a!important;box-shadow:0 2px 10px rgba(120,50,0,.22)}
html[data-theme="light"] .btn.ghost{background:rgba(255,255,255,.18);border:1px solid rgba(255,255,255,.5);
box-shadow:none;color:#fff!important}
.btn:hover{opacity:.9}
main{padding:26px 0 42px}
.banner{background:var(--banner);border:1px solid var(--bannerborder);color:var(--bannerink);border-radius:8px;
padding:10px 14px;font-size:13px;margin-bottom:20px;display:flex;justify-content:space-between;
gap:12px;align-items:center;flex-wrap:wrap}
h1{font-size:28px;line-height:1.35;margin:0 0 8px}
h2{font-size:19px;margin:30px 0 12px;padding-left:10px;border-left:3px solid var(--brand)}
h3{font-size:15px;margin:18px 0 8px}
p{margin:8px 0}
.sub{color:var(--muted);font-size:13px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:18px 20px;
margin-bottom:16px;min-width:0;overflow-x:auto;box-shadow:0 2px 12px var(--shade)}
.kpis{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin:16px 0}
.kpi{background:var(--card);border:1px solid var(--line);border-radius:9px;padding:12px 14px;
min-width:0;overflow-wrap:anywhere;box-shadow:0 2px 12px var(--shade)}
.kpi .k{font-size:12px;color:var(--muted)}.kpi .v{font-size:22px;font-weight:700;line-height:1.3;overflow-wrap:anywhere}
.kpi .d{font-size:11px;color:var(--muted)}
.up{color:var(--up)!important}.down{color:var(--down)!important}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{padding:9px 10px;border-bottom:1px solid var(--line);text-align:left}
th{color:var(--muted);font-weight:600;background:var(--card2);white-space:nowrap}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums}
.tag{display:inline-block;padding:2px 8px;border-radius:5px;font-size:12px;font-weight:600;
background:var(--tag);color:var(--tagink);white-space:nowrap}
.tag.s2{background:rgba(231,76,60,.16);color:var(--up)}.tag.s4{background:rgba(46,204,113,.16);color:var(--down)}
.tag.s1{background:rgba(245,166,35,.16);color:var(--warn)}.tag.s3{background:rgba(167,139,250,.18);color:var(--softblue)}
.bars{display:flex;flex-wrap:wrap;gap:8px;margin:10px 0}
.bar{display:flex;align-items:center;gap:6px;font-size:12px;background:var(--card2);
border:1px solid var(--line);border-radius:6px;padding:5px 9px}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:16px}
ul,ol{padding-left:22px}li{margin:6px 0}
blockquote{margin:12px 0;padding:8px 14px;border-left:3px solid var(--line);color:var(--muted)}
code{background:var(--tag);color:var(--ink);padding:1px 5px;border-radius:4px;font-size:13px}
hr{border:0;border-top:1px solid var(--line);margin:22px 0}
.note{font-size:12px;color:var(--muted)}
.disclaimer{background:var(--disclaimer);border:1px solid var(--disclaimerborder);border-radius:8px;
padding:12px 14px;font-size:13px;color:var(--disclaimerink);margin-top:24px}
footer{border-top:1px solid var(--line);background:var(--card);padding:20px 0;font-size:12px;color:var(--muted)}
.foot{display:flex;justify-content:space-between;gap:12px;flex-wrap:wrap}
svg.chart{width:100%;height:auto;display:block}
@media(max-width:720px){.kpis{grid-template-columns:repeat(2,1fr)}.grid{grid-template-columns:1fr}
h1{font-size:22px}.wrap{padding:0 14px}.hd{gap:8px}.brand small{display:none}
.nav{gap:8px;font-size:12px}.theme-switch button{padding:4px 6px}.btn{padding:6px 10px;font-size:12px}
table{font-size:12px}}
/* 文档侧栏布局：一套 DOM，窄屏折叠为顶部目录 */
.doc-layout{display:grid;grid-template-columns:248px minmax(0,1fr);gap:24px;align-items:start}
.doc-side{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 10px;
position:sticky;top:14px;max-height:calc(100vh - 28px);overflow:auto;min-width:0;
box-shadow:0 2px 12px var(--shade)}
.doc-toggle{display:none;font-weight:700;font-size:14px;padding:8px 10px;cursor:pointer;color:var(--ink)}
.doc-body{padding-top:2px}
.doc-grp{margin:0 0 10px}
.doc-grp-h{font-size:12px;font-weight:700;color:var(--muted);padding:6px 12px 4px}
.doc-item{display:block;padding:6px 12px;border-radius:6px;font-size:13px;color:var(--ink);line-height:1.45}
.doc-item:hover{background:var(--card2);color:var(--ink);text-decoration:none}
.doc-item.on{background:var(--soft);color:var(--softblue);font-weight:700;
border-left:3px solid var(--brand);padding-left:9px}
.doc-main{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:26px 32px;
min-width:0;box-shadow:0 2px 12px var(--shade)}
.doc-crumb{font-size:12px;color:var(--muted);margin-bottom:12px}
.doc-pager{display:flex;justify-content:space-between;gap:12px;border-top:1px solid var(--line);
margin-top:26px;padding-top:14px;font-size:13px}
@media(max-width:820px){.doc-layout{grid-template-columns:1fr;gap:14px}.doc-side{position:static;max-height:none}
.doc-toggle{display:block}.doc-main{padding:18px 16px}h1{font-size:22px}}
"""


def esc(v) -> str:
    return html.escape("" if v is None else str(v), quote=True)


def num(v, digits: int = 2, suffix: str = "") -> str:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return "—"
    if f != f or f in (float("inf"), float("-inf")):
        return "—"
    s = f"{f:.{digits}f}".rstrip("0").rstrip(".") if digits else f"{f:.0f}"
    return s + suffix


def cls_of(v) -> str:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return ""
    return "up" if f > 0 else ("down" if f < 0 else "")


def stage_cls(stage) -> str:
    try:
        return {1: "s1", 2: "s2", 3: "s3", 4: "s4"}.get(int(stage), "")
    except (TypeError, ValueError):
        return ""


def stage_label(stage, sub=None) -> str:
    names = {1: "S1 筑底", 2: "S2 上升", 3: "S3 顶部", 4: "S4 下跌"}
    try:
        base = names.get(int(stage), "—")
    except (TypeError, ValueError):
        base = "—"
    return f"{base} · {sub}" if sub else base


def safe_url(url: str) -> str:
    u = str(url or "").strip()
    if u.startswith(("https://", "http://", "/")) and not u.startswith("//"):
        return esc(u)
    return "#"


def _keywords(raw: str, limit: int = 12) -> str:
    """关键词去重并限长，避免堆砌；页级词优先。"""
    seen, out = set(), []
    for w in str(raw or "").split(","):
        w = w.strip()
        if w and w not in seen:
            seen.add(w)
            out.append(w)
        if len(out) >= limit:
            break
    return ",".join(out)


def seo_head(title: str, desc: str, canonical_path: str, ld: dict,
             og_type: str = "website", image_path: str = "",
             noindex: bool = False, keywords: str = "") -> str:
    image_path = image_path or DEFAULT_OG_IMAGE
    canon = SITE_BASE + canonical_path
    image = SITE_BASE + image_path
    robots = "noindex,follow" if noindex else "index,follow"
    kw = _keywords(keywords or SITE_KEYWORDS)
    is_png = image_path.lower().endswith(".png")
    tw_title = esc(title[:70])
    tw_desc = esc(desc[:200])
    tw_site = (f'<meta name="twitter:site" content="{esc(TWITTER_SITE)}">'
               if TWITTER_SITE else "")
    size_tags = ('<meta property="og:image:width" content="1200">'
                 '<meta property="og:image:height" content="630">'
                 f'<meta property="og:image:alt" content="{esc(SITE_NAME)} 每日市场阶段快照">'
                 '<meta name="twitter:image:alt" content="A 股每日市场阶段与综合仓位快照">'
                 if is_png else "")
    return (
        f'<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>{esc(title)}</title>'
        f'<meta name="description" content="{esc(desc)}">'
        f'<meta name="keywords" content="{esc(kw)}">'
        f'<meta name="robots" content="{robots}">'
        f'<link rel="canonical" href="{esc(canon)}">'
        f'<meta property="og:site_name" content="{SITE_NAME}">'
        f'<meta property="og:type" content="{esc(og_type)}">'
        f'<meta property="og:title" content="{esc(title)}">'
        f'<meta property="og:description" content="{esc(desc)}">'
        f'<meta property="og:url" content="{esc(canon)}">'
        f'<meta property="og:image" content="{esc(image)}">'
        f'<meta property="og:locale" content="zh_CN">'
        f'{size_tags}'
        f'<meta name="twitter:card" content="summary_large_image">'
        f'{tw_site}'
        f'<meta name="twitter:title" content="{tw_title}">'
        f'<meta name="twitter:description" content="{tw_desc}">'
        f'<meta name="twitter:image" content="{esc(image)}">'
        f'<script type="application/ld+json">{json.dumps(ld, ensure_ascii=False)}</script>'
        # 首屏主题：与主界面共用账号缓存，避免闪屏；匿名一律浅色。
        '<script>(function(){'
        "var key=function(){try{var d=JSON.parse(localStorage.getItem('astock_auth_v2')||'null'),"
        "u=d&&d.access_token&&d.user;return u&&(u.owner||u.username)?'astock_theme@'+String(u.owner||u.username):'';}"
        "catch(e){return '';}};"
        "var apply=function(t){document.documentElement.dataset.theme=t==='dark'?'dark':'light';};"
        "var k=key(),t='light';if(k){try{t=localStorage.getItem(k)==='dark'?'dark':'light';}catch(e){}}"
        "apply(t);window.__siteTheme={key:key,apply:apply};"
        '})();</script>'
        f'<style>{CSS}</style>'
    )


THEME_SWITCH = (
    '<div class="theme-switch" id="siteThemeSwitch" role="group" aria-label="界面风格" title="界面风格：深色 / 浅色">'
    '<button type="button" data-theme-value="dark" title="深色">深色</button>'
    '<button type="button" data-theme-value="light" title="浅色">浅色</button>'
    '</div>'
)

THEME_BIND = (
    '<script>(function(){'
    "var S=window.__siteTheme||{key:function(){return '';},apply:function(){}};"
    "var sw=document.getElementById('siteThemeSwitch');if(!sw)return;"
    "var mark=function(t){sw.querySelectorAll('[data-theme-value]').forEach(function(b){"
    "b.classList.toggle('active',b.dataset.themeValue===t);});};"
    "var authHeaders=function(){try{var d=JSON.parse(localStorage.getItem('astock_auth_v2')||'null'),"
    "tok=d&&d.access_token;return tok?{'Authorization':'Bearer '+tok}:{};}catch(e){return {};}};"
    "var lock=function(){S.apply('light');mark('light');"
    "sw.querySelectorAll('button').forEach(function(b){b.disabled=true;b.title='登录后可切换界面风格';});};"
    "var sync=function(t){if(t!=='dark'&&t!=='light')return;S.apply(t);mark(t);"
    "var k=S.key();if(k){try{localStorage.setItem(k,t);}catch(e){}}};"
    "var save=function(t){var h=authHeaders();if(!h.Authorization){lock();return;}"
    "fetch('/api/ui/theme',{method:'POST',headers:Object.assign({'Content-Type':'application/json'},h),"
    "body:JSON.stringify({theme:t})}).then(function(r){if(r.status===401)lock();}).catch(function(){});};"
    "sw.querySelectorAll('[data-theme-value]').forEach(function(b){b.addEventListener('click',function(){"
    "var t=b.dataset.themeValue==='dark'?'dark':'light';sync(t);save(t);});});"
    "fetch('/api/ui/theme',{cache:'no-store',headers:authHeaders()}).then(function(r){return r.ok?r.json():null;})"
    ".then(function(j){var d=j&&j.data;if(!d)return;"
    "if(d.anonymous){lock();}else{sync(d.theme);}}).catch(function(){});"
    '})();</script>'
)


def shell(head: str, body: str, utm: str = "static_page") -> str:
    app_url = f"/?utm_source=site&amp;utm_medium=static&amp;utm_campaign={esc(utm)}"
    return (
        '<!doctype html><html lang="zh-CN" data-theme="light"><head>' + head + '</head><body>'
        '<header><div class="wrap hd">'
        f'<div class="brand">{SITE_NAME}<small>{SITE_TAGLINE}</small></div>'
        '<nav class="nav">'
        + THEME_SWITCH +
        f'<a href="{REPO_URL}" rel="nofollow noopener" target="_blank">GitHub</a>'
        f'<a class="btn" href="{app_url}">进入完整应用</a>'
        '</nav></div></header>'
        '<main class="wrap">' + body +
        f'<div class="disclaimer"><strong>风险提示：</strong>{DISCLAIMER}</div>'
        '</main>'
        '<footer><div class="wrap foot">'
        f'<span>{SITE_NAME} · 公开历史数据存档 · 页面内容不随盘中行情变化</span>'
        f'<span><a href="{REPO_URL}" rel="nofollow noopener" target="_blank">开源项目</a></span>'
        '</div></footer>' + THEME_BIND + '</body></html>'
    )


def _front_matter(text: str) -> tuple[dict, str]:
    """读取 Markdown 顶部 YAML 风格 front matter（只支持 key: value / 列表）。"""
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", text or "", re.S)
    if not m:
        return {}, text or ""
    meta: dict = {}
    for line in m.group(1).splitlines():
        line = line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        k, v = line.split(":", 1)
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if v.startswith("[") and v.endswith("]"):
            meta[k] = [x.strip().strip('"').strip("'") for x in v[1:-1].split(",") if x.strip()]
        else:
            meta[k] = v
    return meta, m.group(2)


_INLINE_RE = re.compile(r"(\*\*[^*]+\*\*|`[^`]+`|\[[^\]]+\]\([^)]+\)|!\[[^\]]*\]\([^)]+\))")


def _inline(text: str) -> str:
    out = []
    for part in _INLINE_RE.split(text):
        if not part:
            continue
        if part.startswith("**") and part.endswith("**"):
            out.append("<strong>" + esc(part[2:-2]) + "</strong>")
        elif part.startswith("`") and part.endswith("`"):
            out.append("<code>" + esc(part[1:-1]) + "</code>")
        elif part.startswith("!["):
            m = re.match(r"!\[([^\]]*)\]\(([^)]+)\)", part)
            if m:
                out.append(f'<img src="{safe_url(m.group(2))}" alt="{esc(m.group(1))}" style="max-width:100%">')
            else:
                out.append(esc(part))
        elif part.startswith("["):
            m = re.match(r"\[([^\]]+)\]\(([^)]+)\)", part)
            if m:
                out.append(f'<a href="{safe_url(m.group(2))}" rel="nofollow noopener">{esc(m.group(1))}</a>')
            else:
                out.append(esc(part))
        else:
            out.append(esc(part))
    return "".join(out)


def md_to_html(src: str) -> str:
    """零依赖 Markdown 子集：标题/段落/列表/引用/表格/水平线/行内格式。"""
    lines = (src or "").replace("\r\n", "\n").split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        s = lines[i].rstrip()
        if not s.strip():
            i += 1
            continue
        m = re.match(r"^(#{1,4})\s+(.*)$", s)
        if m:
            lv = max(2, len(m.group(1)))  # 文章 h1 由外层输出，正文 ## 对应 h2
            out.append(f"<h{lv}>{_inline(m.group(2))}</h{lv}>")
            i += 1
            continue
        if re.match(r"^(-{3,}|\*{3,})$", s.strip()):
            out.append("<hr>")
            i += 1
            continue
        # 表格：表头 + 分隔行 + 数据行
        if "|" in s and i + 1 < len(lines) and re.match(r"^\s*\|?[\s:|-]+\|?\s*$", lines[i + 1]):
            def cells(row):
                return [c.strip() for c in row.strip().strip("|").split("|")]
            heads = cells(s)
            out.append("<table><thead><tr>" + "".join(f"<th>{_inline(c)}</th>" for c in heads) + "</tr></thead><tbody>")
            i += 2
            while i < len(lines) and "|" in lines[i] and lines[i].strip():
                out.append("<tr>" + "".join(f"<td>{_inline(c)}</td>" for c in cells(lines[i])) + "</tr>")
                i += 1
            out.append("</tbody></table>")
            continue
        if s.startswith(">"):
            buf = []
            while i < len(lines) and lines[i].lstrip().startswith(">"):
                buf.append(lines[i].lstrip()[1:].strip())
                i += 1
            out.append("<blockquote>" + _inline(" ".join(buf)) + "</blockquote>")
            continue
        if re.match(r"^\s*([-*+]|\d+\.)\s+", s):
            ordered = bool(re.match(r"^\s*\d+\.\s+", s))
            tag = "ol" if ordered else "ul"
            out.append(f"<{tag}>")
            while i < len(lines) and re.match(r"^\s*([-*+]|\d+\.)\s+", lines[i]):
                item = re.sub(r"^\s*([-*+]|\d+\.)\s+", "", lines[i])
                out.append("<li>" + _inline(item.strip()) + "</li>")
                i += 1
            out.append(f"</{tag}>")
            continue
        buf = []
        while i < len(lines) and lines[i].strip() and not re.match(
                r"^(#{1,4}\s|>|[-*+]\s|\d+\.\s|-{3,}|\*{3,})", lines[i].strip()):
            buf.append(lines[i].strip())
            i += 1
        out.append("<p>" + _inline(" ".join(buf)) + "</p>")
    return "\n".join(out)


def _line_chart(chart: dict, height: int = 230) -> str:
    """用前复权收盘画内联 SVG 走势，附 MA250 与关键点；不依赖 ECharts。"""
    dates = (chart or {}).get("dates") or []
    bars = (chart or {}).get("bars") or []
    ma250 = (chart or {}).get("ma250") or []
    pivot = (chart or {}).get("pivot_line") or []
    n = min(60, len(dates), len(bars))
    if n < 2:
        return '<p class="sub">暂无足够的历史走势数据。</p>'
    dates, bars = dates[-n:], bars[-n:]
    ma250, pivot = (ma250[-n:] if len(ma250) >= n else []), (pivot[-n:] if len(pivot) >= n else [])
    closes = [float(b[1]) for b in bars if isinstance(b, (list, tuple)) and len(b) >= 2]
    if len(closes) != n:
        return '<p class="sub">暂无足够的历史走势数据。</p>'
    vals = list(closes)
    vals += [float(x) for x in ma250 if isinstance(x, (int, float)) and x > 0]
    if not vals:
        return '<p class="sub">暂无足够的历史走势数据。</p>'
    lo, hi = min(vals), max(vals)
    pad = (hi - lo) * 0.08 or 0.05
    lo, hi = lo - pad, hi + pad
    W, H, L, R, T, B = 980, height, 52, 16, 16, 28
    def xy(idx, v):
        x = L + (W - L - R) * idx / max(1, n - 1)
        y = T + (H - T - B) * (hi - float(v)) / max(1e-9, hi - lo)
        return round(x, 1), round(y, 1)
    def path(arr):
        pts = [xy(k, v) for k, v in enumerate(arr) if isinstance(v, (int, float)) and v > 0]
        return " ".join(("M" if k == 0 else "L") + f"{x},{y}" for k, (x, y) in enumerate(pts))
    parts = [f'<svg class="chart" viewBox="0 0 {W} {H}" role="img" aria-label="前复权收盘走势">']
    for frac in (0.0, 0.5, 1.0):
        y = round(T + (H - T - B) * frac, 1)
        val = hi - (hi - lo) * frac
        parts.append(f'<line x1="{L}" y1="{y}" x2="{W-R}" y2="{y}" stroke="var(--line)" stroke-dasharray="3,3"/>')
        parts.append(f'<text x="4" y="{y+4}" font-size="11" fill="var(--muted)">{num(val)}</text>')
    if ma250 and any(isinstance(x, (int, float)) and x > 0 for x in ma250):
        parts.append(f'<path d="{path(ma250)}" fill="none" stroke="var(--muted)" stroke-width="1.3" stroke-dasharray="4,3"/>')
    if pivot and any(isinstance(x, (int, float)) and x > 0 for x in pivot):
        parts.append(f'<path d="{path(pivot)}" fill="none" stroke="var(--warn)" stroke-width="1.2" stroke-dasharray="2,3"/>')
    parts.append(f'<path d="{path(closes)}" fill="none" stroke="var(--up)" stroke-width="2"/>')
    parts.append(f'<text x="{L}" y="{H-6}" font-size="11" fill="var(--muted)">{esc(dates[0])}</text>')
    parts.append(f'<text x="{W-R}" y="{H-6}" font-size="11" fill="var(--muted)" text-anchor="end">{esc(dates[-1])}</text>')
    parts.append('</svg>')
    parts.append('<p class="note">红线：前复权收盘；虚线：250 日均线、利弗莫尔关键点。</p>')
    return "".join(parts)


def render_daily(ctx: dict) -> str:
    """每日市场级快照页：只放指数/仓位/板块分布/市场统计，不含个股名单。"""
    m = ctx.get("market") or {}
    date = ctx.get("date") or m.get("date") or ""
    sent = m.get("sentiment") or {}
    indices = m.get("indices") or []
    dist = m.get("distribution") or []
    sectors = ctx.get("sectors") or []
    sc = ctx.get("screener_stats") or {}
    sig_count = ctx.get("signals_count") or 0
    gen = ctx.get("generated_at") or m.get("generated_at") or ""
    title = f"{SITE_NAME} 每日市场快照 {date}｜A股温斯坦阶段与综合仓位"
    desc = (f"{date} A 股盘后市场级快照：四大指数阶段、综合仓位、板块阶段分布与涨跌家数，"
            "温斯坦阶段与利弗莫尔关键点口径，盘后历史回溯。")
    ld = {
        "@context": "https://schema.org", "@type": "Dataset",
        "name": f"{SITE_NAME} 每日市场快照 {date}",
        "description": desc, "datePublished": date, "dateModified": date,
        "url": SITE_BASE + f"/daily/{date}/",
        "creator": {"@type": "Organization", "name": SITE_NAME},
    }
    body = [
        f'<div class="banner"><span>公开历史快照 · 数据日 <time datetime="{esc(date)}">{esc(date)}</time>'
        f'（已收盘交易日） · 仅市场级数据</span>'
        '<a class="btn ghost" href="/?utm_source=site&amp;utm_medium=daily&amp;utm_campaign=history">查看最新交易日</a></div>',
        f'<h1>A 股每日市场快照 · {esc(date)}</h1>',
        f'<p class="sub">生成时间 {esc(gen)} · 前复权日线口径 · 本页为盘后历史存档，不含当日个股名单</p>',
        '<div class="kpis">',
        f'<div class="kpi"><div class="k">综合仓位建议</div><div class="v">{esc(ctx.get("position", "0–10%"))}</div>'
        '<div class="d">按市场阶段模型给出</div></div>',
        f'<div class="kpi"><div class="k">上涨 / 下跌家数</div>'
        f'<div class="v"><span class="up">{esc(num(sent.get("up"), 0))}</span> / <span class="down">{esc(num(sent.get("down"), 0))}</span></div>'
        f'<div class="d">上涨占比 {esc(num(sent.get("up_ratio")))}%</div></div>',
        f'<div class="kpi"><div class="k">异动池 / 关注池</div>'
        f'<div class="v">{esc(num(sc.get("total"), 0))} / {esc(num(sig_count, 0))}</div>'
        '<div class="d">当日盘后统计数量</div></div>',
        f'<div class="kpi"><div class="k">覆盖板块</div><div class="v">{esc(num((m.get("coverage") or {}).get("sectors_total"), 0))}</div>'
        '<div class="d">申万二级行业阶段</div></div>',
        '</div>',
        '<h2>四大指数阶段</h2><div class="card"><table><thead><tr><th>指数</th><th class="num">收盘</th>'
        '<th class="num">涨跌幅</th><th>阶段</th><th class="num">RS60</th><th class="num">距年线</th></tr></thead><tbody>',
    ]
    for x in indices:
        st = x.get("stage")
        body.append(
            f'<tr><td>{esc(x.get("name"))} <span class="sub">{esc(x.get("code"))}</span></td>'
            f'<td class="num">{esc(num(x.get("price")))}</td>'
            f'<td class="num {cls_of(x.get("chg"))}">{esc(num(x.get("chg"), 2, "%"))}</td>'
            f'<td><span class="tag {stage_cls(st)}">{esc(stage_label(st, x.get("sub_confirmed") or x.get("sub")))}</span></td>'
            f'<td class="num">{esc(num(x.get("rs60"), 1))}</td>'
            f'<td class="num">{esc(num(x.get("dev250"), 1, "%"))}</td></tr>'
        )
    body.append('</tbody></table></div>')
    body.append('<h2>板块阶段分布</h2><div class="card"><div class="bars">')
    for d in dist:
        body.append(f'<div class="bar"><span class="tag {stage_cls(d.get("stage"))}">{esc(d.get("name"))}</span>'
                    f'<strong>{esc(num(d.get("count"), 0))}</strong> 个</div>')
    body.append('</div>')
    s2 = [x.get("name") for x in sectors if x.get("stage") == 2][:12]
    if s2:
        body.append('<p class="sub">当前处于 S2 上升阶段的板块：' + "、".join(esc(n) for n in s2) + '</p>')
    body.append('</div>')
    body.append('<h2>数据口径与说明</h2><div class="card">'
                '<ul><li>阶段判定：温斯坦日线 9 细分态规则，结合 250 日均线、年线 5 周斜率与 RS60。</li>'
                '<li>关键点与质量分：利弗莫尔前 60 日最高收盘关键点，量能确认后给出质量评级。</li>'
                '<li>全部价格采用前复权口径，数据为 EOD 盘后定稿快照，不随盘中行情变化。</li>'
                '<li>本页只公开市场级统计；个股层面的历史回溯见对应股票历史页与完整应用。</li></ul></div>')
    kw = f"{SITE_KEYWORDS},每日市场快照,指数阶段,涨跌家数,板块阶段分布"
    return shell(seo_head(title, desc, f"/daily/{date}/", ld,
                          image_path=ctx.get("og_image") or DEFAULT_OG_IMAGE,
                          keywords=kw), "\n".join(body), "daily_snapshot")


def render_stock(ctx: dict) -> str:
    """股票永久页：只含允许日（T-1 及更早）的数据，固定 URL 每天追加一栏。"""
    code = ctx.get("code") or ""
    name = ctx.get("name") or code
    asof = ctx.get("asof") or ""
    sig = ctx.get("signal") or {}
    chart = ctx.get("chart") or {}
    fw = ctx.get("framework") or {}
    news = ctx.get("news") or []
    timeline = ctx.get("timeline") or []
    bands = ctx.get("bands") or []
    title = f"{name}({code}) 温斯坦阶段与历史信号 · {SITE_NAME}"
    desc = (f"{name}（{code}）截至 {asof} 的前复权阶段变化、关键点信号时间线、买点评测与历史快照，"
            "温斯坦阶段口径，历史回溯不构成投资建议。")
    ld = {
        "@context": "https://schema.org", "@type": "Dataset",
        "name": f"{name}({code}) 历史阶段与信号存档",
        "description": desc, "datePublished": asof, "dateModified": ctx.get("lastmod") or asof,
        "url": SITE_BASE + f"/stock/{code}/",
        "creator": {"@type": "Organization", "name": SITE_NAME},
    }
    body = [
        f'<div class="banner"><span>公开历史页 · 前复权数据截至 <time datetime="{esc(asof)}">{esc(asof)}</time>'
        '（已收盘交易日） · 不含当日数据</span>'
        '<a class="btn ghost" href="/?utm_source=site&amp;utm_medium=stock_page&amp;utm_campaign=history">查看最新交易日</a></div>',
        f'<h1>{esc(name)} <span class="sub">{esc(code)}</span></h1>',
        f'<p class="sub">{esc(sig.get("industry") or "A 股")} · 历史阶段与信号存档 · 更新于 {esc(ctx.get("lastmod") or asof)}</p>',
        '<div class="kpis">',
        f'<div class="kpi"><div class="k">阶段</div><div class="v">{esc(stage_label(sig.get("stage"), sig.get("sub")))}</div>'
        '<div class="d">温斯坦 9 细分态</div></div>',
        f'<div class="kpi"><div class="k">前复权收盘</div><div class="v">{esc(num(sig.get("close") or sig.get("price")))}</div>'
        '<div class="d">截至 ' + esc(asof) + '</div></div>',
        f'<div class="kpi"><div class="k">RS60</div><div class="v">{esc(num(sig.get("rs60"), 1))}</div>'
        '<div class="d">相对市场强度</div></div>',
        f'<div class="kpi"><div class="k">距年线</div><div class="v">{esc(num(sig.get("dev250"), 1, "%"))}</div>'
        '<div class="d">250 日均线偏离</div></div>',
        '</div>',
        '<h2>前复权收盘走势</h2><div class="card">' + _line_chart(chart) + '</div>',
        '<h2>阶段变化记录</h2><div class="card"><table><thead><tr><th>区间</th><th>阶段</th>'
        '<th>细分态</th><th class="num">交易日数</th></tr></thead><tbody>',
    ]
    dates = chart.get("dates") or []
    for b in list(reversed(bands))[-8:]:
        st = b.get("stage")
        f_idx = int(b.get("from_idx") or 0)
        end_idx = len(dates) - 1
        body.append(
            f'<tr><td><time>{esc(dates[f_idx] if 0 <= f_idx < len(dates) else "-")}</time> — '
            f'<time>{esc(dates[end_idx] if dates else "-")}</time></td>'
            f'<td><span class="tag {stage_cls(st)}">{esc(stage_label(st))}</span></td>'
            f'<td>{esc(b.get("sub") or "-")}</td>'
            f'<td class="num">{max(0, end_idx - f_idx + 1)}</td></tr>'
        )
    body.append('</tbody></table></div>')
    body.append('<h2>关键点与信号时间线</h2><div class="card">')
    if timeline:
        body.append('<table><thead><tr><th>日期</th><th>类型</th><th>阶段</th><th class="num">关键点/触发价</th>'
                    '<th class="num">量比</th><th class="num">质量分</th></tr></thead><tbody>')
        for t in timeline[:16]:
            body.append(
                f'<tr><td><time>{esc(t.get("date"))}</time></td>'
                f'<td>{esc(t.get("label") or ("买点" if t.get("type") == "buy" else "卖点/离场"))}'
                f' <span class="sub">{esc(t.get("sub") or "")}</span></td>'
                f'<td><span class="tag {stage_cls(t.get("stage"))}">{esc(stage_label(t.get("stage")))}</span></td>'
                f'<td class="num">{esc(num(t.get("pivot")))} / {esc(num(t.get("price")))}</td>'
                f'<td class="num">{esc(num(t.get("vol_ratio"), 2))}</td>'
                f'<td class="num">{esc(num(t.get("quality"), 0))} ({esc(t.get("grade") or "-")})</td></tr>'
            )
        body.append('</tbody></table>')
    else:
        body.append('<p class="sub">截至该历史日期暂无已确认的关键点信号记录。</p>')
    body.append('</div>')
    concl = (fw.get("framework") or {}).get("conclusion") or {}
    risk = fw.get("risk") or {}
    dims = ((fw.get("framework") or {}).get("trace") or {}).get("dimension_scores") or []
    if concl:
        body.append('<h2>买点评测与风险</h2><div class="grid">'
                    '<div class="card"><h3>定价框架评测</h3>'
                    f'<p>评测日 <time>{esc(fw.get("eval_date") or asof)}</time> · '
                    f'框架 {esc(concl.get("base_framework"))} · 综合分 {esc(num(concl.get("score"), 3))} · '
                    f'{esc(concl.get("hype_reason"))}</p>'
                    '<table><thead><tr><th>维度</th><th class="num">得分</th><th>说明</th></tr></thead><tbody>')
        for d in dims[:6]:
            body.append(f'<tr><td>{esc(d.get("维度"))}</td><td class="num">{esc(num(d.get("得分"), 2))}</td>'
                        f'<td>{esc(d.get("note"))}</td></tr>')
        body.append('</tbody></table></div>'
                    '<div class="card"><h3>风险提示</h3>'
                    f'<p>风险等级 {esc(risk.get("risk_level"))} · 风险分 {esc(num(risk.get("risk_score"), 0))}</p>'
                    '<ul>')
        for fl in (risk.get("flags") or [])[:4]:
            body.append(f'<li><strong>{esc(fl.get("信号"))}</strong>：{esc(fl.get("说明"))}'
                        f'（当前 {esc(fl.get("当前值"))}，阈值 {esc(fl.get("告警阈值"))}）</li>')
        if not (risk.get("flags") or []):
            body.append('<li>该评测日未触发显著风险项。</li>')
        body.append('</ul></div></div>')
    if news:
        body.append('<h2>近期相关资讯</h2><div class="card"><ul>')
        for it in news[:3]:
            body.append(f'<li><a href="{safe_url(it.get("url"))}" rel="nofollow noopener" target="_blank">'
                        f'{esc(it.get("title"))}</a> <span class="sub">'
                        f'{esc(it.get("source"))} · <time>{esc(it.get("time"))}</time></span></li>')
        body.append('</ul></div>')
    body.append('<h2>数据口径与免责</h2><div class="card"><ul>'
                f'<li>数据日 <time>{esc(asof)}</time>，全部价格使用前复权口径；公开页仅收录 T-1 及更早的历史快照。</li>'
                '<li>阶段判定：温斯坦日线 9 细分态（MA250、年线 5 周斜率 ±0.3%、RS60、均线排列）。</li>'
                '<li>关键点：前 60 日最高收盘，量能 ≥1.3×50 日均量确认；止损 = 关键点 − 1.5×ATR20，质量分满分 100。</li>'
                '<li>本页为历史回溯存档，非实时数据，不构成任何买卖建议或收益承诺。</li></ul></div>')
    kw = f"{name},{code},{SITE_KEYWORDS},阶段变化,历史信号,个股复盘"
    return shell(seo_head(title, desc, f"/stock/{code}/", ld,
                          image_path=ctx.get("og_image") or DEFAULT_OG_IMAGE,
                          keywords=kw),
                 "\n".join(body), "stock_history")


GUIDE_GROUPS = ("快速上手", "指标与口径", "功能使用手册", "方法论文章")


def doc_menu(entries: list[dict], active_key: str = "") -> str:
    """由文档条目生成统一左侧菜单；一套 DOM，窄屏折叠为顶部目录。"""
    groups: dict[str, list[dict]] = {}
    for e in entries or []:
        groups.setdefault(e.get("group") or "其他文档", []).append(e)
    names = [g for g in GUIDE_GROUPS if g in groups] + sorted(g for g in groups if g not in GUIDE_GROUPS)
    parts = ['<details class="doc-side" open><summary class="doc-toggle">目录 · 使用指南与系统手册</summary>'
             '<div class="doc-body">']
    for g in names:
        items = sorted(groups[g], key=lambda x: (int(x.get("order") or 99), str(x.get("slug") or "")))
        parts.append(f'<div class="doc-grp"><div class="doc-grp-h">{esc(g)}</div>')
        for e in items:
            key = f'{e.get("section")}/{e.get("slug")}'
            cur = ' aria-current="page"' if key == active_key else ""
            cls = "doc-item on" if key == active_key else "doc-item"
            label = e.get("nav_title") or e.get("title") or e.get("slug") or ""
            parts.append(f'<a class="{cls}" href="{esc(e.get("url"))}"{cur}>{esc(label)}</a>')
        parts.append('</div>')
    parts.append('</div></details>')
    return "\n".join(parts)


def render_guide_index(entries: list[dict]) -> str:
    """使用指南 / 系统手册目录页，带统一左侧菜单。"""
    title = f"{SITE_NAME} 使用指南与系统手册｜术语口径与功能说明"
    desc = "AIStock4A 使用指南：快速上手、温斯坦阶段与关键点口径、各功能模块使用手册及方法论文章。"
    ld = {
        "@context": "https://schema.org", "@type": "CollectionPage",
        "name": title, "description": desc, "url": SITE_BASE + "/guide/",
        "creator": {"@type": "Organization", "name": SITE_NAME},
    }
    groups: dict[str, list[dict]] = {}
    for e in entries or []:
        groups.setdefault(e.get("group") or "其他文档", []).append(e)
    names = [g for g in GUIDE_GROUPS if g in groups] + sorted(g for g in groups if g not in GUIDE_GROUPS)
    parts = ['<div class="doc-crumb">使用指南 / 目录</div><h1>使用指南与系统手册</h1>',
             '<p class="sub">按主题分组阅读；新增文档后目录会自动更新。</p>']
    for g in names:
        items = sorted(groups[g], key=lambda x: (int(x.get("order") or 99), str(x.get("slug") or "")))
        parts.append(f'<h2>{esc(g)}</h2><div class="card"><ul>')
        for e in items:
            parts.append(f'<li><a href="{esc(e.get("url"))}">{esc(e.get("title") or e.get("slug"))}</a>'
                         + (f' <span class="sub">{esc(e.get("desc"))}</span>' if e.get("desc") else '')
                         + '</li>')
        parts.append('</ul></div>')
    body = (f'<div class="doc-layout">{doc_menu(entries, "")}'
            f'<section class="doc-main">{"".join(parts)}</section></div>')
    return shell(seo_head(title, desc, "/guide/", ld, keywords="使用指南,系统使用手册,术语口径,快速上手"),
                 body, "guide_index")


def render_doc(meta: dict, content: str, kind: str, slug: str,
               menu_html: str = "", group_name: str = "", prev_next=None) -> str:
    """术语 / 手册 / 文章页共用渲染：front matter + Markdown 正文 → 静态 HTML。"""
    is_post = kind == "post"
    section = "posts" if is_post else ("manual" if kind == "manual" else "guide")
    path = f"/{section}/{slug}/"
    base_title = meta.get("title") or slug
    title = base_title if SITE_NAME in base_title else f"{base_title} · {SITE_NAME}"
    desc = meta.get("description") or base_title
    date = meta.get("date") or ""
    tags = meta.get("tags") or []
    kw = ",".join([*(str(t) for t in tags if t), SITE_KEYWORDS,
                   "股市经验,股票投资方法论" if is_post else "术语解释,数据口径,系统使用手册"])
    ld = {
        "@context": "https://schema.org",
        "@type": "Article" if section != "guide" else "DefinedTerm",
        "headline": base_title, "name": base_title, "description": desc,
        "datePublished": date, "dateModified": meta.get("updated") or date,
        "url": SITE_BASE + path,
        "author": {"@type": "Organization", "name": SITE_NAME},
    }
    tag_html = " ".join(f'<span class="tag">{esc(t)}</span>' for t in tags if t)
    if menu_html:
        crumb = f'使用指南 / {group_name or ("方法论文章" if is_post else "指标与口径")} / {base_title}'
        art = [f'<div class="doc-crumb">{esc(crumb)}</div>',
               f'<article><h1>{esc(base_title)}</h1>',
               f'<p class="sub">{tag_html}</p>',
               md_to_html(content), '</article>']
        if prev_next:
            prev, nxt = prev_next
            art.append('<div class="doc-pager">')
            art.append(f'<a href="{esc(prev[0])}">← {esc(prev[1])}</a>' if prev else '<span></span>')
            art.append(f'<a href="{esc(nxt[0])}">{esc(nxt[1])} →</a>' if nxt else '<span></span>')
            art.append('</div>')
        body = f'<div class="doc-layout">{menu_html}<section class="doc-main">{"".join(art)}</section></div>'
    else:
        body = "\n".join([
            f'<div class="banner"><span>{("经验与方法论文章" if is_post else "术语与口径速查")}'
            + (f' · 发布 <time datetime="{esc(date)}">{esc(date)}</time>' if date else '')
            + '</span><a class="btn ghost" href="/?utm_source=site&amp;utm_medium='
            + ('post' if is_post else 'guide') + '&amp;utm_campaign=content">进入完整应用</a></div>',
            f'<article><h1>{esc(base_title)}</h1>',
            f'<p class="sub">{tag_html}</p>',
            md_to_html(content),
            '</article>',
        ])
    return shell(seo_head(title, desc, path, ld,
                          og_type="article" if is_post else "website",
                          image_path=DEFAULT_OG_IMAGE, keywords=kw), body,
                 "post" if is_post else "guide")


def render_og_svg(ctx: dict) -> str:
    """纯 SVG 分享图（1200×630），只含市场级数据，零外部依赖。"""
    date = ctx.get("date") or ""
    m = ctx.get("market") or {}
    sent = m.get("sentiment") or {}
    dist = m.get("distribution") or []
    parts = [
        '<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="630" viewBox="0 0 1200 630">',
        '<rect width="1200" height="630" fill="#0f172a"/>',
        '<rect x="48" y="48" width="1104" height="534" rx="18" fill="#1e293b"/>',
        f'<text x="88" y="122" fill="#93c5fd" font-size="26" font-family="sans-serif">{SITE_NAME} · 每日市场快照</text>',
        f'<text x="88" y="198" fill="#f8fafc" font-size="52" font-weight="bold" font-family="sans-serif">A 股 {esc(date)} 盘后阶段</text>',
        f'<text x="88" y="252" fill="#cbd5e1" font-size="24" font-family="sans-serif">综合仓位 {esc(ctx.get("position", "0–10%"))} · 上涨 {esc(num(sent.get("up"), 0))} / 下跌 {esc(num(sent.get("down"), 0))} · 上涨占比 {esc(num(sent.get("up_ratio")))}%</text>',
        '<line x1="88" y1="290" x2="1112" y2="290" stroke="#334155"/>',
    ]
    x = 88
    for d in dist[:4]:
        color = {1: "#fbbf24", 2: "#f87171", 3: "#c084fc", 4: "#4ade80"}.get(int(d.get("stage") or 0), "#cbd5e1")
        parts.append(f'<rect x="{x}" y="326" width="236" height="130" rx="12" fill="#0f172a" stroke="#334155"/>')
        parts.append(f'<text x="{x+20}" y="372" fill="{color}" font-size="22" font-family="sans-serif">{esc(d.get("name"))}</text>')
        parts.append(f'<text x="{x+20}" y="430" fill="#f8fafc" font-size="40" font-weight="bold" font-family="sans-serif">{esc(num(d.get("count"), 0))} 个</text>')
        x += 256
    holding = ctx.get("position", "0–10%")
    parts.append(f'<text x="88" y="522" fill="#94a3b8" font-size="20" font-family="sans-serif">参考仓位 {esc(holding)} · 温斯坦阶段 + 利弗莫尔关键点 · 盘后历史回溯，不构成投资建议</text>')
    parts.append(f'<text x="88" y="560" fill="#64748b" font-size="18" font-family="sans-serif">{SITE_BASE} · {REPO_URL}</text>')
    parts.append('</svg>')
    return "".join(parts)


_FONT_REGULAR = (
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/simhei.ttf",
)
_FONT_BOLD = (
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
    "C:/Windows/Fonts/msyhbd.ttc",
    "C:/Windows/Fonts/simhei.ttf",
)


def render_og_png(ctx: dict) -> bytes:
    """1200×630 PNG 社交卡片（X / 微信 / 雪球等通用；只含市场级数据）。

    依赖可选 Pillow；缺少 Pillow 或中文字体时返回空字节，由调用方降级 SVG。
    """
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return b""

    def _font(size: int, bold: bool = False):
        for path in (_FONT_BOLD if bold else _FONT_REGULAR):
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                continue
        return None

    f26, f50, f23 = _font(26), _font(50, True), _font(23)
    f22, f40, f20, f18 = _font(22), _font(40, True), _font(20), _font(18)
    if not all((f26, f50, f23, f22, f40, f20, f18)):
        return b""

    date = ctx.get("date") or ""
    m = ctx.get("market") or {}
    sent = m.get("sentiment") or {}
    dist = m.get("distribution") or []
    img = Image.new("RGB", (1200, 630), "#0f172a")
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((48, 48, 1152, 582), radius=18, fill="#1e293b")
    d.text((88, 92), f"{SITE_NAME} · 每日市场快照", font=f26, fill="#93c5fd")
    d.text((88, 148), f"A 股 {date} 盘后阶段", font=f50, fill="#f8fafc")
    d.text((88, 226),
           f"综合仓位 {ctx.get('position', '0–10%')} · 上涨 {num(sent.get('up'), 0)}"
           f" / 下跌 {num(sent.get('down'), 0)} · 上涨占比 {num(sent.get('up_ratio'))}%",
           font=f23, fill="#cbd5e1")
    d.line((88, 282, 1112, 282), fill="#334155", width=2)
    x = 88
    for item in dist[:4]:
        color = {1: "#fbbf24", 2: "#f87171", 3: "#c084fc", 4: "#4ade80"}.get(
            int(item.get("stage") or 0), "#cbd5e1")
        d.rounded_rectangle((x, 310, x + 236, 440), radius=12, fill="#0f172a", outline="#334155")
        d.text((x + 20, 326), str(item.get("name") or ""), font=f22, fill=color)
        d.text((x + 20, 376), f"{num(item.get('count'), 0)} 个", font=f40, fill="#f8fafc")
        x += 256
    d.text((88, 478),
           f"参考仓位 {ctx.get('position', '0–10%')} · 温斯坦阶段 + 利弗莫尔关键点 · 盘后历史回溯，不构成投资建议",
           font=f20, fill="#94a3b8")
    d.text((88, 522), f"{SITE_BASE} · {REPO_URL}", font=f18, fill="#64748b")
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


__all__ = ["SITE_NAME", "SITE_BASE", "esc", "num", "cls_of", "stage_cls", "stage_label",
           "seo_head", "shell", "md_to_html", "_front_matter", "GUIDE_GROUPS", "doc_menu",
           "render_daily", "render_stock", "render_doc", "render_guide_index",
           "render_og_svg", "render_og_png", "DISCLAIMER"]
