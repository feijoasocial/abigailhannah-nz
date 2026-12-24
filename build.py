#!/usr/bin/env python3
"""Static site generator for abigailhannah.nz.

    python3 build.py            # build into dist/
    python3 build.py --offline  # never fetch the feed, use data/feed.xml

Reads content/episodes/*.md and content/posts/*.md (YAML front matter + Markdown),
merges the episode posts with the live Captivate RSS feed, and renders Jinja2 templates.
Every old WordPress URL is reproduced at the same path.
"""
from __future__ import annotations
import argparse, datetime as dt, html, json, re, shutil, sys, urllib.request
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import markdown, yaml
from jinja2 import Environment, FileSystemLoader, select_autoescape

ROOT = Path(__file__).parent
import os
BASE = os.environ.get("SITE_BASE", "").rstrip("/")  # e.g. "/abigailhannah-nz" on the github.io preview; empty on the real domain
_ATTR_RE = re.compile(r'((?:href|src|poster|action)=")/(?!/)')
def rebase(html_text: str) -> str:
    return _ATTR_RE.sub(lambda m: m.group(1) + BASE + "/", html_text) if BASE else html_text
CONTENT, TEMPLATES, STATIC, DATA, DIST = ROOT / "content", ROOT / "templates", ROOT / "static", ROOT / "data", ROOT / "dist"
NZ = ZoneInfo("Pacific/Auckland")
cfg = yaml.safe_load((ROOT / "config.yml").read_text(encoding="utf-8"))
MD = markdown.Markdown(extensions=["extra", "sane_lists", "toc"], output_format="html5")

# ---------- helpers ----------
def slugify(s: str) -> str:
    s = html.unescape(s).lower().replace("&", "and")
    return re.sub(r"^-|-$", "", re.sub(r"[^a-z0-9]+", "-", s))

def strip_html(s: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()

def fmt_date(d: dt.datetime | dt.date) -> str:
    if isinstance(d, dt.datetime):
        d = d.astimezone(NZ)
    return f"{d.day} {d.strftime('%B %Y')}"

def fmt_clock(d: str) -> str:
    """Feed duration -> m:ss or h:mm:ss for the player."""
    if not d or d.strip("0:") == "": return "0:00"
    if d.isdigit(): s = int(d)
    else:
        parts = [int(x) for x in d.split(":")]
        s = sum(v * 60 ** i for i, v in enumerate(reversed(parts)))
    h, r = divmod(s, 3600); m, sec = divmod(r, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"

def fmt_duration(d: str) -> str:
    if not d or d.strip("0:") == "": return ""
    if d.isdigit():
        s = int(d); h, m = divmod(s, 3600); m = round(m / 60)
        return f"{h} hr {m} min" if h else f"{m} min"
    parts = d.split(":")
    if len(parts) == 3: return f"{int(parts[0])} hr {int(parts[1])} min" if int(parts[0]) else f"{int(parts[1])} min"
    if len(parts) == 2: return f"{int(parts[0])} min"
    return d

def ep_label(e) -> str:
    if e.get("bonus"): return "Bonus"
    return f"{e['number']:03d}" if e.get("number") is not None else ""

def to_dt(v) -> dt.datetime:
    if isinstance(v, dt.datetime): return v if v.tzinfo else v.replace(tzinfo=dt.timezone.utc)
    if isinstance(v, dt.date): return dt.datetime(v.year, v.month, v.day, tzinfo=dt.timezone.utc)
    return dt.datetime.fromisoformat(str(v)).replace(tzinfo=dt.timezone.utc)

EP_RE = re.compile(r"^\s*(\d{3}|BONUS)\s*[:\-]\s*(.*)$", re.I)
GUEST_RE = re.compile(r"\bwith\s+(.+?)\s*[.!]?$", re.I)

# ---------- link hygiene ----------
OWN_HOSTS = {"abigailhannah.nz", "www.abigailhannah.nz"}
REDIRECTS = {(k.rstrip("/") or "/"): v for k, v in (cfg.get("redirects") or {}).items()}
OLD_BLOG_RE = re.compile(r"^/blog/(\d{4})/(?:(\d{1,2})/)?([^/?#]+)/?$")
A_RE = re.compile(r'<a\b([^>]*?)href="([^"]*)"([^>]*)>(.*?)</a>', re.S)

def _fix_href(href: str):
    """Return (new_href, action) where action is '', 'unlink' or 'drop'."""
    h = href.strip()
    if re.match(r"^https?:/[^/]", h): h = re.sub(r"^(https?):/", r"\1://", h)
    elif re.match(r"^(www\.|[a-z0-9-]+\.(com|nz|co\.nz|org|net|fm)\b)", h, re.I): h = "https://" + h
    m = re.match(r"^https?://([^/]+)(/[^?#]*)?(.*)$", h) or re.match(r"^()(/[^/?#][^?#]*)(.*)$", h)
    if m and (m.group(1).lower() in OWN_HOSTS or m.group(1) == ""):
        path = (m.group(2) or "/")
        key = path.rstrip("/") or "/"
        fix = (cfg.get("link_fixes") or {}).get(key)
        if fix in ("unlink", "drop"): return h, fix
        new = path
        b = OLD_BLOG_RE.match(new)
        if b:
            y, mo, slug = b.groups()
            new = f"/{y}-{mo + '-' if mo else ''}{slug}/"
        for _ in range(3):  # follow the redirects map (old address -> new address)
            nxt = REDIRECTS.get(new.rstrip("/") or "/")
            if not nxt: break
            new = nxt
        if new != path:
            frag = m.group(3) if m.group(3).startswith("#") else ""
            return new + frag, ""
    return h, ""

def fix_links(htm: str) -> str:
    if not htm: return htm
    drops = []
    def rep(m):
        new, act = _fix_href(m.group(2))
        if act == "unlink": return m.group(4)
        if act == "drop": drops.append(m.group(0)); return m.group(0)
        return f'<a{m.group(1)}href="{new}"{m.group(3)}>{m.group(4)}</a>'
    htm = A_RE.sub(rep, htm)
    for d in drops:  # remove the whole paragraph or list item that carries a retired offer
        htm = re.sub(r"<(p|li)\b[^>]*>(?:(?!</\1>).)*?" + re.escape(d) + r".*?</\1>", "", htm, count=1, flags=re.S)
        htm = htm.replace(d, "")
    return htm

# ---------- content ----------
def load_md(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    m = re.match(r"^---\n(.*?)\n---\n?(.*)$", text, re.S)
    meta = yaml.safe_load(m.group(1)) if m else {}
    body = m.group(2) if m else text
    MD.reset()
    meta["html"] = fix_links(demote_h1(MD.convert(body)))
    meta["words"] = len(re.findall(r"\w+", body))
    meta["date"] = to_dt(meta["date"])
    meta["updated"] = to_dt(meta.get("updated") or meta["date"])
    meta.setdefault("categories", []); meta.setdefault("tags", [])
    meta["categories"] = [html.unescape(c) for c in meta["categories"]]
    meta.setdefault("image", ""); meta.setdefault("imageAlt", ""); meta.setdefault("description", "")
    meta.setdefault("seoTitle", ""); meta.setdefault("archive", False)
    meta["url"] = f"/{meta['slug']}/"
    return meta

def demote_h1(html: str) -> str:
    return re.sub(r"<(/?)h1\b", r"<\1h2", html)

def load_collection(name: str) -> list[dict]:
    return sorted((load_md(p) for p in (CONTENT / name).glob("*.md")), key=lambda m: m["date"], reverse=True)

# ---------- feed ----------
def fetch_feed(offline: bool) -> str:
    snap = DATA / "feed.xml"
    if not offline:
        try:
            req = urllib.request.Request(cfg["feed_url"], headers={"User-Agent": "abigailhannah.nz build"})
            with urllib.request.urlopen(req, timeout=60) as r:
                xml = r.read().decode("utf-8")
            if "<item>" not in xml: raise RuntimeError("feed has no items")
            DATA.mkdir(exist_ok=True); snap.write_text(xml, encoding="utf-8")
            print(f"[feed] fetched live feed ({len(xml):,} bytes)")
            return xml
        except Exception as e:  # noqa
            print(f"[feed] live fetch failed: {e}", file=sys.stderr)
    if snap.exists():
        print("[feed] using snapshot data/feed.xml")
        return snap.read_text(encoding="utf-8")
    raise SystemExit("No feed available: live fetch failed and data/feed.xml is missing")

NSF = {"itunes": "http://www.itunes.com/dtds/podcast-1.0.dtd", "content": "http://purl.org/rss/1.0/modules/content/"}

# ---------- guest links (copied from the Captivate show notes) ----------
OUTRO_RE = re.compile(r"thank you (so much )?for (tuning in|listening)|keep adventuring", re.I)
# Abigail's own lines and promos in the show notes: replaced by the two standard lines below
OWN_LINK_RE = re.compile(r"follow abigail|read the blog|abigailhann|tiktok\.com/@abigail|rexby|nz map|map & guide|1-on-1|"
                         r"podcast10|aotearoa_adventures|aotearoa adventures on|leave a review|voice message|bit\.ly|podcast awards|"
                         r"nzpodcastawards|broadcast channel|ig\.me/j/|instagram\.com/j/", re.I)
URL_TEXT_RE = re.compile(r"(?:https?://|www\.)[^\s<>\"']+|\b(?:instagram|tiktok|youtube|facebook)\.com/[^\s<>\"']*", re.I)
INVISIBLE_RE = re.compile("[⁠​‌‍﻿]")

def _plain(s: str) -> str:
    return re.sub(r"\s+", " ", INVISIBLE_RE.sub("", html.unescape(re.sub(r"<[^>]+>", "", s)))).strip()

def _abs_href(h: str) -> str:
    h = INVISIBLE_RE.sub("", h.strip())
    if re.match(r"^https?:/[^/]", h): h = re.sub(r"^(https?):/", r"\1://", h)
    elif h.startswith("//"): h = "https:" + h
    elif not re.match(r"^(https?:|mailto:|/)", h): h = "https://" + h
    return h

LABEL_RE = re.compile(r"[A-Za-z]{3}")

def guest_links(desc_html: str) -> list[list[tuple[str, str]]]:
    """The guest link lines after the show-notes outro, Abigail's own lines and promos removed.
    Each item is a list of (text, href) pieces; href is "" for plain words."""
    if not desc_html: return []
    text = re.sub(r"(?i)<br\s*/?>|</p>|</li>|<p[^>]*>|<li[^>]*>|</?[uo]l>|\n", "\n", desc_html)
    lines = [l.strip() for l in text.split("\n") if _plain(l)]
    outro = [i for i, l in enumerate(lines) if OUTRO_RE.search(_plain(l))]
    if not outro: return []
    items = []
    for line in lines[outro[-1] + 1:]:
        if OUTRO_RE.search(_plain(line)): continue
        segs, pos = [], 0  # (words before, link text, href)
        for m in A_RE.finditer(line):
            segs.append((_plain(line[pos:m.start()]), _plain(m.group(4)), html.unescape(m.group(2))))
            pos = m.end()
        rest, rpos = _plain(line[pos:]), 0
        for u in URL_TEXT_RE.finditer(rest):  # links written as plain text
            url = u.group(0).rstrip(".,);")
            segs.append((rest[rpos:u.start()].strip(), url, url))
            rpos = u.end()
        cur = None
        for pre, ltext, href in segs:
            if not href: continue
            href = _abs_href(href)
            if cur and cur[-1][1] == href and not LABEL_RE.search(pre):  # one link split in two by the editor
                cur[-1] = (cur[-1][0] + pre + ltext, href); continue
            if not re.search(r"[A-Za-z0-9]", ltext) and any(h == href for it in items for _, h in it):
                continue  # a stray "/" left over from a split link
            starts_new = cur is None or not pre or (LABEL_RE.search(pre) and not re.match(r"^(,|&|and\b)", pre, re.I))
            if starts_new:
                cur = ([(pre + " ", "")] if pre else []) + [(ltext or href, href)]
                items.append(cur)
            else:
                cur += ([(" " + pre + " ", "")] if pre else [(" ", "")]) + [(ltext or href, href)]
    return [it for it in items if not OWN_LINK_RE.search(" ".join(t + " " + h for t, h in it))]

def fix_guest_links(number, items):
    """Apply guest_link_fixes from config.yml (drop a line, or swap its link address and text)."""
    fixes = (cfg.get("guest_link_fixes") or {}).get(number) or []
    out = []
    for item in items:
        keep = True
        for f in fixes:
            if not any(f["match"] in h for _, h in item if h): continue
            if f.get("drop"): keep = False; break
            item = [((f.get("text") or t), f["href"]) if h and f["match"] in h else (t, h) for t, h in item]
        if keep: out.append(item)
    return out

def own_links() -> list[list[tuple[str, str]]]:
    return [[("Follow Abigail on Instagram: ", ""), ("instagram.com/abigailhannnah", cfg["instagram"])],
            [("Follow Aotearoa Adventures on Instagram: ", ""), ("instagram.com/aotearoa_adventures_", cfg["aa_instagram"])]]

def _li(item) -> str:
    return "<li>" + "".join(f'<a href="{html.escape(h)}">{html.escape(t)}</a>' if h else html.escape(t) for t, h in item) + "</li>"

def links_block(e: dict) -> str:
    if e["content"]:
        return ('<h2 id="links-from-this-episode">Links from this episode</h2><ul class="episode-links">'
                + "".join(_li(i) for i in e["guest_links"] + own_links()) + "</ul>")
    # show-notes pages already list the guest's links: add only Abigail's lines that are missing
    have = (e["description_html"] or "").lower()
    missing = [i for i in own_links() if i[1][1].rstrip("/").split("//")[-1].lower() not in have]
    return "".join("<p>" + _li(i)[4:-5] + "</p>" for i in missing)  # same style as the show-notes lines above

def with_links(body: str, block: str) -> str:
    if not block: return body
    m = re.search(r"<h2[^>]*>\s*More like this\s*</h2>", body, re.I)
    return body[:m.start()] + block + body[m.start():] if m else body + block

def parse_feed(xml: str) -> list[dict]:
    ch = ET.fromstring(xml).find("channel")
    out = []
    for it in ch.findall("item"):
        title = (it.findtext("title") or "").strip()
        m = EP_RE.match(title)
        ep_field = (it.findtext("itunes:episode", namespaces=NSF) or "").strip()
        number = int(m.group(1)) if m and m.group(1).upper() != "BONUS" else (int(ep_field) if ep_field.isdigit() else None)
        bonus = bool(m) and m.group(1).upper() == "BONUS"
        clean = m.group(2) if m else title
        g = GUEST_RE.search(clean)
        desc = fix_links(it.findtext("content:encoded", namespaces=NSF) or it.findtext("description") or "")
        link = (it.findtext("link") or "").strip()
        enc = it.find("enclosure")
        img = it.find("itunes:image", namespaces=NSF)
        pub = it.findtext("pubDate") or ""
        out.append({
            "guid": (it.findtext("guid") or "").strip(), "number": number, "bonus": bonus, "title": title,
            "clean_title": clean, "guest": g.group(1).strip() if g else "", "date": parsedate_to_datetime(pub),
            "description_html": desc, "summary": meta_desc(strip_html(desc)), "link": link,
            "feed_slug": link.rstrip("/").split("/")[-1] if link else "",
            "audio_url": enc.get("url") if enc is not None else "", "audio_bytes": int(enc.get("length") or 0) if enc is not None else 0,
            "duration": (it.findtext("itunes:duration", namespaces=NSF) or "").strip(),
            "image": img.get("href") if img is not None else "",
        })
    return out

# guest photos for episode pages (picked from the Podcast drive's Visual folders), by episode number
_ei = ROOT / "data" / "episode_images.yml"
EPISODE_IMAGES = (yaml.safe_load(_ei.read_text(encoding="utf-8")) or {}) if _ei.exists() else {}

def merge_episodes(feed: list[dict], posts: list[dict]) -> list[dict]:
    by_num = {p["episode"]: p for p in posts if p.get("episode") is not None}
    bonus_by_day = {p["date"].date(): p for p in posts if p.get("bonus")}
    used, merged = set(), []
    for f in feed:
        c = by_num.get(f["number"]) if f["number"] is not None else None
        if c is None and f["bonus"]:
            c = bonus_by_day.get(f["date"].astimezone(NZ).date()) or bonus_by_day.get(f["date"].date())
        if c: used.add(c["slug"])
        e = dict(f)
        e["slug"] = c["slug"] if c else f["feed_slug"]
        e["spotify"] = (c or {}).get("spotify", "")
        e["content"] = c
        guest_photo = EPISODE_IMAGES.get(f["number"]) if f["number"] is not None and not f["bonus"] else None
        own = (c or {}).get("image") or ""
        if "23805753-1651389743784" in own: own = ""  # the old podcast cover saved as a post image: use the guest photo instead
        e["image"] = own or (guest_photo or {}).get("image") or f["image"]
        e["image_alt"] = (guest_photo or {}).get("alt") if e["image"] == (guest_photo or {}).get("image") else (c or {}).get("imageAlt", "")
        e["cover"] = f["image"] or (c or {}).get("image", "")
        e["description"] = (c or {}).get("description") or f["summary"]
        merged.append(e)
    for c in posts:  # content with no feed match keeps its URL alive
        if c["slug"] in used: continue
        m = EP_RE.match(c["title"])
        merged.append({**{"guid": "", "number": c.get("episode"), "bonus": c.get("bonus", False), "title": c["title"],
                          "clean_title": m.group(2) if m else c["title"], "guest": c.get("guest", ""), "date": c["date"],
                          "description_html": "", "summary": c["description"], "link": "", "feed_slug": c["slug"],
                          "audio_url": "", "audio_bytes": 0, "duration": "", "image": c["image"], "cover": c["image"]},
                       "slug": c["slug"], "spotify": c.get("spotify", ""), "content": c, "description": c["description"]})
    merged.sort(key=lambda e: e["date"], reverse=True)
    for e in merged:
        e["url"] = f"/{e['slug']}/"; e["label"] = ep_label(e)
        e["photo"] = e["image"] if e["image"] and e["image"] != e.get("cover") and "artwork.captivate" not in e["image"] else ""
        e["guest_links"] = fix_guest_links(e["number"], guest_links(e["description_html"]))
        e["body_html"] = with_links(e["content"]["html"] if e["content"] else e["description_html"], links_block(e))
    return merged

# ---------- internal links: travel guides <-> episodes (Nov 2026) ----------
_gl = ROOT / "data" / "guide_links.yml"
GUIDE_LINKS = (yaml.safe_load(_gl.read_text(encoding="utf-8")) or {}) if _gl.exists() else {}
_BROAD_PLACES = {"new zealand", "aotearoa", "north island", "south island", "te ika-a-māui", "te waipounamu", "auckland",
                 "tāmaki makaurau", "wellington", "christchurch", "ōtautahi", "dunedin", "hamilton", "australia", "canada",
                 "united kingdom", "england", "europe", "usa", "india"}
_SKIP_TAGS = {"a", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "figure", "figcaption", "button", "script"}

def _link_first(html_text: str, phrase: str, href: str) -> tuple[str, bool]:
    """Link the first whole-word mention of phrase in plain text (never inside links, headings or quotes)."""
    parts = re.split(r"(<[^>]+>)", html_text)
    depth = 0
    pat = re.compile(r"(?<![\w-])" + re.escape(phrase) + r"(?![\w-])", re.I)
    for i, part in enumerate(parts):
        if part.startswith("<"):
            m = re.match(r"<(/?)([a-zA-Z0-9]+)", part)
            if m and m.group(2).lower() in _SKIP_TAGS and not part.endswith("/>"):
                depth += -1 if m.group(1) else 1
            continue
        if depth > 0 or not part.strip():
            continue
        mm = pat.search(part)
        if mm:
            parts[i] = part[:mm.start()] + f'<a href="{href}">{mm.group(0)}</a>' + part[mm.end():]
            return "".join(parts), True
    return html_text, False

def _places_bounds(body: str):
    m = re.search(r'<h2[^>]*id="places-from-this-episode"[^>]*>.*?</h2>\s*<ul>(.*?)</ul>', body, re.S)
    return (m.start(1), m.end(1)) if m else None

def _text_start(body: str) -> int:
    """Where the article proper starts: after the 'In this episode' list, else after the second paragraph."""
    m = re.search(r"<strong>In this episode</strong>.*?</ul>", body, re.S)
    if m: return m.end()
    ends = [x.end() for x in re.finditer(r"</p>", body)]
    return ends[1] if len(ends) > 1 else 0

def link_guides_and_places(episodes: list[dict], noindex: set[str]):
    """Episode articles: link the first in-text mention of each travel guide's place, and the items in
    'Places from this episode' that have their own guide or episode. Text is never changed, only linked."""
    guide_phr = [(slug, ph) for slug, phrases in GUIDE_LINKS.items() for ph in phrases]
    focus = {}
    for e in episodes:
        c = e.get("content") or {}
        fk = (c.get("focusKeyword") or "").strip().lower()
        if fk and e["slug"] not in noindex and c.get("source") == "clickup-blog-articles":
            focus.setdefault(fk, []).append(e)
    place_eps = {k: v[0] for k, v in focus.items() if len(v) == 1}
    cands = [e for e in episodes if e.get("content") and e["slug"] not in noindex]
    def best_episode(place: str, own: str):
        """The episode most about a place: its focus keyword, else its title, names the place. Full articles first."""
        if len(place) < 5 or place in _BROAD_PLACES: return None
        pat = re.compile(r"(?<![\w-])" + re.escape(place) + r"(?![\w-])")
        scored = []
        for x in cands:
            if x["slug"] == own: continue
            fk = (x["content"].get("focusKeyword") or "").lower()
            s = 3 if fk == place else 2 if pat.search(fk) else 1 if pat.search(x["clean_title"].lower()) else 0
            if s: scored.append((s, x["content"].get("source") == "clickup-blog-articles", x["date"], x))
        return max(scored, key=lambda y: y[:3])[3] if scored else None
    for e in episodes:
        if not e.get("content"): continue
        body = e["body_html"]
        start = _text_start(body)
        pb = _places_bounds(body)
        end = pb[0] if pb else len(body)
        main = body[start:end]
        done = set()
        for slug, ph in guide_phr:
            if slug in done or len(done) >= 3: continue
            main, ok = _link_first(main, ph, f"/{slug}/")
            if ok: done.add(slug)
        body = body[:start] + main + body[end:]
        pb = _places_bounds(body)
        if pb:
            def li(m):
                inner = m.group(1)
                if "<" in inner: return m.group(0)
                low = html.unescape(inner).strip().lower()
                for slug, ph in guide_phr:
                    if re.search(r"(?<![\w-])" + re.escape(ph.lower()) + r"(?![\w-])", low):
                        return f'<li><a href="/{slug}/">{inner}</a></li>'
                t = place_eps.get(low)
                if not t or t["slug"] == e["slug"]: t = best_episode(low, e["slug"])
                if t and t["slug"] != e["slug"]:
                    return f'<li><a href="{t["url"]}">{inner}</a></li>'
                return m.group(0)
            lst = re.sub(r"<li>(.*?)</li>", li, body[pb[0]:pb[1]], flags=re.S)
            body = body[:pb[0]] + lst + body[pb[1]:]
        e["body_html"] = body

_eg = ROOT / "data" / "episode_gallery.yml"
EPISODE_GALLERY = (yaml.safe_load(_eg.read_text(encoding="utf-8")) or {}) if _eg.exists() else {}

def add_gallery(episodes: list[dict]):
    """Guest photos inside the article: each goes after the first paragraph of its section."""
    from PIL import Image
    for e in episodes:
        items = EPISODE_GALLERY.get(e["number"]) if e["number"] is not None and not e["bonus"] else None
        if not items or not e.get("content"): continue
        body = e["body_html"]
        for it in items:
            m = re.search(r'<h2[^>]*id="%s"[^>]*>.*?</h2>' % re.escape(it["after"]), body, re.S)
            if not m: raise SystemExit(f"[gallery] ep {e['number']}: no section {it['after']}")
            p_end = body.find("</p>", m.end())
            at = p_end + 4 if p_end != -1 else m.end()
            with Image.open(STATIC / it["image"].lstrip("/")) as im: w, h = im.size
            fig = (f'<figure class="ep-photo{" ep-photo-tall" if h > w else ""}"><img src="{it["image"]}" alt="{html.escape(it["alt"])}" '
                   f'width="{w}" height="{h}" loading="lazy" decoding="async"></figure>')
            # keep photos for the same section in order
            while body.startswith('<figure class="ep-photo', at):
                at = body.find("</figure>", at) + 9
            body = body[:at] + fig + body[at:]
        e["body_html"] = body

def podcast_links_for_guides(posts: list[dict], episodes: list[dict], noindex: set[str]):
    """Each travel guide lists the episodes that cover its place, best matches first."""
    for p in posts:
        phrases = GUIDE_LINKS.get(p["slug"])
        if not phrases: continue
        scored = []
        for e in episodes:
            if e["slug"] in noindex or not e.get("content"): continue
            c = e["content"]
            fk = (c.get("focusKeyword") or "").lower()
            text = strip_html(e["body_html"]).lower()
            pb = _places_bounds(e["body_html"])
            places = strip_html(e["body_html"][pb[0]:pb[1]]).lower() if pb else ""
            pat = lambda ph: re.compile(r"(?<![\w-])" + re.escape(ph.lower()) + r"(?![\w-])")
            s = 0
            title = e["clean_title"].lower()
            if any(pat(ph).search(fk) or pat(ph).search(title) for ph in phrases): s = 3
            elif any(pat(ph).search(places) for ph in phrases): s = 2
            elif any(pat(ph).search(text) for ph in phrases): s = 1
            mentions = sum(len(pat(ph).findall(text)) for ph in phrases)
            if s: scored.append((s, mentions, e))
        scored.sort(key=lambda x: (x[0], x[1], x[2]["date"]), reverse=True)
        strong = [x for x in scored if x[0] >= 2]  # the place is the episode's focus, or in its places list
        pick = strong if len(strong) >= 3 else scored[:3]
        p["podcast_links"] = [x[2] for x in pick[:6]]

def meta_desc(s: str, n: int = 160) -> str:
    """Search preview text: the whole description when it fits, otherwise cut at a word, never mid-word."""
    s = (s or "").strip()
    if len(s) <= n: return s
    cut = s[:n - 1]
    cut = cut[:cut.rfind(" ")] if " " in cut else cut
    return cut.rstrip(" ,;:-") + "…"

# ---------- episode index (tags for search) ----------
def load_index_tags() -> dict[int, dict]:
    """Parse data/episode-index.md (the AA Episode Index table) into {episode_number: {regions, locations, activity, audience, guest}}."""
    path = DATA / "episode-index.md"
    out: dict[int, dict] = {}
    if not path.exists(): return out
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.startswith("| ") or line.startswith("| Ep #") or line.startswith("|---"): continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 12 or not cells[0].isdigit(): continue
        out[int(cells[0])] = {"guest": cells[4], "island": cells[6], "regions": cells[7], "locations": cells[8],
                              "activity": cells[9], "trip": cells[10], "audience": cells[11]}
    return out

def write_search_index(episodes: list[dict]):
    tags = load_index_tags()
    rows = []
    for e in episodes:
        t = tags.get(e["number"]) if e["number"] is not None else None
        text = strip_html((e["content"] or {}).get("html", "") or e["description_html"])[:700]
        rows.append({"u": e["url"], "n": e["label"], "t": e["clean_title"], "g": e["guest"] or (t or {}).get("guest", ""),
                     "d": e["date"].astimezone(NZ).strftime("%-d %B %Y"),
                     "k": " ".join(filter(None, [(t or {}).get(k, "") for k in ("island", "regions", "locations", "activity", "trip", "audience")])),
                     "x": text})
    (DIST / "search-index.json").write_text(json.dumps(rows, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    return len([r for r in rows if r["k"]])

# ---------- render ----------

THANKS = {
    "vip": {"kicker": "VIP list", "title": "You're on the list", "line": "Keep an eye on your inbox. While you wait, here's where to start."},
    "contact": {"kicker": "Message sent", "title": "Thanks for getting in touch", "line": "Your message has landed and I'll be in touch soon."},
    "guest": {"kicker": "Guest application", "title": "Application received", "line": "Thanks for applying to come on Aotearoa Adventures. I'll be in touch."},
}


def utm(link: str, placement: str) -> str:
    """Tag a link to one of Abigail's other sites so its analytics credits abigailhannah.nz."""
    sep = "&" if "?" in link else "?"
    return f"{link}{sep}utm_source=abigailhannah.nz&utm_medium=referral&utm_campaign={placement}"

def _drop_empty(v):
    """Remove None and empty values so structured data has no nulls."""
    if isinstance(v, dict):
        return {k: _drop_empty(x) for k, x in v.items() if x not in (None, "", [], {})}
    if isinstance(v, list):
        return [_drop_empty(x) for x in v if x not in (None, "", [], {})]
    return v


def to_jsonld(value):
    """JSON for <script type="application/ld+json">: valid JSON, marked safe so autoescape leaves the
    quotes alone, with <, > and & escaped so page text can never close the script tag."""
    from markupsafe import Markup
    s = json.dumps(_drop_empty(value), ensure_ascii=False, default=str)
    return Markup(s.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026"))

def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--offline", action="store_true"); args = ap.parse_args()
    episode_posts = load_collection("episodes")
    posts = load_collection("posts")
    episodes = merge_episodes(parse_feed(fetch_feed(args.offline)), episode_posts)
    noindex = set(cfg.get("noindex_episodes") or [])
    link_guides_and_places(episodes, noindex)
    add_gallery(episodes)
    podcast_links_for_guides(posts, episodes, noindex)
    numbered = max((e["number"] for e in episodes if e["number"] is not None), default=0)

    cats: dict[str, dict] = {}
    for p in posts:
        for c in p["categories"]:
            cats.setdefault(slugify(c), {"name": c, "slug": slugify(c), "posts": []})["posts"].append(p)

    env = Environment(loader=FileSystemLoader(TEMPLATES), autoescape=select_autoescape(["html"]), trim_blocks=True, lstrip_blocks=True)
    env.filters.update(metadesc=meta_desc, date=fmt_date, duration=fmt_duration, clock=fmt_clock, slugify=slugify, tojson=to_jsonld, utm=utm)
    now = dt.datetime.now(dt.timezone.utc)
    episodes_asc = [e for e in reversed(episodes) if e["number"] is not None]
    seo_titles = yaml.safe_load((ROOT / "data" / "seo_titles.yml").read_text(encoding="utf-8")) or {}
    base = {"seo_titles": seo_titles, "cfg": cfg, "year": now.year, "episodes": episodes, "numbered": numbered, "posts": posts, "cats": cats, "episodes_asc": episodes_asc}

    if DIST.exists(): shutil.rmtree(DIST)
    shutil.copytree(STATIC, DIST)
    pages: list[tuple[str, dt.datetime, str]] = []  # (url, lastmod, priority)

    def write(url: str, template: str, lastmod: dt.datetime | None = None, priority="0.5", **ctx):
        out = DIST / url.strip("/") / "index.html" if url != "/" else DIST / "index.html"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(rebase(env.get_template(template).render(**base, url=url, **ctx)), encoding="utf-8")
        if template != "404.html": pages.append((url, lastmod or now, priority))

    latest = episodes[0]
    favs = [e for n in cfg["favourite_episodes"] for e in episodes if e["number"] == n]
    picks = [p for s in cfg["blog_picks"] for p in posts if p["slug"] == s]
    write("/", "index.html", priority="1.0", latest=latest, recent=episodes[1:6], favourites=favs, picks=picks)
    by_year: dict[int, list] = {}
    for e in episodes: by_year.setdefault(e["date"].astimezone(NZ).year, []).append(e)
    write("/podcast/", "podcast.html", latest["date"], "0.9", latest=latest, years=sorted(by_year, reverse=True), by_year=by_year)
    write("/blog/", "blog.html", posts[0]["date"] if posts else None, "0.8")
    for c in cats.values():
        write(f"/category/{c['slug']}/", "category.html", c["posts"][0]["date"], "0.4", cat=c)
    for i, e in enumerate(episodes):
        related = [x for x in (episodes[i - 1:i] + episodes[i + 1:i + 3]) if x is not e][:3]
        write(e["url"], "episode.html", (e["content"] or {}).get("updated") or e["date"], "0.7", e=e, related=related, noindex=e["slug"] in noindex)
        if e["slug"] in noindex: pages.pop()  # bonus and announcement pages: live, but kept out of Google and the sitemap
    for p in posts:
        cat = p["categories"][0] if p["categories"] else None
        rel = [x for x in posts if x is not p and (cat in x["categories"] if cat else True)][:3]
        if p.get("related"):  # optional front matter: pick the "More from the blog" posts by slug
            rel = [x for s in p["related"] for x in posts if x["slug"] == s][:3]
        write(p["url"], "post.html", p["updated"], "0.6", p=p, related=rel)
    if cfg.get("itinerary_form_embed"):
        write("/south-island-itinerary/", "itinerary.html", priority="0.7")
    write("/quiz/", "quiz.html", priority="0.7")
    for name in ("about", "map", "contact", "privacy", "terms"):
        write(f"/{name}/", f"{name}.html", priority="0.6")
    write("/podcast-guest-terms/", "guest-terms.html", noindex=True)  # guest T&Cs: live for guests, kept out of Google and the sitemap
    pages.pop()
    for slug, t in THANKS.items():  # thank-you pages the forms redirect to (noindex, kept out of the sitemap)
        write(f"/thanks/{slug}/", "thanks.html", t=dict(t, form=slug))
        pages.pop()
    write("/404/", "404.html")
    (DIST / "404.html").write_text((DIST / "404/index.html").read_text(encoding="utf-8"), encoding="utf-8")
    shutil.rmtree(DIST / "404")

    tagged = write_search_index(episodes)
    print(f"[search] index written, {tagged} episodes carry Episode Index tags")

    # redirect pages at old addresses (GitHub Pages has no server-side redirects)
    made = 0
    for old, new in REDIRECTS.items():
        rel = old.strip("/")
        if not rel or "?" in rel: continue
        if re.search(r"\.[a-z0-9]{2,4}$", rel):  # a file: serve a copy at the old address
            src = DIST / new.strip("/")
            if src.exists():
                (DIST / rel).parent.mkdir(parents=True, exist_ok=True); shutil.copyfile(src, DIST / rel); made += 1
            continue
        out = DIST / rel / "index.html"
        if out.exists(): continue
        target = new if new.startswith("http") else cfg["domain"] + new
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            '<!doctype html><html lang="en-NZ"><head><meta charset="utf-8"><title>Page moved</title>'
            f'<link rel="canonical" href="{target}"><meta http-equiv="refresh" content="0; url={target}">'
            f'<script>location.replace("{target}"+location.hash)</script></head>'
            f'<body><p>This page has moved to <a href="{target}">{target}</a>.</p></body></html>', encoding="utf-8")
        made += 1
    # Ivorey kept every post at /blog/b/<slug>: send each one to the post's current address
    for d in sorted(DIST.iterdir()):
        if not d.is_dir() or not (d / "index.html").exists() or d.name in ("blog", "category", "podcast", "images", "css", "js"): continue
        out = DIST / "blog" / "b" / d.name / "index.html"
        if out.exists(): continue
        target = cfg["domain"] + "/" + d.name + "/"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            '<!doctype html><html lang="en-NZ"><head><meta charset="utf-8"><title>Page moved</title>'
            f'<link rel="canonical" href="{target}"><meta http-equiv="refresh" content="0; url={target}">'
            f'<script>location.replace("{target}"+location.hash)</script></head>'
            f'<body><p>This page has moved to <a href="{target}">{target}</a>.</p></body></html>', encoding="utf-8")
        made += 1
    print(f"[redirects] {made} old addresses redirected")

    # responsive WebP images, sizes and loading hints on every page
    from imgopt import Optimiser
    Optimiser(DIST, BASE).run()

    # sitemap
    sm = ['<?xml version="1.0" encoding="UTF-8"?>', '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    for u, lm, pr in pages:
        sm.append(f"<url><loc>{cfg['domain']}{u}</loc><lastmod>{lm.date().isoformat()}</lastmod><priority>{pr}</priority></url>")
    sm.append("</urlset>")
    (DIST / "sitemap.xml").write_text("\n".join(sm), encoding="utf-8")

    # blog RSS (articles only; the podcast feed is Captivate's)
    rss = ['<?xml version="1.0" encoding="UTF-8"?>', '<rss version="2.0"><channel>',
           f"<title>Abigail Hannah blog</title><link>{cfg['domain']}/blog/</link><description>{html.escape(cfg['description'])}</description>"]
    for p in posts[:30]:
        rss.append(f"<item><title>{html.escape(p['title'])}</title><link>{cfg['domain']}{p['url']}</link><guid>{cfg['domain']}{p['url']}</guid>"
                   f"<pubDate>{p['date'].strftime('%a, %d %b %Y %H:%M:%S +0000')}</pubDate><description>{html.escape(p['description'])}</description></item>")
    rss.append("</channel></rss>")
    (DIST / "rss.xml").write_text("\n".join(rss), encoding="utf-8")

    if BASE: print(f"[base] links rebased under {BASE} (preview build)")
    print(f"built {len(pages)} pages: {len(episodes)} episodes ({numbered} numbered), {len(posts)} articles, {len(cats)} categories -> {DIST}")

if __name__ == "__main__":
    main()
