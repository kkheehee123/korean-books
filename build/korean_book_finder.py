# -*- coding: utf-8 -*-
"""
Korean Book Finder for Fairfax County Public Library
=====================================================
Searches the FCPL catalog for Korean-language books, then converts the
romanized (McCune-Reischauer) titles back to real Korean titles with book
covers by looking each ISBN up on Aladin (Korean bookstore).

Output: an HTML page you can open in a browser, with covers, Korean titles,
romanized titles, call numbers, and links to place holds.

Usage:
    python korean_book_finder.py Kim                 # author last name, Korean books only
    python korean_book_finder.py Kim --max 100       # fetch up to 100 results
    python korean_book_finder.py --query "AU=Han AND LA=KOR"
    python korean_book_finder.py --keyword "yoja"    # keyword search, Korean only

No API keys required. Results are cached in cache.json so re-runs are fast.
"""
import argparse
import collections
import concurrent.futures
import html as htmllib
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import http.cookiejar

BASE = "https://fcplcat.fairfaxcounty.gov"

# Common Korean surnames: every spelling in a group is searched together, so
# typing "Lee", "Yi", or "Rhee" all find 이 (library catalogs romanize it "Yi").
SURNAME_GROUPS = [
    ["Kim", "Gim"],
    ["Yi", "Lee", "Rhee"],
    ["Pak", "Park", "Bak"],
    ["Choe", "Choi"],
    ["Chong", "Jeong", "Jung", "Chung"],
    ["Kang", "Gang"],
    ["Cho", "Jo"],
    ["Yun", "Yoon"],
    ["Chang", "Jang"],
    ["Im", "Lim", "Yim"],
    ["Han"],
    ["O", "Oh"],
    ["So", "Seo", "Suh"],
    ["Sin", "Shin"],
    ["Kwon", "Gwon"],
    ["Hwang"],
    ["An", "Ahn"],
    ["Song"],
    ["Yu", "Yoo", "Ryu", "Ryoo"],
    ["Hong"],
    ["Chon", "Jeon"],
    ["Mun", "Moon"],
    ["Pae", "Bae"],
    ["Paek", "Baek", "Paik"],
    ["No", "Noh", "Roh"],
    ["Ko", "Koh", "Go"],
    ["Ha"],
    ["Hyon", "Hyun"],
    ["Cha"],
    ["Chu", "Joo", "Ju"],
    ["Nam"],
    ["Sim", "Shim"],
    ["Kwak", "Gwak"],
    ["Song", "Sung"],
    ["Won"],
    ["Min"],
    ["Pang", "Bang"],
    ["Yang"],
    ["Pyon", "Byun"],
    ["Om", "Eom", "Um"],
]
SURNAME_MAP = {v.lower(): g for g in SURNAME_GROUPS for v in g}

# Korean-script surnames → the romanized group they belong to, so a record
# catalogued as "김솔." lands in the same bucket as "Kim, Hun".
HANGUL_SURNAMES = {
    "김": "Kim", "이": "Yi", "박": "Pak", "최": "Choe", "정": "Chong",
    "강": "Kang", "조": "Cho", "윤": "Yun", "장": "Chang", "임": "Im",
    "한": "Han", "오": "O", "서": "So", "신": "Sin", "권": "Kwon",
    "황": "Hwang", "안": "An", "송": "Song", "유": "Yu", "홍": "Hong",
    "전": "Chon", "문": "Mun", "배": "Pae", "백": "Paek", "노": "No",
    "고": "Ko", "하": "Ha", "현": "Hyon", "차": "Cha", "주": "Chu",
    "남": "Nam", "심": "Sim", "곽": "Kwak", "성": "Song", "원": "Won",
    "민": "Min", "방": "Pang", "양": "Yang", "변": "Pyon", "엄": "Om",
    "손": "Son", "구": "Ku", "허": "Ho", "류": "Yu", "나": "Na",
    "지": "Chi", "길": "Kil", "연": "Yon", "표": "Pyo", "왕": "Wang",
}
HANGUL_SURNAMES_2 = {"남궁": "Namgung", "황보": "Hwangbo",
                     "선우": "Sonu", "독고": "Tokko"}


def strip_marks(text):
    """Ch'oe → Choe, Chŏng → Chong: drop diacritics and apostrophes."""
    import unicodedata
    nfd = unicodedata.normalize("NFD", text)
    plain = "".join(ch for ch in nfd if not unicodedata.combining(ch))
    return re.sub(r"[^A-Za-z]", "", plain)


def audience_of(call):
    """Classify a call number as adult / junior (teen) / children."""
    t = re.sub(r"\s+", " ", (call or "").upper()).strip()
    if not t:
        return "adult"
    rest = t[2:].strip() if t.startswith("KO") else t
    if not rest:
        return "adult"
    if (rest.startswith("BOARDBOOK") or rest.startswith("READ ALONG")
            or rest.startswith("J") or rest.startswith("E ")):
        return "children"
    if rest.startswith("Y"):
        return "junior"
    return "adult"


def surname_of(book):
    """Canonical surname key for a book, from the catalog author when possible,
    else from the Korean author name. Returns '' when it can't be determined."""
    author = (book.get("author") or "").strip()
    raw = ""
    if author and not re.match(r"^[가-힣]", author):
        raw = author.split(",")[0].strip() if "," in author else author.split()[0]
        raw = strip_marks(raw)
    if not raw:
        # fall back to the Korean name, but only for plain Korean names —
        # a transliterated Western name ("나오미 존스") has its family name last
        kr = (book.get("kr_author") or author or "").strip().rstrip(".")
        if re.fullmatch(r"[가-힣]{2,4}", kr):
            raw = HANGUL_SURNAMES_2.get(kr[:2]) or HANGUL_SURNAMES.get(kr[0], "")
    if not raw:
        return ""
    group = SURNAME_MAP.get(raw.lower())
    return (group[0] if group else raw.title())


def surname_label(key):
    """Display label for a surname group, e.g. 'Yi · Lee · Rhee'."""
    group = SURNAME_MAP.get(key.lower())
    return " · ".join(group) if group else key

SORT_MODES = {"newest": "PD", "popular": "MP", "relevance": "RELEVANCE"}

# FCPL "Suggest a Title" page (embedded county form; requires your own
# name/library card, so the tool prepares the details and you submit).
SUGGEST_FORM_URL = "https://research.fairfaxcounty.gov/find-your-next-book/suggest-a-title"
# for titles more than a year old, FCPL may borrow from another library system
ILL_URL = "https://www.fairfaxcounty.gov/library/interlibrary-loans"
# Optional page extras — each stays off while its value is empty.
# Neither is a secret: both end up visible in the published HTML, so set them
# as plain GitHub Actions *variables* (or shell env vars), never as secrets.
# Google Form link for the "의견 보내기 Feedback" links (header + footer).
FEEDBACK_URL = os.environ.get("KBF_FEEDBACK_URL", "")
# GoatCounter site code: "koreanbooks" for https://koreanbooks.goatcounter.com
GOATCOUNTER_CODE = os.environ.get("KBF_GOATCOUNTER_CODE", "")
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) KoreanBookFinder/1.0"
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_FILE = os.path.join(SCRIPT_DIR, "cache.json")
# date + size of the last complete crawl of all Korean books; --rebuild leaves
# out cached books that crawl didn't return (withdrawn from the catalog)
STATE_FILE = os.path.join(SCRIPT_DIR, "catalog_state.json")
PAGE_SIZE = 10  # Polaris PowerPAC returns 10 per ajax page


def log(msg):
    print(msg, flush=True)


# ---------------------------------------------------------------- catalog ---

def make_opener():
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    opener.addheaders = [("User-Agent", UA)]
    return opener


def fetch(opener, url, tries=3):
    for attempt in range(tries):
        try:
            with opener.open(url, timeout=30) as r:
                return r.read()
        except Exception as e:
            if attempt == tries - 1:
                raise
            time.sleep(1.5 * (attempt + 1))


def start_search(opener, ccl_query, sort="PD"):
    """Run the search once so the server session holds the result set."""
    url = (BASE + "/search/searchresults.aspx?ctx=1.1033.0.0.1&type=Boolean&term="
           + urllib.parse.quote(ccl_query) + "&sort=" + sort + "&page=0")
    fetch(opener, url)


def build_query(args):
    """Turn CLI args into a catalog CCL query + a human-readable label."""
    if args.query:
        return args.query, args.query
    if args.keyword:
        return "KW=%s AND LA=KOR" % args.keyword, 'keyword "%s"' % args.keyword

    fmt = "" if args.any_format else " AND TOM=bks"
    if not args.author:
        return "LA=KOR" + fmt, "all Korean books"

    name = args.author.strip()
    # split "Lee" vs "Lee, Minjin" vs "Lee Minjin"
    if "," in name:
        surname, rest = [p.strip() for p in name.split(",", 1)]
    else:
        parts = name.split()
        surname, rest = parts[0], " ".join(parts[1:])

    variants = SURNAME_MAP.get(surname.lower(), [surname])
    if len(variants) > 1:
        au = "(" + " OR ".join("AU=%s" % v for v in variants) + ")"
    else:
        au = "AU=%s" % variants[0]
    q = au + " AND LA=KOR" + fmt
    if rest:
        q += " AND KW=%s" % rest
    label = 'author "%s"' % name
    if len(variants) > 1:
        label += " (%s)" % "/".join(variants)
    return q, label


def get_results_page(opener, page):
    url = BASE + "/search/components/ajaxResults.aspx?page=%d" % page
    return fetch(opener, url).decode("utf-8", "replace")


def parse_results(fragment):
    """Parse one ajaxResults page into a list of book dicts."""
    total = None
    m = re.search(r"(\d[\d,]*)\s*-\s*(\d[\d,]*)\s*of\s*([\d,]+)", fragment)
    if m:
        total = int(m.group(3).replace(",", ""))

    books = []
    # each result starts with its meta column (format icon / pub year / gbs isbn)
    blocks = re.split(r'class="c-title-detail-meta"', fragment)[1:]
    for block in blocks:
        b = {}
        m = re.search(r"title\.aspx\?[^\"]*?cn=(\d+)", block)
        if not m:
            continue
        b["cn"] = m.group(1)
        m = re.search(r'nsm-short-item nsm-e135"[^>]*>(.*?)</span>', block, re.S)
        b["title"] = htmllib.unescape(re.sub(r"<[^>]+>", "", m.group(1))).strip() if m else "?"
        m = re.search(r'nsm-browse-text"[^>]*>(.*?)</span></a>', block, re.S)
        b["author"] = htmllib.unescape(re.sub(r"<[^>]+>", "", m.group(1))).strip() if m else ""
        m = re.search(r"Publication Year: </span><span[^>]*>([^<]+)", block)
        b["year"] = m.group(1).strip() if m else ""
        m = re.search(r"Call Number: </span><span[^>]*>([^<]+)", block)
        b["call"] = htmllib.unescape(m.group(1)).strip() if m else ""
        m = re.search(r"Current Holds: </span><span[^>]*>([^<]+)", block)
        b["holds"] = m.group(1).strip() if m else ""
        m = re.search(r"gbs_ISBN:(\d{10,13})", block)
        b["isbn"] = m.group(1) if m else None
        b["link"] = record_url(b["cn"])
        books.append(b)
    return total, books


def fetch_isbn_from_detail(opener, cn):
    """Fall back to the full-record page to find the ISBN."""
    try:
        html = fetch(opener, BASE + "/search/title.aspx?ctx=1.1033.0.0.1&cn=" + cn
                     ).decode("utf-8", "replace")
    except Exception:
        return None
    m = re.search(r"syndetics\.com/index\.aspx\?isbn=(\d{10,13})", html)
    if m:
        return m.group(1)
    m = re.search(r"ISBN[^<]*</[^>]+>\s*<[^>]*>\s*(\d{10,13})", html)
    return m.group(1) if m else None


# ----------------------------------------------------------------- aladin ---

def decode_korean(raw, header_charset=None):
    """Decode a Korean web page: use the declared charset, else sniff, else try
    UTF-8 strictly and fall back to CP949."""
    if header_charset:
        try:
            return raw.decode(header_charset)
        except (LookupError, UnicodeDecodeError):
            pass
    m = re.search(rb'charset=["\']?([\w-]+)', raw[:2048], re.I)
    if m:
        try:
            return raw.decode(m.group(1).decode("ascii"))
        except (LookupError, UnicodeDecodeError):
            pass
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp949", "replace")



def aladin_lookup(isbn):
    """Look up a book on Aladin by ISBN. Returns dict or None."""
    url = ("https://www.aladin.co.kr/search/wsearchresult.aspx?SearchTarget=Book&SearchWord="
           + urllib.parse.quote(str(isbn)))
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    raw = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read()
                header_cs = r.headers.get_content_charset()
            break
        except Exception:
            time.sleep(2.0 * (attempt + 1))
    if raw is None:
        return None
    text = decode_korean(raw, header_cs)

    tm = re.search(r'<a[^>]*href="([^"]*wproduct\.aspx[^"]*)"[^>]*class="bo3"[^>]*>(?:<b>)?([^<]+)',
                   text)
    if not tm:
        return None
    aladin_url = htmllib.unescape(tm.group(1))
    if aladin_url.startswith("/"):
        aladin_url = "https://www.aladin.co.kr" + aladin_url
    info = {"source": "Aladin", "store_url": aladin_url, "aladin_url": aladin_url,
            "kr_title": htmllib.unescape(tm.group(2)).strip()}

    cm = re.search(r'https://image\.aladin\.co\.kr/product/[^"\' ]+?\.jpg', text)
    if cm:
        cover = cm.group(0)
        info["cover"] = re.sub(r"/cover\d*/", "/cover500/", cover)
        info["cover_small"] = cover

    # author / publisher line, e.g. <a ...AuthorSearch=...>김경</a> (지은이) | <a ...>문학나무</a> | 2017년 5월
    seg = text[tm.end():tm.end() + 5000]
    m3 = re.search(r'AuthorSearch=[^"]*"[^>]*>([^<]+)</a>\s*\(지은이\)', seg, re.I)
    if m3:
        info["kr_author"] = htmllib.unescape(m3.group(1)).strip()
    m4 = re.search(r'PublisherSearch=[^"]*"[^>]*>([^<]+)</a>', seg, re.I)
    if m4:
        info["kr_publisher"] = htmllib.unescape(m4.group(1)).strip()
    m5 = re.search(r"\|\s*(\d{4})년", seg)
    if m5:
        info["kr_year"] = m5.group(1)
    return info


def yes24_lookup(isbn):
    """Fallback bookstore: YES24 carries many out-of-print titles Aladin drops."""
    url = ("https://www.yes24.com/product/search?domain=ALL&query="
           + urllib.parse.quote(str(isbn)))
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    raw = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read()
                header_cs = r.headers.get_content_charset()
            break
        except Exception:
            time.sleep(2.0 * (attempt + 1))
    if raw is None:
        return None
    text = decode_korean(raw, header_cs)

    m = re.search(r'class="gd_name"\s+href="(/product/goods/(\d+))"[^>]*>([^<]+)</a>', text)
    if not m:
        return None
    info = {"source": "YES24",
            "store_url": "https://www.yes24.com" + m.group(1),
            "cover": "https://image.yes24.com/goods/%s/XL" % m.group(2),
            "kr_title": htmllib.unescape(m.group(3)).strip()}

    seg = text[m.end():m.end() + 3000]
    a = re.search(r'info_auth"[^>]*>\s*<a[^>]*>([^<]+)</a>', seg)
    if a:
        info["kr_author"] = htmllib.unescape(a.group(1)).strip()
    p = re.search(r'info_pub"[^>]*>\s*<a[^>]*>([^<]+)</a>', seg)
    if p:
        info["kr_publisher"] = htmllib.unescape(p.group(1)).strip()
    d = re.search(r'info_date"[^>]*>\s*(\d{4})년', seg)
    if d:
        info["kr_year"] = d.group(1)
    return info


def aladin_isbn(product_url):
    """Fetch an Aladin product page and extract the ISBN-13."""
    req = urllib.request.Request(product_url, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            text = decode_korean(r.read(), r.headers.get_content_charset())
    except Exception:
        return None
    m = re.search(r"ISBN(?:13)?\s*:?\s*<[^>]*>\s*(97[89]\d{10})", text)
    if not m:
        m = re.search(r'\b(97[89]\d{10})\b', text)
    return m.group(1) if m else None


# ------------------------------------------------------------------ cache ---

def load_cache():
    if os.path.exists(CACHE_FILE):
        try:
            with open(CACHE_FILE, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def save_cache(cache):
    with open(CACHE_FILE, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, indent=1)


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=1)


# ----------------------------------------------------------------- report ---

HTML_HEAD = """<!doctype html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Korean Books — __QUERY__</title>
<!-- home-screen icon; the files live in site/ (the published phone page) -->
<link rel="manifest" href="manifest.webmanifest?v=2">
<link rel="icon" type="image/png" sizes="32x32" href="favicon-32.png?v=2">
<link rel="apple-touch-icon" href="apple-touch-icon.png?v=2">
<meta name="theme-color" content="#faf5ec">
<style>
  :root { --bg:#f6f4ef; --card:#ffffff; --ink:#1c1b18; --sub:#6b675e;
          --accent:#0f6b5c; --line:#e5e1d8; }
  * { box-sizing:border-box; }
  body { margin:0; background:var(--bg); color:var(--ink);
         font-family:'Segoe UI','Malgun Gothic',AppleGothic,sans-serif; }
  header { padding:28px 32px 12px; }
  h1 { margin:0 0 4px; font-size:22px; }
  .meta { color:var(--sub); font-size:13px; }
  .controls { display:flex; gap:10px; padding:12px 32px 4px; flex-wrap:wrap;
              align-items:center; }
  .controls input, .controls select {
      padding:8px 12px; border:1px solid var(--line); border-radius:8px;
      font-size:14px; background:var(--card); color:var(--ink); }
  .controls input[type=search] { min-width:240px; }
  .pager { display:flex; gap:8px; padding:10px 32px 0; align-items:center;
           flex-wrap:wrap; }
  .pager button { padding:7px 14px; border:1px solid var(--line); border-radius:8px;
                  background:var(--card); color:var(--ink); font-size:14px;
                  cursor:pointer; font-weight:600; }
  .pager button:hover:not(:disabled) { border-color:var(--accent);
                                       color:var(--accent); }
  .pager button:disabled { opacity:.4; cursor:default; }
  .pageinfo { font-size:13px; color:var(--sub); }
  .pager--bottom { padding:4px 32px 40px; border-top:1px solid var(--line);
                   margin-top:8px; padding-top:18px; }
  .nojs { margin:14px 32px 0; padding:12px 16px; border-radius:10px;
          background:#fdf0d5; border:1px solid #e8d5a8; color:#6b5220;
          font-size:13.5px; line-height:1.55; }
  #grid { display:grid; grid-template-columns:repeat(auto-fill,minmax(min(330px,100%),1fr));
          gap:14px; padding:18px 32px 48px; }
  .card { background:var(--card); border:1px solid var(--line); border-radius:12px;
          padding:14px; display:flex; gap:14px;
          content-visibility:auto; contain-intrinsic-size:168px; }
  .cover { width:96px; min-width:96px; height:138px; border-radius:6px;
           background:#eceae3 center/cover no-repeat; border:1px solid var(--line);
           display:flex; align-items:center; justify-content:center;
           color:var(--sub); font-size:11px; text-align:center; overflow:hidden; }
  .cover img { width:100%; height:100%; object-fit:cover; }
  .kr { font-size:16px; font-weight:700; line-height:1.35; margin:0 0 2px; }
  .kr a { color:var(--ink); text-decoration:none; }
  .kr a:hover { color:var(--accent); }
  .rom { font-size:12.5px; color:var(--sub); font-style:italic; margin:0 0 6px; }
  .info { font-size:12.5px; color:var(--sub); line-height:1.5; }
  .info b { color:var(--ink); font-weight:600; }
  .links { margin-top:8px; font-size:12.5px; }
  .links a { color:var(--accent); text-decoration:none; margin-right:12px;
             font-weight:600; }
  .links a:hover { text-decoration:underline; }
  .nomatch { opacity:.75; }
  .badge { display:inline-block; font-size:10.5px; padding:1px 7px;
           border-radius:99px; background:#efe9dc; color:#7a6a45; margin-left:6px;
           vertical-align:middle; }
  .badge--new { background:#dcefe3; color:#0f6b5c; font-weight:700; }
  .chk { display:flex; align-items:center; gap:6px; font-size:13px;
         color:var(--sub); white-space:nowrap; }
  .count { align-self:center; font-size:13px; color:var(--sub); }
  /* .card sets display:flex, which beats the browser's built-in [hidden] rule,
     so filtered-out cards stayed visible without this */
  [hidden] { display:none !important; }
  .acct { margin-top:8px; font-size:13px; color:var(--sub); display:flex;
          flex-wrap:wrap; gap:6px 14px; align-items:center; }
  .acct a { color:var(--accent); font-weight:600; text-decoration:none; }
  .acct a:hover { text-decoration:underline; }
  .holdbar { position:fixed; left:12px; right:12px; bottom:12px; z-index:10; max-width:720px;
             margin:0 auto; display:flex; gap:10px; align-items:center; flex-wrap:wrap;
             background:var(--ink); color:#fff; padding:12px 14px; border-radius:12px;
             box-shadow:0 6px 24px rgba(0,0,0,.25); font-size:14px; line-height:1.4; }
  .holdbar div { flex:1 1 220px; min-width:0; }
  .holdbar i { display:block; color:#cfd8d4; font-size:12.5px; }
  .holdbar a { background:#e8b04b; color:#1c1b18; font-weight:700; padding:10px 14px;
               border-radius:8px; text-decoration:none; white-space:nowrap; }
  .holdbar button { background:none; border:0; color:#fff; font-size:18px; padding:6px 8px;
                    cursor:pointer; }
  .req { margin-top:10px; max-width:720px; background:var(--card);
         border:1px solid var(--line); border-radius:10px; padding:0 14px;
         font-size:13.5px; }
  .req summary { cursor:pointer; padding:10px 0; font-weight:600; color:var(--accent); }
  .req ol { margin:0 0 12px; padding-left:20px; line-height:1.6; }
  .req li { margin-bottom:6px; }
  .req a, .empty a { color:var(--accent); font-weight:600; }
  .req-find { display:flex; gap:6px; margin-top:6px; }
  .req-find input { flex:1; min-width:0; padding:8px 10px; border:1px solid var(--line);
                    border-radius:8px; font-size:14px; background:var(--bg); color:var(--ink); }
  .req-find button { padding:8px 12px; border:0; border-radius:8px; background:var(--accent);
                     color:#fff; font-weight:600; font-size:14px; cursor:pointer; }
  .empty { margin:0 32px 24px; padding:16px; background:var(--card);
           border:1px dashed var(--line); border-radius:12px; font-size:14px;
           line-height:1.7; }
  .empty a { margin-right:14px; display:inline-block; }
  .foot { padding:0 32px 40px; font-size:13.5px; color:var(--sub); line-height:1.7; }
  .foot a { color:var(--accent); font-weight:600; white-space:nowrap; }

  /* phones */
  @media (max-width:600px) {
    header { padding:16px 14px 6px; }
    h1 { font-size:18px; line-height:1.3; }
    .meta { font-size:12px; }
    .acct { gap:0 18px; }
    .acct-label { flex-basis:100%; }
    .acct a { padding:6px 0; }
    .controls { padding:8px 14px 2px; gap:8px; }
    .controls > * { flex:1 1 calc(50% - 4px); min-width:0; }
    .controls input, .controls select { font-size:16px; padding:10px; width:100%; }
    .controls input[type=search] { flex-basis:100%; min-width:0; }
    .chk { white-space:normal; font-size:14px; }
    .chk input { width:20px; height:20px; flex:none; }
    .pager { padding:10px 14px 0; }
    .pager button { padding:10px 16px; }
    .pager--bottom { padding:14px 14px 32px; }
    #grid { gap:10px; padding:12px 12px 32px; }
    .card { padding:10px; gap:12px; contain-intrinsic-size:136px; }
    .cover { width:72px; min-width:72px; height:104px; }
    .kr { font-size:15px; }
    .links a { display:inline-block; padding:6px 0; margin-right:16px; }
    .req { font-size:14px; }
    .req-find input, .req-find button { font-size:16px; padding:10px; }
    .empty { margin:0 12px 20px; }
    .empty a { padding:6px 0; }
    .foot { padding:0 14px 32px; }
    .foot a { display:inline-block; padding:6px 0; }
  }
</style>
</head>
<body>
<header>
  <h1>Korean Books at Fairfax County Public Library</h1>
  <div class="meta">Search: <b>__QUERY__</b> · __COUNT__ books shown (of __TOTAL__ in catalog) · generated __DATE__</div>
  <div class="acct"><span class="acct-label">도서관 계정 Library account:</span>
    <a href="__BASE__/logon.aspx?ctx=1.1033.0.0.1" target="fcpl">로그인 Log in</a>
    <a href="__BASE__/patronaccount/requests.aspx?ctx=1.1033.0.0.1" target="fcpl">예약 My holds</a>
    <a href="__BASE__/patronaccount/itemsout.aspx?ctx=1.1033.0.0.1" target="fcpl">대출 중 Checked out</a>
    <a href="__SUGGEST__" target="_blank" rel="noopener">도서 신청 Suggest a title</a>
    __FEEDBACK_LINK__
  </div>
  <details class="req">
    <summary>도서관에 없는 책 신청하기 · Request a book</summary>
    <ol>
      <li>먼저 아래 검색창에서 찾아보세요. <i>Search this page first.</i></li>
      <li>알라딘에서 정확한 제목·저자·출판사·ISBN을 확인하세요.
        <form class="req-find" id="reqFind">
          <input id="reqQ" type="search" placeholder="책 제목 또는 저자 Title or author">
          <button type="submit">알라딘 검색</button>
        </form></li>
      <li><a href="__SUGGEST__" target="_blank" rel="noopener">도서 구입 신청 Suggest a Title</a>
        양식에 입력하고 <b>Korean-language book</b>이라고 적어 주세요.
        도서관 카드가 필요하고, 1주일에 7권까지 신청할 수 있어요.</li>
      <li>출간된 지 1년이 넘은 책은
        <a href="__ILL__" target="_blank" rel="noopener">상호대차 Interlibrary Loan</a>으로
        다른 도서관에서 빌릴 수도 있어요.</li>
    </ol>
  </details>
</header>
<div class="nojs" id="nojs">
  <b>This preview can't run the page.</b> Filters, paging and links only work in
  a real browser — open <code>__FILENAME__</code> from your korean-book-finder folder
  (double-click it), not in an app preview pane.
</div>
<div class="controls">
  <input id="q" type="search" placeholder="Filter: 한국어 제목, romanized, author…">
  <select id="aud">
    <option value="">All ages</option>
    <option value="adult">성인 Adult</option>
    <option value="junior">청소년 Junior / Teen</option>
    <option value="children">어린이 Children</option>
  </select>
  <select id="sur">__SURNAMES__</select>
  <select id="sort">
    <option value="pos">Catalog order</option>
    <option value="year_desc">Newest first</option>
    <option value="year_asc">Oldest first</option>
  </select>
  <label class="chk"><input type="checkbox" id="onlyun">
    한글 제목 못 찾은 책만</label>
</div>
<div class="pager">
  <button class="js-prev">&laquo; Prev</button>
  <button class="js-next">Next &raquo;</button>
  <select id="per">
    <option value="20">20 / page</option>
    <option value="50" selected>50 / page</option>
    <option value="100">100 / page</option>
    <option value="200">200 / page</option>
    <option value="0">Show all</option>
  </select>
  <span class="js-count pageinfo"></span>
</div>
<div id="grid">
"""

HTML_TAIL = """</div>
<div class="empty" id="empty" hidden>
  찾는 책이 없나요? <i>Not at the library?</i><br>
  <a href="__SUGGEST__" target="_blank" rel="noopener">도서 구입 신청 Suggest a Title</a>
  <a id="emptyAladin" href="#" target="_blank" rel="noopener">알라딘에서 찾기 Search Aladin</a>
</div>
<div class="pager pager--bottom">
  <button class="js-prev">&laquo; Prev</button>
  <button class="js-next">Next &raquo;</button>
  <span class="js-count pageinfo"></span>
</div>
<div class="holdbar" id="holdbar" hidden>
  <div>로그인하셨나요? <b id="holdTitle"></b>
    <i>Logged in? Open the book, then tap Place Hold or Add to My List.</i></div>
  <a id="holdOpen" href="#" target="fcpl">책 열기 Open book</a>
  <button id="holdClose" type="button" aria-label="닫기 Close">✕</button>
</div>
__FOOTER__<script>
// JS is running, so the "static preview" warning is not needed
document.getElementById('nojs').hidden = true;

var CARDS = Array.prototype.slice.call(document.querySelectorAll('.card'));
var MATCHED = CARDS;
var page = 1, filterTimer = null;

function setAll(sel, fn) {
  Array.prototype.forEach.call(document.querySelectorAll(sel), fn);
}

function perPage() {
  var v = +document.getElementById('per').value;
  return v > 0 ? v : Infinity;
}

function computeMatches() {
  var q = document.getElementById('q').value.trim().toLowerCase();
  var aud = document.getElementById('aud').value;
  var sur = document.getElementById('sur').value;
  var onlyUn = document.getElementById('onlyun').checked;
  MATCHED = CARDS.filter(function(c) {
    if (q && c.dataset.search.indexOf(q) < 0) return false;
    if (aud && c.dataset.aud !== aud) return false;
    if (sur && c.dataset.sur !== sur) return false;
    if (onlyUn && !c.classList.contains('nomatch')) return false;
    return true;
  });
}

function render() {
  var per = perPage();
  var pages = Math.max(1, Math.ceil(MATCHED.length / per));
  if (page > pages) page = pages;
  if (page < 1) page = 1;
  var start = (page - 1) * (per === Infinity ? 0 : per);
  var visible = per === Infinity ? MATCHED : MATCHED.slice(start, start + per);

  var show = new Set(visible);
  for (var i = 0; i < CARDS.length; i++) {
    var c = CARDS[i], ok = show.has(c);
    if (c.hidden === ok) c.hidden = !ok;   // only write when it changes
  }

  setAll('.js-prev', function(el) { el.disabled = (page <= 1); });
  setAll('.js-next', function(el) { el.disabled = (page >= pages); });
  var info;
  if (MATCHED.length === 0) {
    info = 'No books match these filters';
  } else if (per === Infinity) {
    info = 'Showing all ' + MATCHED.length + ' books';
  } else {
    info = 'Showing ' + (start + 1) + '\\u2013' + (start + visible.length) +
           ' of ' + MATCHED.length + '  ·  page ' + page + ' of ' + pages;
  }
  if (MATCHED.length !== CARDS.length && MATCHED.length)
    info += '  (filtered from ' + CARDS.length + ')';
  setAll('.js-count', function(el) { el.textContent = info; });

  // nothing matched: offer to request the book, searching Aladin for the typed text
  document.getElementById('empty').hidden = MATCHED.length !== 0;
  var q = document.getElementById('q').value.trim(), ala = document.getElementById('emptyAladin');
  ala.hidden = !q;
  if (q) ala.href = ALADIN + encodeURIComponent(q);
}

function runFilter() { computeMatches(); page = 1; render(); }

function applyFilter() {
  clearTimeout(filterTimer);
  filterTimer = setTimeout(runFilter, 120);
}

function setPer() { page = 1; render(); }

function goPage(delta) {
  page += delta;
  render();
  window.scrollTo({top: 0, behavior: 'smooth'});
}

function applySort() {
  var mode = document.getElementById('sort').value;
  var grid = document.getElementById('grid');
  var cards = Array.prototype.slice.call(grid.children);
  cards.sort(function(a, b) {
    if (mode === 'pos') return (+a.dataset.pos) - (+b.dataset.pos);
    var ya = +a.dataset.year || 0, yb = +b.dataset.year || 0;
    return mode === 'year_desc' ? yb - ya : ya - yb;
  });
  var frag = document.createDocumentFragment();
  cards.forEach(function(c) { frag.appendChild(c); });
  grid.appendChild(frag);
  CARDS = cards;
  runFilter();
}

// wire everything up with real listeners (inline on* handlers are stripped by
// some sandboxed preview panes, which made the filters look broken)
document.getElementById('q').addEventListener('input', applyFilter);
['aud', 'sur', 'onlyun'].forEach(function(id) {
  document.getElementById(id).addEventListener('change', runFilter);
});
document.getElementById('sort').addEventListener('change', applySort);
document.getElementById('per').addEventListener('change', setPer);

var ALADIN = 'https://www.aladin.co.kr/search/wsearchresult.aspx?SearchTarget=Book&SearchWord=';
document.getElementById('reqFind').addEventListener('submit', function(e) {
  e.preventDefault();
  var q = document.getElementById('reqQ').value.trim();
  if (q) window.open(ALADIN + encodeURIComponent(q), '_blank', 'noopener');
});

// "Log in & hold": the library forgets the book if you log in partway through
// Place Hold, so remember it here and offer to reopen it once you're logged in
var HOLD_KEY = 'pendingHold', HOLD_TTL = 30 * 60 * 1000;
function showHoldBar() {
  var p = null;
  try { p = JSON.parse(localStorage.getItem(HOLD_KEY)); } catch (e) {}
  var bar = document.getElementById('holdbar');
  if (!p || !p.url || Date.now() - p.t > HOLD_TTL) { bar.hidden = true; return; }
  document.getElementById('holdTitle').textContent = (p.title || '').slice(0, 60);
  document.getElementById('holdOpen').href = p.url;
  bar.hidden = false;
}
function clearHold() {
  try { localStorage.removeItem(HOLD_KEY); } catch (e) {}
  showHoldBar();
}
document.getElementById('grid').addEventListener('click', function(e) {
  var a = e.target.closest && e.target.closest('.js-hold');
  if (!a) return;
  try {
    localStorage.setItem(HOLD_KEY, JSON.stringify(
      {url: a.dataset.record, title: a.dataset.title, t: Date.now()}));
  } catch (err) {}
  setTimeout(showHoldBar, 300);
});
document.getElementById('holdOpen').addEventListener('click', function() { setTimeout(clearHold, 300); });
document.getElementById('holdClose').addEventListener('click', clearHold);
// coming back from the library tab: phones fire different events for this
document.addEventListener('visibilitychange', showHoldBar);
window.addEventListener('focus', showHoldBar);
window.addEventListener('pageshow', showHoldBar);
showHoldBar();
setAll('.js-prev', function(el) {
  el.addEventListener('click', function() { goPage(-1); });
});
setAll('.js-next', function(el) {
  el.addEventListener('click', function() { goPage(1); });
});

document.addEventListener('keydown', function(e) {
  if (e.target.tagName === 'INPUT' || e.target.tagName === 'SELECT') return;
  if (e.key === 'ArrowRight' && !document.querySelector('.js-next').disabled) goPage(1);
  if (e.key === 'ArrowLeft' && !document.querySelector('.js-prev').disabled) goPage(-1);
});

runFilter();
</script>
__COUNTER__</body>
</html>
"""


def esc(s):
    return htmllib.escape(s or "")


def render_card(pos, b):
    kr_title = b.get("kr_title")
    # the card shows a ~96px thumbnail, so prefer Aladin's 200px image over the
    # 500px one — much less data on a phone
    cover = b.get("cover_small") or b.get("cover")
    store_url = b.get("store_url") or b.get("aladin_url")
    store_name = b.get("source") or ("Aladin" if b.get("aladin_url") else None)
    search_blob = " ".join(filter(None, [
        b.get("kr_title"), b.get("kr_author"), b.get("title"),
        b.get("author"), b.get("call"), str(b.get("year", ""))])).lower()

    link_attrs = 'target="_blank" rel="noopener noreferrer"'
    if cover:
        cover_html = '<a href="%s" %s><img src="%s" alt="cover" loading="lazy" onerror="this.parentNode.parentNode.textContent=\'no cover\'"></a>' % (
            esc(store_url or cover), link_attrs, esc(cover))
    else:
        cover_html = "no cover"

    new_badge = ' <span class="badge badge--new">NEW</span>' if b.get("is_new") else ""
    if kr_title:
        title_html = '<div class="kr"><a href="%s" %s>%s</a>%s</div><div class="rom">%s</div>' % (
            esc(store_url or "#"), link_attrs, esc(kr_title), new_badge, esc(b["title"]))
    else:
        title_html = '<div class="kr">%s <span class="badge">한글 제목 못 찾음</span>%s</div>' % (
            esc(b["title"]), new_badge)

    info_bits = []
    if b.get("kr_author"):
        info_bits.append("<b>%s</b>" % esc(b["kr_author"]))
    if b.get("author"):
        info_bits.append(esc(b["author"]))
    line1 = " · ".join(info_bits)
    line2_bits = []
    if b.get("kr_publisher"):
        line2_bits.append(esc(b["kr_publisher"]))
    if b.get("year"):
        line2_bits.append(esc(str(b["year"])))
    if b.get("call"):
        line2_bits.append("<b>%s</b>" % esc(b["call"]))
    line2 = " · ".join(line2_bits)

    # always rebuild from the control number so links cached by older
    # versions (which lacked `pos` and bounced to the search page) are fixed.
    # Library pages share one named tab: Place Hold acts on the book the
    # session opened last, so a stale second library tab could hold the wrong book.
    lib_attrs = 'target="fcpl"'
    links = []
    if b.get("cn"):
        # the only library link: log in first (the library loses the book if you
        # log in partway through Place Hold); the page script remembers this book
        # and the bar at the bottom reopens it once you're logged in
        links.append('<a class="js-hold" href="%s" %s data-record="%s" data-title="%s">'
                     '로그인 후 예약 Log in &amp; hold</a>'
                     % (esc(hold_login_url(b["cn"])), lib_attrs, esc(record_url(b["cn"])),
                        esc(kr_title or b.get("title"))))
    if store_url:
        links.append('<a href="%s" %s>%s</a>' % (
            esc(store_url), link_attrs, esc(store_name or "Bookstore")))
    elif b.get("isbn"):
        links.append('<a href="https://search.naver.com/search.naver?query=%s" %s>Search Naver</a>'
                     % (esc(b["isbn"]), link_attrs))

    return ('<div class="card%s" data-pos="%d" data-year="%s" data-aud="%s" '
            'data-sur="%s" data-search="%s">'
            '<div class="cover">%s</div><div style="min-width:0">%s'
            '<div class="info">%s<br>%s</div><div class="links">%s</div>'
            '</div></div>\n') % (
        "" if kr_title else " nomatch", pos, esc(str(b.get("year", ""))),
        esc(audience_of(b.get("call"))), esc(surname_of(b)),
        esc(search_blob), cover_html, title_html, line1, line2, "".join(links))


def surname_options(books):
    """<option> list for the author filter, most common surnames first."""
    counts = collections.Counter(surname_of(b) for b in books)
    counts.pop("", None)
    opts = ['<option value="">All authors</option>']
    for key, n in counts.most_common():
        if n < 2:
            continue
        opts.append('<option value="%s">%s (%d)</option>'
                    % (esc(key), esc(surname_label(key)), n))
    return "".join(opts)


def render_report(query, total, books, out_path):
    # optional extras, switched on by filling in FEEDBACK_URL / GOATCOUNTER_CODE
    feedback_link = footer = counter = ""
    if FEEDBACK_URL:
        feedback_link = ('<a href="%s" target="_blank" rel="noopener">의견 보내기 Feedback</a>'
                         % esc(FEEDBACK_URL))
        footer = ('<footer class="foot">잘못된 제목·표지나 원하는 기능이 있나요? '
                  '<i>Wrong title, broken link, or an idea?</i> %s</footer>\n' % feedback_link)
    if GOATCOUNTER_CODE:
        # no cookies; GoatCounter skips local file:// and localhost views itself
        counter = ('<script data-goatcounter="https://%s.goatcounter.com/count" '
                   'async src="https://gc.zgo.at/count.js"></script>\n' % esc(GOATCOUNTER_CODE))
    head = (HTML_HEAD
            .replace("__SURNAMES__", surname_options(books))
            .replace("__BASE__", BASE)
            .replace("__SUGGEST__", SUGGEST_FORM_URL)
            .replace("__ILL__", ILL_URL)
            .replace("__FEEDBACK_LINK__", feedback_link)
            .replace("__FILENAME__", esc(os.path.basename(out_path)))
            .replace("__QUERY__", esc(query))
            .replace("__COUNT__", str(len(books)))
            .replace("__TOTAL__", str(total if total is not None else "?"))
            .replace("__DATE__", time.strftime("%Y-%m-%d %H:%M")))
    cards = [render_card(i, b) for i, b in enumerate(books)]
    with open(out_path, "w", encoding="utf-8") as f:
        tail = (HTML_TAIL.replace("__SUGGEST__", SUGGEST_FORM_URL)
                .replace("__FOOTER__", footer)
                .replace("__COUNTER__", counter))
        f.write(head + "".join(cards) + tail)


# ---------------------------------------------------------------- request ---

def fcpl_owns_isbn(isbn):
    """Check whether FCPL owns a book with this ISBN. Returns (count, first_book)."""
    opener = make_opener()
    start_search(opener, "ISBN=%s" % isbn, "RELEVANCE")
    total, books = parse_results(get_results_page(opener, 1))
    return (total or 0), (books[0] if books else None)


def request_book(term):
    """Look a book up on Aladin (Korean title or ISBN), check whether FCPL owns
    it, and if not, prepare a Suggest-a-Title submission."""
    log('Looking up "%s" on Aladin…' % term)
    info = aladin_lookup(term)
    if not info:
        log("Not found on Aladin. Try the exact Korean title, or an ISBN.")
        log("Suggestion form: " + SUGGEST_FORM_URL)
        return

    isbn = term if re.fullmatch(r"97[89]\d{10}", term) else None
    if not isbn and info.get("aladin_url"):
        isbn = aladin_isbn(info["aladin_url"])

    log("")
    log("  Title:     %s" % info.get("kr_title", "?"))
    log("  Author:    %s" % info.get("kr_author", "?"))
    log("  Publisher: %s (%s)" % (info.get("kr_publisher", "?"),
                                  info.get("kr_year", "?")))
    log("  ISBN:      %s" % (isbn or "?"))
    log("  Aladin:    %s" % info.get("aladin_url", ""))
    log("")

    if isbn:
        count, first = fcpl_owns_isbn(isbn)
        if count:
            log("ALREADY AT FCPL (%d record%s) — no need to request:" %
                (count, "s" if count > 1 else ""))
            if first:
                log("  %s (%s)  %s" % (first["title"], first.get("year", ""),
                                       first["link"]))
            return
        log("Not in the FCPL catalog (by ISBN).")
    else:
        log("Could not confirm the ISBN — check the catalog manually before requesting.")

    # other editions can carry different ISBNs, so also check by title
    base_title = re.sub(r"[\(\[].*?[\)\]]", "", info.get("kr_title", "")).strip()
    if base_title:
        opener = make_opener()
        start_search(opener, "KW=%s AND LA=KOR" % base_title, "RELEVANCE")
        t2, similar = parse_results(get_results_page(opener, 1))
        if similar:
            log("But %d catalog record(s) match the title — possibly another edition:" % (t2 or len(similar)))
            for s in similar[:3]:
                log("  %s (%s)  %s" % (s["title"], s.get("year", ""), s["link"]))

    log("")
    log("To request it, open the Suggest-a-Title form and paste the details above")
    log("(add a note that it is a Korean-language book):")
    log("  " + SUGGEST_FORM_URL)
    try:
        import webbrowser
        webbrowser.open(SUGGEST_FORM_URL)
        log("(opened the form in your browser)")
    except Exception:
        pass


# ------------------------------------------------------------------- main ---

CACHE_FIELDS = ("cn", "title", "author", "year", "call", "holds", "link",
                "isbn", "kr_title", "kr_author", "kr_publisher", "kr_year",
                "cover", "cover_small", "store_url", "aladin_url", "source")


def record_url(cn):
    """Permalink to a catalog record. Polaris needs `pos` — without it the
    request bounces back to the search page instead of opening the book."""
    return (BASE + "/search/title.aspx?ctx=1.1033.0.0.1&pos=1&cn=%s" % cn)


def hold_login_url(cn):
    """Library login asking to return to this book (src=). Polaris doesn't
    document src and FCPL may still land on Items Out, so the report page also
    remembers the book and offers to reopen it once you're logged in. The
    catalog's own Place Hold logs in on request.aspx?pos=1, which names no book
    and loses it after login; being logged in before opening the book avoids that."""
    return (BASE + "/logon.aspx?ctx=1.1033.0.0.1&src="
            + urllib.parse.quote(record_url(cn), safe=""))


def year_num(value):
    """Catalog years can be 'uuuu', '19uu', '[2017]' etc. — get a sortable int."""
    m = re.search(r"\d{4}", str(value or ""))
    return int(m.group(0)) if m else 0


def cache_entry(b, cached):
    """Build the cache record: catalog fields + Korean data, keeping first_seen."""
    entry = {k: b.get(k) for k in CACHE_FIELDS if b.get(k)}
    entry["first_seen"] = (cached or {}).get("first_seen", time.strftime("%Y-%m-%d"))
    # only called for books that just came back from a catalog search
    entry["last_seen"] = time.strftime("%Y-%m-%d")
    return entry


def enrich_book(opener, cache, b, delay, retry_misses=False):
    """Fill in isbn + Korean data for one book, using cache when possible."""
    cached = cache.get(b["cn"])
    if cached is not None:
        b.update(cached)
        b["is_new"] = False
        # a cached miss is only worth re-trying when asked
        if cached.get("kr_title") or not retry_misses:
            cache[b["cn"]] = cache_entry(b, cached)
            return b
    else:
        b["is_new"] = True
    if not b.get("isbn"):
        b["isbn"] = fetch_isbn_from_detail(opener, b["cn"])
        time.sleep(delay)
    if b.get("isbn"):
        info = aladin_lookup(b["isbn"]) or yes24_lookup(b["isbn"])
        time.sleep(delay)
        if info:
            b.update(info)
    cache[b["cn"]] = cache_entry(b, cached)
    return b


def main():
    if os.name == "nt":
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass

    ap = argparse.ArgumentParser(
        description="Find Korean books at FCPL with real Korean titles + covers",
        epilog="Examples:  %(prog)s                (all Korean books, newest first)\n"
               "           %(prog)s Lee            (surname; Yi/Lee/Rhee searched together)\n"
               "           %(prog)s \"Kim, Hana\"    (specific author)\n"
               "           %(prog)s --sort popular --max 100",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("author", nargs="?",
                    help="Author or surname (e.g. Kim, Lee, 'Kim, Hana'). "
                         "Omit to browse ALL Korean books.")
    ap.add_argument("--keyword", help="Keyword search instead of author search")
    ap.add_argument("--query", help="Raw CCL query, e.g. \"AU=Kim AND LA=KOR AND PD>2020\"")
    ap.add_argument("--sort", choices=sorted(SORT_MODES), default="newest",
                    help="Result order (default: newest)")
    ap.add_argument("--max", type=int, default=50, help="Max results to fetch (default 50)")
    ap.add_argument("--any-format", action="store_true",
                    help="Include non-book items (DVDs etc.)")
    ap.add_argument("--only-new", action="store_true",
                    help="Report only books not seen in any previous run")
    ap.add_argument("--retry-misses", action="store_true",
                    help="Re-attempt books whose Korean title wasn't found before")
    ap.add_argument("--require-complete", action="store_true",
                    help="Fail unless the crawl covered the whole catalog. For "
                         "automation: a --max smaller than the collection would "
                         "otherwise drop the oldest books without any error.")
    ap.add_argument("--rebuild", action="store_true",
                    help="Regenerate the HTML from cache only (no network)")
    ap.add_argument("--request", metavar="TITLE_OR_ISBN",
                    help="Check if FCPL owns a book (Korean title or ISBN); "
                         "if not, prepare a purchase suggestion")
    ap.add_argument("--out", help="Output HTML file")
    ap.add_argument("--delay", type=float, default=0.25, help="Delay between requests")
    ap.add_argument("--workers", type=int, default=4, help="Parallel lookups (default 4)")
    args = ap.parse_args()

    if args.request:
        request_book(args.request)
        return

    ccl, label = build_query(args)
    label += ", %s first" % args.sort if args.sort != "relevance" else ""

    out_path = args.out or os.path.join(
        SCRIPT_DIR, "korean_books_%s.html" % re.sub(r"\W+", "_", label).strip("_"))

    if args.rebuild:
        cache = load_cache()
        books = [dict(v, cn=cn) for cn, v in cache.items() if v.get("title")]
        if not books:
            log("Cache has no catalog details yet — run a normal search once first.")
            return
        total = len(cache)
        state = load_state()
        if state:
            listed = [b for b in books if b.get("last_seen", "") >= state["full_crawl"]]
            log("Leaving out %d books no longer in the catalog (last full crawl %s)."
                % (len(books) - len(listed), state["full_crawl"]))
            books, total = listed, state["total"]
        books.sort(key=lambda b: -year_num(b.get("year")))
        books = books[:args.max] if args.max < len(books) else books
        matched = sum(1 for b in books if b.get("kr_title"))
        log("Rebuilding from cache: %d books (%d with Korean titles)."
            % (len(books), matched))
        render_report(label + " (from cache)", total, books, out_path)
        log("Report written: %s" % out_path)
        return

    opener = make_opener()
    log("Searching FCPL catalog: %s (sort: %s)" % (ccl, args.sort))
    start_search(opener, ccl, SORT_MODES[args.sort])

    total = None
    books = []
    page = 1
    while len(books) < args.max:
        frag = get_results_page(opener, page)
        t, batch = parse_results(frag)
        if t is not None:
            total = t
        if not batch:
            break
        books.extend(batch)
        log("  page %d: %d results (have %d%s)" % (
            page, len(batch), len(books), "/%d" % total if total else ""))
        if total is not None and len(books) >= total:
            break
        page += 1
        time.sleep(args.delay)
    # Automation asks for the whole collection. If --max is below what the
    # catalog lists, the newest-first crawl stops early and the oldest books
    # quietly vanish from the page, with no error to notice. Refuse instead,
    # before the slow lookups, so the run fails loudly and mails you.
    if args.require_complete:
        if total is None:
            log("ERROR: could not read the catalog total, so this crawl "
                "cannot be confirmed complete.")
            sys.exit(1)
        if args.max < total:
            log("ERROR: the catalog lists %d books but --max is %d. The "
                "oldest %d would be dropped — raise --max."
                % (total, args.max, total - args.max))
            sys.exit(1)
        if len(books) < total:
            log("ERROR: the catalog lists %d books but only %d came back; "
                "the result pages stopped early." % (total, len(books)))
            sys.exit(1)

    books = books[:args.max]
    if not books:
        log("No results found.")
        return

    log("Looking up Korean titles + covers on Aladin (%d books)…" % len(books))
    cache = load_cache()
    done = [0]
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as ex:
        def work(b):
            enrich_book(opener, cache, b, args.delay, args.retry_misses)
            done[0] += 1
            if done[0] % 10 == 0:
                log("  %d/%d…" % (done[0], len(books)))
            return b
        list(ex.map(work, books))
    save_cache(cache)
    # a crawl that returned every Korean book defines what the catalog lists
    # now; a partial or filtered one must not, or --rebuild would drop books
    if (not (args.author or args.keyword or args.query or args.any_format)
            and total is not None and len(books) >= total):
        save_state({"full_crawl": time.strftime("%Y-%m-%d"), "total": total})
        log("Full catalog crawl: %d books currently listed." % total)

    matched = sum(1 for b in books if b.get("kr_title"))
    new_count = sum(1 for b in books if b.get("is_new"))
    log("Matched %d/%d books with Korean titles/covers (%d new since last run)."
        % (matched, len(books), new_count))

    if args.only_new:
        books = [b for b in books if b.get("is_new")]
        label = "NEW " + label
        if not books:
            log("No new books since the last run — no report written.")
            return
        out_path = args.out or os.path.join(
            SCRIPT_DIR, "korean_books_%s.html" % re.sub(r"\W+", "_", label).strip("_"))

    render_report(label, total, books, out_path)
    log("Report written: %s" % out_path)


if __name__ == "__main__":
    main()
