import os
import re
import time
import glob
import random
import threading
from urllib.parse import urljoin, unquote
from concurrent.futures import ThreadPoolExecutor, as_completed
import cloudscraper
import requests
from bs4 import BeautifulSoup

# ---- Gallery speed settings ----
MAX_WORKERS = 5  # 3 = safe, 5 = fast, 8+ = ban risk
PAGE_RETRIES = 4
IMG_RETRIES = 4

# resume check covers every media type (mp4/webm included)
MEDIA_EXTS = ("jpg", "jpeg", "png", "webp", "gif", "avif", "mp4", "webm", "m4v", "mov")

_thread_local = threading.local()
_print_lock = threading.Lock()

try:
    # Windows console cp1252/codepage crashed on emoji prints (UnicodeEncodeError)
    import sys as _sys
    if hasattr(_sys.stdout, 'reconfigure'):
        _sys.stdout.reconfigure(errors='replace')
    if hasattr(_sys.stderr, 'reconfigure'):
        _sys.stderr.reconfigure(errors='replace')
except Exception:
    pass


def _thread_log(msg):
    with _print_lock:
        try:
            print(msg, flush=True)
        except UnicodeEncodeError:
            print(str(msg).encode('ascii', 'replace').decode('ascii'), flush=True)


def find_cookies_file():
    """Look for cookies.txt: bot folder + cookies/ subfolder (for docker mounts).
    Returns the path or None."""
    here = os.path.dirname(os.path.abspath(__file__))
    cands = (
        os.path.join(here, 'cookies.txt'),
        'cookies.txt',
        os.path.join(here, 'cookies', 'cookies.txt'),
        os.path.join('cookies', 'cookies.txt'),
    )
    for p in cands:
        try:
            if os.path.isfile(p):
                return p
        except OSError:
            continue
    return None


def new_scraper():
    """Fresh cloudscraper session (with login cookies from cookies.txt if present)."""
    sc = cloudscraper.create_scraper(
        browser={'browser': 'chrome', 'platform': 'windows', 'desktop': True}
    )
    try:
        cookies_path = find_cookies_file()
        if cookies_path:
            import http.cookiejar as _cj
            jar = _cj.MozillaCookieJar(cookies_path)
            jar.load(ignore_discard=True, ignore_expires=True)
            n = 0
            for c in jar:
                # keep each cookie's domain so it never leaks to other sites
                sc.cookies.set_cookie(c)
                n += 1
            if n:
                _thread_log(f" cookies loaded ({n}) from {os.path.basename(cookies_path)}")
    except Exception as e:
        print(f" cookies load fail: {str(e)[:100]}", flush=True)
    return sc


def get_scraper():
    # one session per thread: fast + thread-safe
    if not hasattr(_thread_local, "scraper"):
        _thread_local.scraper = new_scraper()
    return _thread_local.scraper


def sanitize_folder_name(name):
    """Removes invalid characters from folder names."""
    return re.sub(r'[\\/*?:"<>|]', "", name).strip()


def sanitize_file_name(name, max_len=120):
    """Safe filename built from the original title. The number prefix stays separate for sorting."""
    name = unquote(name).strip().replace('+', ' ')
    name = re.sub(r'[\\/*?:"<>|]', "", name).strip()
    name = re.sub(r'\s+', ' ', name)
    if len(name) > max_len:
        stem, dot, ext = name.rpartition('.')
        if dot and len(ext) <= 4:
            name = stem[:max_len - len(ext) - 1] + dot + ext
        else:
            name = name[:max_len]
    return name or "image"


TERA_DOMAINS = (
    'terabox.com', '1024terabox.com', 'teraboxapp.com', 'mirrobox.com',
    'nephobox.com', 'freemibox.com', '1024tera.com', 'teraboxlink.com',
)
TERA_UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
           '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36')

VIDEO_DOMAINS = (
    'youtube.com', 'youtu.be',
    'tiktok.com', 'vt.tiktok.com', 'vm.tiktok.com',
)
FB_DOMAINS = ('facebook.com', 'fb.watch', 'fb.com')
# refuse videos over 60 min (crosses 2GB and takes hours)
VIDEO_MAX_MINUTES = 60

# ================= E-HENTAI / PAWCHIVE =================
# Custom HTTP headers (UA kept in sync with TERA_UA)
HEADERS = {
    'User-Agent': TERA_UA,
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
    'Accept-Language': 'en-US,en;q=0.9',
}

# NOTE: This section downloads over plain HTTP (cloudscraper) — no browser
# window / GUI automation. With the screen off, Windows power-saving network
# hiccups used to drop images, hence retry + resume + sleep-prevent.


def prevent_sleep_start():
    """Stop Windows from sleeping while a download is running."""
    try:
        import ctypes
        # ES_CONTINUOUS (0x80000000) | ES_SYSTEM_REQUIRED (0x00000001)
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)
    except Exception:
        pass


def prevent_sleep_stop():
    """Restore the previous power state."""
    try:
        import ctypes
        # ES_CONTINUOUS only = normal behaviour restore
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)
    except Exception:
        pass


def safe_get(url, timeout=30, retries=4, stream=False, extra_headers=None, quiet=False):
    """Fast retry on transient network errors. Thread-safe."""
    last_err = None
    h = dict(HEADERS)
    if extra_headers:
        h.update(extra_headers)
    sess = get_scraper()
    for attempt in range(1, retries + 1):
        try:
            res = sess.get(url, headers=h, timeout=timeout, stream=stream)
            if res.status_code == 200:
                return res
            last_err = f"HTTP {res.status_code}"
        except Exception as e:
            last_err = str(e)[:120]
        if not quiet:
            _thread_log(f"   Retry {attempt}/{retries} ({last_err})")
        # fast backoff: 1s, 2s, 3s... (was 2,4,8,16s — that was the slow part)
        if attempt < retries:
            time.sleep(attempt * 0.8 + random.uniform(0, 0.5))
    if not quiet:
        _thread_log(f"   All retries failed: {last_err}")
    return None


def extract_original_filename(soup, media_url, resp):
    """Find the exact original filename the site shows.
    Priority: page text (NAME :: WxH) > URL tail > Content-Disposition.
    """
    # 1. found in the "/s/ page" #i2 div: "NAME.webp :: 1080 x 608 :: 5.27 MiB"
    for div in soup.select('#i2 div, #i4 div'):
        txt = div.get_text(strip=True)
        if '::' in txt:
            first = txt.split('::')[0].strip()
            if '.' in first and len(first) < 200:
                return first
    # 2. the real filename sits at the end of the media URL: .../xres=org/NAME.webp
    tail = unquote(media_url.rsplit('/', 1)[-1].split('?')[0].split(';')[0])
    if '.' in tail and len(tail) < 200 and not tail.startswith('keystamp'):
        m = re.search(r'([^;=]+\.(webp|gif|png|jpe?g|avif|mp4|webm|m4v|mov))$', tail, re.I)
        if m:
            return m.group(1)
    # 3. Content-Disposition
    cd = resp.headers.get('Content-Disposition', '') if resp is not None else ''
    if cd:
        m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";\s]+)"?', cd, re.I)
        if m:
            return unquote(m.group(1).strip().strip('"'))
    return None


def _file_looks_like_media(path: str) -> bool:
    """Reject HTML/JSON error pages left by a failed download (resume must not skip them)."""
    try:
        if os.path.getsize(path) <= 10240:
            return False
        with open(path, 'rb') as f:
            head = f.read(200).lstrip()[:200].lower()
        if head.startswith(b'<') and (b'<html' in head or b'<!doctype' in head):
            return False
        if head.startswith((b'{', b'["', b'[{"')):
            return False
        return True
    except OSError:
        return False


def already_downloaded(target_dir, i):
    """001.* or '001 - *.ext' — resume if either format exists (site sorting preserved)."""
    prefix_num = f"{i:03d}"
    # old format: 001.jpg
    for e in MEDIA_EXTS:
        p = os.path.join(target_dir, f"{prefix_num}.{e}")
        if _file_looks_like_media(p):
            return True
    # new format: 001 - original.webp (.tmp skipped — crash leftover)
    for p in glob.glob(os.path.join(target_dir, f"{prefix_num} - .*")):
        if p.endswith(".tmp"):
            continue
        if _file_looks_like_media(p):
            return True
    return False


def stream_response_to_file(resp, path, min_bytes=10240, max_bytes=None):
    """Write response body to path atomically (streamed). Returns (nbytes, head64) or (None, None)."""
    tmp = path + ".tmp"
    wrote = 0
    head = b""
    try:
        with open(tmp, 'wb') as f:
            for chunk in resp.iter_content(chunk_size=256 * 1024):
                if not chunk:
                    continue
                if len(head) < 64:
                    head += chunk[: 64 - len(head)]
                wrote += len(chunk)
                if max_bytes is not None and wrote > max_bytes:
                    raise ValueError("too big")
                f.write(chunk)
        if wrote < min_bytes or is_html_page(resp, head):
            try:
                os.remove(tmp)
            except OSError:
                pass
            return None, None
        os.replace(tmp, path)
        return wrote, head
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        return None, None


def extract_media_url(soup, page_url):
    """Extract the real media URL from the page.

    Priority:
    1. fullimg.php (the original file — animated webp/gif/mp4 lives here)
    2. <video>/<source> tag
    3. mp4/webm link
    4. <img id="img">
    Previously only 1+4 were checked and the video tag was ignored, so
    video-type posts downloaded as a single static frame.
    """
    # 1. Download the original (RAW — preserves animation/video)
    original_a = soup.find('a', href=re.compile(r'fullimg\.php'))
    if original_a and original_a.get('href'):
        return urljoin(page_url, original_a['href']), 'original'

    # 2. video tag
    video = soup.find('video')
    if video is not None:
        if video.get('src'):
            return urljoin(page_url, video['src']), 'video'
        source = video.find('source')
        if source is not None and source.get('src'):
            return urljoin(page_url, source['src']), 'video'

    source = soup.find('source', src=True)
    if source is not None:
        return urljoin(page_url, source['src']), 'video'

    # 3. direct video link
    for a in soup.find_all('a', href=True):
        if re.search(r'\.(mp4|webm|m4v|mov)(\?|;|$)', a['href'], re.I):
            return urljoin(page_url, a['href']), 'video'

    # 4. standard viewer image (for animated webp/gif this is the animated file)
    img_tag = soup.find('img', id='img')
    if img_tag is not None and img_tag.get('src'):
        return urljoin(page_url, img_tag['src']), 'image'

    # 5. fallback: any media inside the #i3 box
    box = soup.find('div', id='i3')
    if box is not None:
        v = box.find('video') or box.find('source')
        if v is not None and v.get('src'):
            return urljoin(page_url, v['src']), 'video'
        im = box.find('img')
        if im is not None and im.get('src'):
            return urljoin(page_url, im['src']), 'image'

    return None, None


def decide_ext(media_url, resp):
    """Pick the correct extension from Content-Type + Content-Disposition + URL."""
    # 1. Content-Disposition: filename="....webp" / "...mp4"
    cd = resp.headers.get('Content-Disposition', '')
    if cd:
        m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";\s]+)"?', cd, re.I)
        if m:
            fn = m.group(1).strip().strip('"')
            if '.' in fn:
                e = fn.rsplit('.', 1)[-1].lower().split('?')[0].split(';')[0]
                if 2 <= len(e) <= 4 and e.isalnum():
                    return {'jpeg': 'jpg'}.get(e, e)

    # 2. Content-Type (most reliable — works even when the URL has no extension)
    ctype = resp.headers.get('Content-Type', '').lower().split(';')[0].strip()
    ctype_map = {
        'image/webp': 'webp',
        'image/gif': 'gif',
        'image/png': 'png',
        'image/jpeg': 'jpg',
        'image/jpg': 'jpg',
        'image/avif': 'avif',
        'video/mp4': 'mp4',
        'video/webm': 'webm',
        'video/quicktime': 'mov',
        'video/x-m4v': 'm4v',
        'application/octet-stream': None,  # fall through to the URL below
    }
    if ctype in ctype_map and ctype_map[ctype]:
        return ctype_map[ctype]

    # 3. real filename at the end of the URL (.../xres=org/NAME.webp)
    tail = media_url.rsplit('/', 1)[-1].lower()
    m2 = re.search(r'\.(webp|gif|png|jpe?g|avif|mp4|webm|m4v|mov)(?:[?;]|$)', tail)
    if m2:
        e = m2.group(1)
        return 'jpg' if e == 'jpeg' else e

    # 4. fullimg.php?id=...&...&ext=webp type query
    m3 = re.search(r'ext=(webp|gif|png|jpe?g|mp4|webm)', media_url.lower())
    if m3:
        e = m3.group(1)
        return 'jpg' if e == 'jpeg' else e

    return 'mp4' if 'video' in ctype else 'jpg'


def is_html_page(resp, data: bytes) -> bool:
    """Do not mistake a Cloudflare block/error page (HTML) for media and save it."""
    try:
        ctype = (resp.headers.get('Content-Type', '') if resp is not None else '').lower()
    except Exception:
        ctype = ''
    if 'text/html' in ctype or 'text/plain' in ctype:
        return True
    head = data.lstrip()[:200].lower()
    return head.startswith(b'<') and (b'<html' in head or b'<!doctype' in head)


def fix_ext_by_magic(data: bytes, ext: str) -> str:
    """Keep the bytes untouched, only align the extension with the content.
    A wrong extension makes some clients fail to open the file (a tap does nothing)."""
    if data[:3] == b'\xff\xd8\xff':
        real = 'jpg'
    elif data[:8] == b'\x89PNG\r\n\x1a\n':
        real = 'png'
    elif data[:6] in (b'GIF87a', b'GIF89a'):
        real = 'gif'
    elif data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        real = 'webp'
    elif data[:4] == b'\x1a\x45\xdf\xa3':
        real = 'webm'
    elif len(data) > 12 and data[4:8] == b'ftyp':
        real = 'mp4'
    else:
        return ext  # unknown (zip/rar/psd/...) — leave it as is
    if real == ext or (real == 'jpg' and ext in ('jpg', 'jpeg')):
        return ext
    return real


def parse_gallery_meta(soup):
    """Read the file count + total size from an e-hentai gallery page ('61 images (145.4 MB)')."""
    text = soup.get_text(" ", strip=True)
    count = size = None
    m = re.search(r'(\d[\d,]*)\s*images?', text)
    if m:
        try:
            count = int(m.group(1).replace(',', ''))
        except ValueError:
            count = None
    m2 = re.search(r'\(?\s*([\d.]+)\s*(KB|MB|GB|TB)\s*\)?', text, re.I)
    if m2:
        try:
            mult = {'kb': 1024, 'mb': 1024 ** 2, 'gb': 1024 ** 3, 'tb': 1024 ** 4}
            size = int(float(m2.group(1)) * mult[m2.group(2).lower()])
        except (ValueError, KeyError):
            size = None
    return count, size


def scan_eh_gallery(gallery_url):
    """Scan gallery pages only for title, page_urls, count + estimated size.
    No image is downloaded."""
    title = "EH_Gallery"
    page_urls = []
    seen_urls = set()
    count = size = None
    current_url = gallery_url
    max_pages = 200  # safety cap — avoid getting stuck in a pagination loop

    pages_visited = 0
    while current_url and pages_visited < max_pages:
        pages_visited += 1
        res = safe_get(current_url, timeout=30, retries=PAGE_RETRIES, quiet=True)
        if res is None:
            print(" Failed to access page after retry")
            break
        soup = BeautifulSoup(res.text, 'html.parser')

        if title == "EH_Gallery":
            title_tag = soup.find('h1', id='gn') or soup.find('h1', id='gj')
            if title_tag and title_tag.text.strip():
                title = sanitize_folder_name(title_tag.text)

        if count is None or size is None:
            c, s = parse_gallery_meta(soup)
            count = count if count is not None else c
            size = size if size is not None else s

        for a in soup.find_all('a', href=re.compile(r'/s/[a-f0-9]+/\d+-\d+')):
            href = urljoin(current_url, a['href'])  # relative link soho safe
            if href not in seen_urls:
                seen_urls.add(href)
                page_urls.append(href)

        next_page = None
        ptt_table = soup.find('table', class_='ptt')
        if ptt_table:
            # next ">" arrow cell = next page (not the last-page link —
            # that would skip the pages in between)
            arrow_a = None
            last_a = None
            all_tds = ptt_table.find_all('td')
            for td in all_tds:
                a = td.find('a', href=True)
                if not a:
                    continue
                txt = td.get_text(strip=True)
                # ">" = next arrow; "»" = last page (skipped)
                if arrow_a is None and txt and ('>' in txt) and ('»' not in txt) and ('\u00bb' not in txt):
                    arrow_a = a
                last_a = a
            pick = arrow_a or last_a
            if pick:
                next_url = urljoin(current_url, pick['href'])
                if next_url != current_url and next_url not in seen_urls:
                    next_page = next_url

        current_url = next_page
        time.sleep(random.uniform(0.2, 0.5))

    # Prefer collected page links over the gallery meta counter (meta can overshoot
    # when pagination stops early / Cloudflare truncates a page).
    if page_urls:
        count = len(page_urls)
    elif count is None:
        count = 0
    return {'title': title, 'page_urls': page_urls, 'count': count, 'est_bytes': size}


def download_eh_gallery(gallery_url, save_path=".", progress_cb=None, prescan=None):
    print(f" Scanning gallery: {gallery_url}")

    if prescan and prescan.get('page_urls'):
        title = prescan['title']
        page_urls = prescan['page_urls']
    else:
        scan = scan_eh_gallery(gallery_url)
        title = scan['title']
        page_urls = scan['page_urls']

    if not page_urls:
        print(" No images found. The layout changed or Cloudflare blocked the request.")
        return None

    # 2. Create output directory
    target_dir = os.path.join(save_path, title)
    os.makedirs(target_dir, exist_ok=True)
    total_images = len(page_urls)

    print(f" Target Folder: {os.path.abspath(target_dir)}")
    print(f" Found {total_images} images. Downloading RAW with {MAX_WORKERS} parallel workers...\n")

    def download_one(i, page_url):
        # Resume support (both the old 001.ext and the new '001 - name.ext')
        if already_downloaded(target_dir, i):
            return f"[{i}/{total_images}]  Skipped (exists)."
        try:
            r = safe_get(page_url, timeout=30, retries=PAGE_RETRIES, quiet=True)
            if r is None:
                return f"[{i}/{total_images}]  Page fail: {page_url}"
            s = BeautifulSoup(r.text, 'html.parser')

            media_url, kind = extract_media_url(s, page_url)

            if not media_url:
                return f"[{i}/{total_images}]  Image/video link not found."

            img_res = safe_get(
                media_url, timeout=60, retries=IMG_RETRIES, quiet=True, stream=True,
                extra_headers={'Referer': page_url,
                               'Accept': '*/*'},
            )
            if img_res is None:
                return f"[{i}/{total_images}]  Media fail after retry."

            # Stream raw bytes — keep original quality, avoid loading whole gallery into RAM.
            # Temp name first; rename after magic-based extension fix.
            tmp_raw = os.path.join(target_dir, f"{i:03d}.part")
            nbytes, head = stream_response_to_file(img_res, tmp_raw, min_bytes=10240)
            try:
                img_res.close()
            except Exception:
                pass
            if nbytes is None:
                return f"[{i}/{total_images}]  Media fail (empty/HTML/too small)."

            ext = fix_ext_by_magic(head or b"", decide_ext(media_url, img_res))

            # Original title + sorting: '001 - NAME.webp'
            # the number prefix keeps the site's exact order in the local folder,
            # and the original title after it shows which file it is.
            orig = extract_original_filename(s, media_url, img_res)
            if orig:
                stem = orig.rpartition('.')[0] if '.' in orig else orig
                stem = sanitize_file_name(stem)
                filename = os.path.join(target_dir, f"{i:03d} - {stem}.{ext}")
            else:
                filename = os.path.join(target_dir, f"{i:03d}.{ext}")
            try:
                os.replace(tmp_raw, filename)
            except OSError:
                try:
                    os.remove(tmp_raw)
                except OSError:
                    pass
                return f"[{i}/{total_images}]  Save fail."
            label = 'video' if ext in ('mp4', 'webm', 'm4v', 'mov') else ('animated' if ext in ('webp', 'gif') else 'image')
            return f"[{i}/{total_images}]  {label} {os.path.basename(filename)} ({nbytes//1024} KB)"
        except Exception as e:
            return f"[{i}/{total_images}]  {str(e)[:100]}"

    prevent_sleep_start()
    try:
        done = 0
        t0 = time.time()
        # ThreadPool: instead of one at a time, 5 at once -> ~4-5x faster
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
            futures = {ex.submit(download_one, i, u): i for i, u in enumerate(page_urls, start=1)}
            for fut in as_completed(futures):
                _thread_log(fut.result())
                done += 1
                if progress_cb is not None:
                    try:
                        progress_cb(done, total_images)
                    except Exception:
                        pass
                if done % 10 == 0:
                    speed = done / max(time.time() - t0, 1)
                    _thread_log(f"--- Progress: {done}/{total_images} ({speed:.1f} img/s) ---")
    finally:
        prevent_sleep_stop()

    print(f"\n RAW Download Complete! Saved in: {os.path.abspath(target_dir)}")
    return os.path.abspath(target_dir)


def parse_pawchive_url(url):
    """https://pawchive.pw/{service}/user/{user}/post/{post} -> (service, user, post)"""
    m = re.search(r'pawchive\.pw/([^/]+)/user/([^/]+)/post/([^/?#]+)', url)
    if m:
        return m.group(1), m.group(2), m.group(3)
    return None, None, None


def scan_pawchive_post(post_url):
    """Pawchive API: fetch only post info (title, file count, estimated size) — no download."""
    service, user, post_id = parse_pawchive_url(post_url)
    if not post_id:
        print(" Could not parse the Pawchive post URL.")
        return None

    api_url = f"https://pawchive.pw/api/v1/{service}/user/{user}/post/{post_id}"
    print(f" Pawchive API: {api_url}")
    res = safe_get(api_url, timeout=30, retries=PAGE_RETRIES, quiet=True,
                   extra_headers={'Accept': 'application/json'})
    if res is None:
        print(" Could not get post info from the API.")
        return None
    try:
        post = res.json()
    except Exception:
        print(" The API response was not JSON.")
        return None

    title = (post.get('title') or f"pawchive_{post_id}").strip()
    author = post.get('author') or post.get('user') or user
    if isinstance(author, dict):
        author = author.get('name') or user
    folder = sanitize_folder_name(
        f"{author} - {title} [{service} {post_id}] (Patreon)" if service == 'patreon'
        else f"{author} - {title} [{service} {post_id}]"
    )

    items, seen = [], set()
    main = post.get('file') or {}
    for a in ([main] if main.get('path') else []) + (post.get('attachments') or []):
        name, path = (a.get('name') or '').strip(), a.get('path') or ''
        if path and path not in seen and name:
            seen.add(path)
            items.append((name, path))

    if not items:
        print(" This post has no file/attachment.")
        return None

    # if the API has no size the estimate is unknown — pass None, the bot shows "unknown"
    total = 0
    has_size = False
    for a in ([main] if main.get('path') else []) + (post.get('attachments') or []):
        sz = a.get('size') or a.get('filesize') or a.get('bytes')
        try:
            if sz:
                total += int(sz)
                has_size = True
        except (TypeError, ValueError):
            pass

    return {
        'title': title,
        'folder': folder,
        'count': len(items),
        'est_bytes': total if has_size else None,
        'has_full': post.get('has_full'),
        'items': items,
        'service': service,
        'user': user,
        'post_id': post_id,
    }


def download_pawchive_post(post_url, save_path=".", progress_cb=None, prescan=None):
    """Download every attachment of a Pawchive post with its original filename.

    The API /api/v1/{service}/user/{user}/post/{post} returns
    the real filename (1M.png, ...) + hash path.
    has_full=True -> /data/ (original), else /thumbnail/data/ (preview);
    when the site has no full file, the original cannot be served.
    With a prescan the API is not called again (scan data is reused).
    """
    if prescan and prescan.get('items'):
        service, user, post_id = prescan.get('service'), prescan.get('user'), prescan.get('post_id')
        folder, items = prescan['folder'], prescan['items']
        has_full = prescan.get('has_full')
        target_dir = os.path.join(save_path, folder)
        os.makedirs(target_dir, exist_ok=True)
    else:
        service, user, post_id = parse_pawchive_url(post_url)
        if not post_id:
            print(" Could not parse the Pawchive post URL. Example: https://pawchive.pw/patreon/user/72639416/post/139203021")
            return None

        api_url = f"https://pawchive.pw/api/v1/{service}/user/{user}/post/{post_id}"
        print(f" Pawchive API: {api_url}")
        res = safe_get(api_url, timeout=30, retries=PAGE_RETRIES,
                       extra_headers={'Accept': 'application/json'})
        if res is None:
            print(" Could not get post info from the API.")
            return None
        try:
            post = res.json()
        except Exception:
            print(" The API response was not JSON.")
            return None

        title = (post.get('title') or f"pawchive_{post_id}").strip()
        author = post.get('author') or post.get('user') or user
        # author API-te object hote pare
        if isinstance(author, dict):
            author = author.get('name') or user
        folder = sanitize_folder_name(f"{author} - {title} [{service} {post_id}] (Patreon)" if service == 'patreon' else f"{author} - {title} [{service} {post_id}]")
        target_dir = os.path.join(save_path, folder)
        os.makedirs(target_dir, exist_ok=True)

        # file + attachments, deduped by path
        items, seen = [], set()
        main = post.get('file') or {}
        for a in ([main] if main.get('path') else []) + (post.get('attachments') or []):
            name, path = (a.get('name') or '').strip(), a.get('path') or ''
            if path and path not in seen and name:
                seen.add(path)
                items.append((name, path))

        if not items:
            print(" This post has no file/attachment.")
            return None

        has_full = post.get('has_full')
    base = 'https://img.pawchive.pw/data' if has_full else 'https://img.pawchive.pw/thumbnail/data'
    if has_full:
        print(f" Full-res archived ({len(items)} files).")
    else:
        print(" This post is not archived yet (has_full=false) — the site has no original,")
        print("   so preview quality is downloaded. Re-run after an import for full-res.")

    print(f" Target Folder: {os.path.abspath(target_dir)}")

    def download_one(i, name, path):
        safe_name = sanitize_file_name(name)
        # in preview mode archive files (rar/zip/psd) have no thumbnail
        if not has_full and safe_name.lower().endswith(('.rar', '.zip', '.7z', '.psd', '.psb', '.clip', '.sai', '.bin')):
            return f"[{i}/{len(items)}]  Skipped (archive, available after full-res import): {safe_name}"
        out = os.path.join(target_dir, f"{i:03d} - {safe_name}")
        if os.path.exists(out) and os.path.getsize(out) > 10240:
            return f"[{i}/{len(items)}]  Skipped (exists)."
        # skip even if the old numeric-only format is already there
        if already_downloaded(target_dir, i):
            return f"[{i}/{len(items)}]  Skipped (exists)."
        url = base + path if path.startswith('/') else base + '/' + path
        r = safe_get(url, timeout=60, retries=IMG_RETRIES, quiet=True, stream=True,
                     extra_headers={'Referer': post_url, 'Accept': '*/*'})
        used_preview = False
        if r is None and has_full:
            # sometimes the flag is set but the file is missing — preview fallback
            url = 'https://img.pawchive.pw/thumbnail/data' + path
            r = safe_get(url, timeout=60, retries=IMG_RETRIES, quiet=True, stream=True,
                         extra_headers={'Referer': post_url, 'Accept': '*/*'})
            used_preview = r is not None
        if r is None:
            return f"[{i}/{len(items)}]  Fail: {name}"
        tmp_raw = out + ".part"
        nbytes, head = stream_response_to_file(r, tmp_raw, min_bytes=10240)
        try:
            r.close()
        except Exception:
            pass
        if nbytes is None:
            return f"[{i}/{len(items)}]  Fail (empty/HTML/too small): {name}"
        # a mismatched extension breaks clients — bytes stay identical, only the ext is fixed
        if '.' in safe_name:
            stem, dot, e = safe_name.rpartition('.')
            fixed = fix_ext_by_magic(head or b"", e.lower())
            if fixed != e.lower():
                safe_name = f"{stem}.{fixed}"
                out = os.path.join(target_dir, f"{i:03d} - {safe_name}")
        try:
            os.replace(tmp_raw, out)
        except OSError:
            try:
                os.remove(tmp_raw)
            except OSError:
                pass
            return f"[{i}/{len(items)}]  Save fail: {name}"
        tag = ' (preview)' if (not has_full or used_preview or '/thumbnail/' in url) else ''
        return f"[{i}/{len(items)}]  {os.path.basename(out)}{tag} ({nbytes//1024} KB)"

    prevent_sleep_start()
    try:
        done, t0 = 0, time.time()
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
            futs = {ex.submit(download_one, i, n, p): i for i, (n, p) in enumerate(items, start=1)}
            for fut in as_completed(futs):
                _thread_log(fut.result())
                done += 1
                if progress_cb is not None:
                    try:
                        progress_cb(done, len(items))
                    except Exception:
                        pass
                if done % 10 == 0:
                    _thread_log(f"--- Progress: {done}/{len(items)} ({done/max(time.time()-t0,1):.1f} file/s) ---")
    finally:
        prevent_sleep_stop()

    print(f"\n Pawchive Download Complete! Saved in: {os.path.abspath(target_dir)}")
    return os.path.abspath(target_dir)


def scan_any(url):
    """Detect the site from the URL and route to the right scanner. Returns a scan dict or None."""
    if 'pawchive.pw' in url:
        return scan_pawchive_post(url)
    return scan_eh_gallery(url)


def download_any(url, save_path=".", progress_cb=None, prescan=None):
    """Detect the site from the URL and route to the right downloader. Returns target_dir or None."""
    if 'pawchive.pw' in url:
        return download_pawchive_post(url, save_path=save_path, progress_cb=progress_cb, prescan=prescan)
    else:
        return download_eh_gallery(url, save_path=save_path, progress_cb=progress_cb, prescan=prescan)


def blocking_download(url: str, workdir: str, progress_cb=None, prescan=None):
    """Blocking download meant to run in a thread. Returns (target_dir, total_bytes)."""
    target = download_any(url, save_path=workdir, progress_cb=progress_cb, prescan=prescan)
    if not target or not os.path.isdir(target):
        return None, 0
    total = 0
    for root, _, filenames in os.walk(target):
        for fn in filenames:
            if fn.endswith(".tmp"):
                continue
            try:
                total += os.path.getsize(os.path.join(root, fn))
            except OSError:
                pass
    return target, total


def is_video_url(url):
    low = url.lower()
    return any(d in low for d in VIDEO_DOMAINS)


def is_terabox_url(url):
    return any(d in url for d in TERA_DOMAINS)


def parse_terabox_surl(url):
    """Extract the surl from a share link. Supports /s/XXX and ?surl=XXX forms."""
    m = re.search(r'surl=([A-Za-z0-9_-]+)', url)
    if m:
        return m.group(1)
    m = re.search(r'/s/([A-Za-z0-9_-]+)', url)
    if m:
        return m.group(1)
    return None


def extract_terabox_auth(page):
    """Extract sign/timestamp/shareid/uk from the share page HTML. Tries several patterns."""
    out = {}
    pats = {
        'sign': [r'"sign"\s*:\s*"([a-f0-9]{20,})"', r"'sign'\s*:\s*'([a-f0-9]{20,})'",
                 r'sign%22%3A%22([a-f0-9]{20,})', r'sign=([a-f0-9]{20,})'],
        'timestamp': [r'"timestamp"\s*:\s*(\d{9,})', r"'timestamp'\s*:\s*(\d{9,})",
                      r'timestamp%22%3A(\d{9,})'],
        'shareid': [r'"share_id"\s*:\s*(\d+)', r'"shareid"\s*:\s*(\d+)', r"'share_id'\s*:\s*(\d+)",
                    r'shareid%22%3A(\d+)'],
        'uk': [r'"share_uk"\s*:\s*"(\d+)"', r'"share_uk"\s*:\s*(\d+)', r'"uk"\s*:\s*(\d+)',
               r"'share_uk'\s*:\s*(\d+)", r'share_uk%22%3A%22(\d+)'],
    }
    for key, plist in pats.items():
        for p in plist:
            m = re.search(p, page)
            if m:
                out[key] = m.group(1)
                break
    return out


def blocking_terabox_download(url, workdir, byte_cb=None):
    """Terabox share link -> download every file. Returns target_dir.
    Raises ValueError(VERIFY/LOGIN/EXPIRED/EMPTY) for clean messages."""
    surl = parse_terabox_surl(url)
    if not surl:
        raise ValueError("BAD_LINK")

    sess = requests.Session()
    sess.headers.update({'User-Agent': TERA_UA})

    # 1. share page (try the link's own domain first, then www.terabox.com)
    try:
        host = re.search(r'https?://([^/]+)', url).group(1)
    except Exception:
        host = 'www.terabox.com'
    page, auth, share_page_url = None, {}, ''
    for h in dict.fromkeys([host, 'www.terabox.com', '1024terabox.com']):
        try:
            share_page_url = f"https://{h}/sharing/link?surl={surl}"
            r = sess.get(share_page_url, timeout=30)
            if r.status_code == 200 and len(r.text) > 5000:
                page = r.text
                auth = extract_terabox_auth(page)
                if auth.get('sign'):
                    break
        except Exception:
            continue
    if not page:
        raise ValueError("PAGE_FAIL")
    low = page.lower()
    if not auth.get('sign'):
        if 'verify' in low or 'captcha' in low or 'vcode' in low:
            raise ValueError("VERIFY")
        raise ValueError("EXPIRED")

    base_params = {
        'app_id': '250528', 'web': '1', 'channel': 'dubox', 'clienttype': '0',
        'sign': auth['sign'], 'timestamp': auth.get('timestamp', ''),
        'shareid': auth.get('shareid', ''), 'uk': auth.get('uk', ''),
    }

    # 2. file list (dir recursive, depth 3)
    all_files, total_size, queue, seen = [], [0], [('', 0)], set()

    def list_dir(path):
        """Walk every page of the file list. Terabox returns max ~100 per page."""
        out, page = [], 1
        while True:
            params = dict(base_params, page=str(page), num='100', order='time', desc='1', dir=path)
            r = sess.get('https://www.terabox.com/share/list', params=params,
                         headers={'Referer': share_page_url}, timeout=30)
            try:
                data = r.json()
            except ValueError:
                # JSONDecodeError is a ValueError too — report everything as a clean PAGE_FAIL
                raise ValueError("PAGE_FAIL")
            if data.get('errno') not in (0, None):
                raise ValueError(f"ERRNO_{data.get('errno')}")
            batch = data.get('list') or []
            out.extend(batch)
            if len(batch) < 100:
                break
            page += 1
        return out

    while queue:
        dpath, depth = queue.pop(0)
        if depth > 3 or dpath in seen:
            continue
        seen.add(dpath)
        try:
            items = list_dir(dpath)
        except ValueError:
            raise
        except Exception:
            continue
        for it in items:
            if it.get('isdir'):
                queue.append((it.get('path', ''), depth + 1))
            else:
                all_files.append(it)
                try:
                    total_size[0] += int(it.get('size') or 0)
                except (TypeError, ValueError):
                    pass

    if not all_files:
        raise ValueError("EMPTY")

    # 3. download each file (direct dlink, else the download API)
    target_dir = os.path.join(workdir, sanitize_folder_name(f"terabox_{surl[:12]}"))
    os.makedirs(target_dir, exist_ok=True)
    done_bytes = [0]

    for it in all_files:
        name = sanitize_file_name(it.get('server_filename') or 'file')
        dlink = it.get('dlink') or ''
        if not dlink:
            try:
                p = dict(base_params, fidlist=f"[{it.get('fs_id')}]", type='nolimit')
                r = sess.get('https://www.terabox.com/api/download', params=p,
                             headers={'Referer': share_page_url}, timeout=30)
                d = r.json()
                if isinstance(d, dict):
                    dl = d.get('dlink') or d.get('list') or []
                    if isinstance(dl, list) and dl:
                        dlink = dl[0].get('dlink', '') if isinstance(dl[0], dict) else ''
                    elif isinstance(dl, str):
                        dlink = dl
            except Exception:
                dlink = ''
        if not dlink:
            continue
        out = os.path.join(target_dir, name)
        k = 1
        stem, dot, ext = out.rpartition('.')
        while os.path.exists(out):
            out = f"{stem}({k}){dot}{ext}" if dot else f"{out}({k})"
            k += 1
        try:
            exp_size = int(it.get('size') or 0)
        except (TypeError, ValueError):
            exp_size = 0
        try:
            r = sess.get(dlink, headers={'Referer': share_page_url, 'User-Agent': TERA_UA},
                         stream=True, timeout=(30, 120))
            r.raise_for_status()
            wrote = 0
            with open(out, 'wb') as f:
                for chunk in r.iter_content(chunk_size=1024 * 256):
                    if not chunk:
                        continue
                    f.write(chunk)
                    wrote += len(chunk)
                    done_bytes[0] += len(chunk)
                    if byte_cb is not None:
                        try:
                            byte_cb(done_bytes[0], total_size[0])
                        except Exception:
                            pass
            # smaller than expected (network cut) — the file is bad
            if exp_size and wrote < exp_size * 0.95:
                raise OSError(f"short read {wrote}/{exp_size}")
            if wrote < 1024:
                try:
                    os.remove(out)
                except OSError:
                    pass
        except Exception as e:
            # one failed file must not abort the whole job — continue with the rest
            _thread_log(f" Terabox file fail {name}: {str(e)[:100]}")
            try:
                if os.path.exists(out):
                    os.remove(out)
            except OSError:
                pass

    files = [p for p in Path(target_dir).rglob("*") if p.is_file()]
    if not files:
        raise ValueError("EMPTY")
    return target_dir

# ================= BOT =================
import asyncio
import shutil
import tempfile
import uuid
import zipfile
from pathlib import Path

from dotenv import load_dotenv
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import NetworkError, RetryAfter, TimedOut
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)


load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
# Fixed 2000MB (2GB) per zip — the local Bot API server's max limit.
# Telegram will not take more, so do not raise this above 2000.
MAX_ZIP_MB = 2000
def _env_value(name: str, default: str = "") -> str:
    """Read env and strip inline `#` comments (some panels keep them in the value)."""
    raw = os.getenv(name, default)
    if raw is None:
        return default
    return raw.split("#", 1)[0].strip()


ALLOWED_IDS = _env_value("ALLOWED_IDS")  # optional: "123,456" — empty = everyone
# when using the local Bot API server (docker-compose): http://botapi:8081
API_BASE_URL = _env_value("TELEGRAM_API_BASE_URL")
API_BASE_FILE_URL = _env_value("TELEGRAM_API_BASE_FILE_URL")
# a Mega Pro login raises the quota (optional — anonymous when empty).
MEGA_EMAIL = _env_value("MEGA_EMAIL")
MEGA_PASSWORD = _env_value("MEGA_PASSWORD")

# how many download jobs may run at once (too many fills the disk + 429 risk)
try:
    MAX_CONCURRENT_JOBS = max(1, int(_env_value("MAX_CONCURRENT_JOBS", "5") or "5"))
except ValueError:
    MAX_CONCURRENT_JOBS = 5
JOB_SEM = asyncio.Semaphore(MAX_CONCURRENT_JOBS)

URL_RE = re.compile(r'https?://[^\s]+')
MAGNET_RE = re.compile(r'magnet:\?[^\s<>"\']+', re.I)
# Torrent jobs: Telegram 2GB cap + give up if peers never finish
TORRENT_MAX_BYTES = 1900 * 1024 * 1024
TORRENT_TIMEOUT_SEC = 60 * 60

# YT quality choice: key -> {"url": ..., "user_id": ..., "ts": ...}
PENDING_Q = {}
# yt-dlp info cache: url -> (ts, info). Video+quality ask twice — reuse for 10 min.
INFO_CACHE = {}
INFO_TTL = 600

ALLOWED_ID_SET = {x.strip() for x in ALLOWED_IDS.split(",") if x.strip()}


def is_youtube_video(url):
    """Regular YT video (buttons). Shorts auto-highest."""
    low = url.lower()
    return ('youtube.com' in low or 'youtu.be' in low) and '/shorts/' not in low


def is_allowed(user_id: int) -> bool:
    if not ALLOWED_ID_SET:
        return True
    return str(user_id) in ALLOWED_ID_SET


def make_zip_parts(src_dir: str, out_dir: str, base_name: str, max_bytes: int, progress_cb=None):
    """Split the files in src_dir into multiple zips by size.
    Returns ([zip_paths], skipped_big) — skipped = count of 2GB+ files."""
    files = sorted([p for p in Path(src_dir).rglob("*") if p.is_file() and not p.name.endswith(".tmp")])
    if not files:
        return [], 0

    safe_base = re.sub(r'[\\/*?:"<>|]', "", base_name).strip()[:80] or "gallery"
    zips = []
    part = 1
    cur_zip_path = None
    cur_zip = None
    cur_size = 0
    cur_files = 0  # never upload an empty zip

    def open_new_part():
        nonlocal part, cur_zip_path, cur_zip, cur_size, cur_files
        if cur_zip:
            cur_zip.close()
            if cur_files > 0:
                zips.append(cur_zip_path)
            elif cur_zip_path and os.path.exists(cur_zip_path):
                # delete the empty part file (when every file is oversize)
                try:
                    os.remove(cur_zip_path)
                except OSError:
                    pass
        cur_zip_path = os.path.join(out_dir, f"{safe_base}_part{part}.zip")
        cur_zip = zipfile.ZipFile(cur_zip_path, "w", zipfile.ZIP_STORED)
        cur_size = 0
        cur_files = 0
        part += 1

    open_new_part()
    total = len(files)
    skipped_big = 0
    # Leave headroom for zip local/central headers so Telegram never sees a >2GB part.
    budget = max(max_bytes - min(max_bytes // 100, 8 * 1024 * 1024), max_bytes // 2)
    for n, f in enumerate(files, start=1):
        try:
            fsize = f.stat().st_size
        except OSError:
            continue  # the file disappeared (crash race) — skip it
        if fsize > budget:
            # a single file above the limit — Telegram will not take it, skip
            print(f" Skip oversize ({fsize//1048576}MB): {f.name}", flush=True)
            skipped_big += 1
            if progress_cb is not None:
                try:
                    progress_cb(n, total)
                except Exception:
                    pass
            continue
        # open a new part once the previous one is full
        if cur_size > 0 and cur_size + fsize > budget:
            open_new_part()
        arc = os.path.relpath(f, src_dir)
        cur_zip.write(f, arc)
        cur_size += fsize
        cur_files += 1
        if progress_cb is not None:
            try:
                progress_cb(n, total)
            except Exception:
                pass

    cur_zip.close()
    if cur_files > 0:
        zips.append(cur_zip_path)
    else:
        try:
            os.remove(cur_zip_path)
        except OSError:
            pass

    return zips, skipped_big


async def send_one_file(chat, path, caption: str):
    """Send one file in a flood-safe way. Retries after RetryAfter/TimedOut.
    Returns: 'doc' / 'photo' / 'other' / 'failed' — how Telegram took it."""
    kind = 'failed'
    flood_waited = 0
    for attempt in range(4):
        try:
            with open(path, "rb") as fh:
                msg = await chat.send_document(
                    document=fh,
                    filename=os.path.basename(path),
                    caption=caption,
                    read_timeout=3600,
                    write_timeout=7200,
                    connect_timeout=120,
                    pool_timeout=120,
                )
            if getattr(msg, 'document', None) is not None:
                kind = 'doc'
            elif getattr(msg, 'photo', None):
                kind = 'photo'
            else:
                kind = 'other'
            break
        except RetryAfter as e:
            # waiting out an oversized flood window would hang the job — cap it
            flood_waited += e.retry_after + 1
            if flood_waited > 1200:
                _thread_log(f" Floodwait too long (>20min), giving up: {os.path.basename(path)}")
                break
            await asyncio.sleep(e.retry_after + 1)
        except TimedOut:
            if attempt == 3:
                raise
            await asyncio.sleep(3)
        except NetworkError:
            # transient connection error — retry the same way
            if attempt == 3:
                raise
            await asyncio.sleep(2)
    # Telegram floods after 100+ files in a row, so keep a small gap
    await asyncio.sleep(0.7)
    return kind


async def _safe_edit(status, text: str):
    try:
        await status.edit_text(text)
    except Exception:
        pass


def make_progress_cb(status, loop, label="Downloading..."):
    """Update the status message progress bar from a worker thread (throttled)."""
    state = {'t': 0.0}

    def cb(done: int, total: int):
        now = time.monotonic()
        if now - state['t'] < 4 and done < total:
            return
        state['t'] = now
        pct = int(done * 100 / max(total, 1))
        bar = '█' * (pct // 10) + '░' * (10 - pct // 10)
        asyncio.run_coroutine_threadsafe(
            _safe_edit(status, f"{label}\n{bar} {pct}% ({done}/{total})"),
            loop,
        )

    return cb


def make_byte_progress_cb(status, loop, label, total_bytes):
    """MB-based progress bar for streaming downloads (Terabox/Mega)."""
    state = {'t': 0.0}

    def cb(done_bytes: int, total: int = 0):
        now = time.monotonic()
        tot = total or total_bytes or 0
        if now - state['t'] < 4 and (not tot or done_bytes < tot):
            return
        state['t'] = now
        if tot:
            pct = int(done_bytes * 100 / tot)
            bar = '█' * (pct // 10) + '░' * (10 - pct // 10)
            txt = f"{label}\n{bar} {pct}% ({human_size(done_bytes)}/{human_size(tot)})"
        else:
            txt = f"{label}\n{human_size(done_bytes)} downloaded..."
        asyncio.run_coroutine_threadsafe(_safe_edit(status, txt), loop)

    return cb


def make_torrent_progress_cb(status, loop):
    """Torrent card: progress + download speed + seed/peer counts."""
    state = {'t': 0.0}

    def cb(done_bytes: int, total: int = 0, speed_bps: int = 0, seeds: int = 0, peers: int = 0):
        now = time.monotonic()
        if now - state['t'] < 3 and (not total or done_bytes < total):
            return
        state['t'] = now
        if total:
            pct = int(done_bytes * 100 / max(total, 1))
            bar = '█' * (pct // 10) + '░' * (10 - pct // 10)
            prog = f"{bar} {pct}% ({human_size(done_bytes)}/{human_size(total)})"
        else:
            prog = f"{human_size(done_bytes)} downloaded..."
        speed = f"{human_size(speed_bps)}/s" if speed_bps else "—"
        txt = (
            f"Torrent downloading...\n{prog}\n"
            f"Speed: {speed} | Seeds: {seeds} | Peers: {peers}"
        )
        asyncio.run_coroutine_threadsafe(_safe_edit(status, txt), loop)

    return cb


async def start_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Send a link — I will download it and send it back on Telegram.\n\n"
        "Supported:\n"
        "- Gallery (e-hentai / pawchive) -> zip\n"
        "- Mega file/folder link\n"
        "- Terabox share link\n"
        "- Facebook post (photo/video)\n"
        "- Instagram post/reel\n"
        "- YouTube / TikTok video\n"
        "- Magnet / .torrent / ehtracker (original torrent files)\n"
        "- Any direct file link\n\n"
        "Commands: /ping /help"
    )


async def ping_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    t0 = time.monotonic()
    m = await update.message.reply_text("Pong...")
    ms = int((time.monotonic() - t0) * 1000)
    await m.edit_text(f"Pong! {ms}ms")


async def help_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Gallery link (e-hentai / pawchive) -> scan (count + size) -> download bar -> zip bar -> upload. Max single zip 2GB.\n\n"
        "Mega file -> direct. Mega folder -> zip.\n"
        "Terabox share -> files -> zip.\n"
        "FB / IG photo -> direct document. FB video -> document.\n"
        "YouTube video -> quality button. Shorts/TikTok -> auto 1080p.\n"
        "Magnet / .torrent / ehtracker -> downloads the original torrent files (built-in engine, no apt). Max ~1.9GB, 60 min.\n"
        "Any other link -> direct file (1 file as a document, several zipped, max 20 links).\n\n"
        "Limits: 2GB max file/zip, 60 min max video/torrent, no live stream.\n"
        "Every temp file is auto-deleted after sending."
    )


def extract_magnet(text: str):
    m = MAGNET_RE.search(text or "")
    if not m:
        return None
    return m.group(0).rstrip('.,;:!?)\'"')


def is_torrent_url(url: str) -> bool:
    low = (url or "").lower()
    if "ehtracker.org" in low:
        return True
    return low.split('?', 1)[0].endswith('.torrent')


def is_torrent_job_text(text: str) -> bool:
    """True when route_url would send this message to send_torrent (no JOB_SEM)."""
    if extract_magnet(text or ""):
        return True
    urls = [u.rstrip('.,;:!?)\'"')
            for u in URL_RE.findall(text or "")
            if u.rstrip('.,;:!?)\'"')]
    return bool(urls) and is_torrent_url(urls[0])


async def url_listener(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg:
        return
    # media captions can contain a URL too
    text = msg.text or msg.caption or ""
    if not URL_RE.search(text) and not extract_magnet(text):
        return
    # in channel posts effective_user can be None — avoid a crash (allow public channels)
    user = update.effective_user
    if user is not None and not is_allowed(user.id):
        print(f"Ignored URL from unauthorized user_id={user.id} "
              f"(ALLOWED_IDS={ALLOWED_IDS or 'empty'})", flush=True)
        return
    print(f"URL job from user_id={getattr(user, 'id', None)}: {text[:120]}", flush=True)
    # Torrents are unlimited; JOB_SEM only caps non-torrent downloads.
    if is_torrent_job_text(text):
        await route_url(update, text)
        return
    async with JOB_SEM:
        await route_url(update, text)


async def torrent_doc_listener(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """User sent a .torrent document — download it then run the torrent job (no job cap)."""
    msg = update.message
    if not msg or not msg.document:
        return
    name = (msg.document.file_name or "").lower()
    if not name.endswith(".torrent"):
        return
    user = update.effective_user
    if user is not None and not is_allowed(user.id):
        print(f"Ignored .torrent from unauthorized user_id={user.id}", flush=True)
        return
    print(f"Torrent file from user_id={getattr(user, 'id', None)}: {msg.document.file_name}", flush=True)
    staging = tempfile.mkdtemp(prefix="tgdl_")
    try:
        tpath = os.path.join(staging, "input.torrent")
        tg_file = await msg.document.get_file()
        await tg_file.download_to_drive(custom_path=tpath)
        await send_torrent(msg, tpath)
    except Exception as e:
        try:
            await msg.reply_text(f"Torrent error: {str(e)[:200]}")
        except Exception:
            pass
    finally:
        shutil.rmtree(staging, ignore_errors=True)


async def route_url(update: Update, text: str = None):
    if text is None:
        text = update.message.text or update.message.caption or ""
    magnet = extract_magnet(text)
    if magnet:
        await send_torrent(update.message, magnet)
        return
    urls = [u.rstrip('.,;:!?)\'"')
            for u in URL_RE.findall(text)
            if u.rstrip('.,;:!?)\'"')]
    if not urls:
        return
    urls = list(dict.fromkeys(urls))[:20]  # dedupe, max 20
    url = urls[0]
    if "mega.nz" in url or "mega.io" in url:
        await send_mega(update.message, url)
        return
    if is_terabox_url(url):
        await send_terabox(update.message, url)
        return
    if is_fb_url(url):
        await send_facebook(update.message, url)
        return
    if is_instagram_url(url):
        await send_instagram(update.message, url)
        return
    if is_video_url(url):
        await send_video(update.message, url)
        return
    if "e-hentai.org" in url or "exhentai.org" in url or "pawchive.pw" in url:
        await send_as_zip(update.message, url)
        return
    if is_torrent_url(url):
        await send_torrent(update.message, url)
        return
    await send_direct(update.message, urls)


def human_size(num):
    """Bytes -> '145.4 MB' format. Returns '?' for None/unknown."""
    if not num or num <= 0:
        return "?"
    units = ['B', 'KB', 'MB', 'GB', 'TB']
    i, f = 0, float(num)
    while f >= 1024 and i < len(units) - 1:
        f /= 1024
        i += 1
    txt = f"{f:.1f}".rstrip('0').rstrip('.')
    return f"{txt} {units[i]}"


async def send_as_zip(message, url: str):
    """For a gallery/post link, send the zip directly — no buttons."""
    loop = asyncio.get_running_loop()
    status = await message.reply_text(
        "Scanning...\n░░░░░░░░░░ 0% (finding images)"
    )
    workdir = tempfile.mkdtemp(prefix="tgdl_")
    try:
        # 1. Scan only — show count + size before the download starts
        info = await asyncio.to_thread(scan_any, url)
        if not info or not info.get('count'):
            await status.edit_text("No images found. Check the link / Cloudflare.")
            return

        n_files = info['count']
        est = info.get('est_bytes')
        est_txt = f"~{human_size(est)}" if est else "size unknown"
        await status.edit_text(
            f"{n_files} images, {est_txt}\nPreparing download..."
        )

        # 2. Download with progress bar
        target, total = await asyncio.to_thread(
            blocking_download, url, workdir, make_progress_cb(status, loop, "Downloading..."), info
        )

        if not target:
            await status.edit_text("Download failed. Check the link / Cloudflare.")
            return

        await zip_and_send(status, message.chat, target, total)
    except Exception as e:
        try:
            await status.edit_text(f"Error: {str(e)[:300]}")
        except Exception:
            pass
    finally:
        # permanently delete every temp file (downloaded images + zips),
        # otherwise VPS storage fills up
        shutil.rmtree(workdir, ignore_errors=True)


async def zip_and_send(status, chat, target_dir: str, total: int):
    """Downloaded folder -> zip (+progress) -> upload. Used by gallery + Terabox."""
    loop = asyncio.get_running_loop()
    n_files = sum(1 for _ in Path(target_dir).rglob("*")
                  if _.is_file() and not _.name.endswith(".tmp"))
    if n_files == 0:
        await status.edit_text("No files found.")
        return

    await status.edit_text(
        f"{n_files} files ({total/1048576:.1f}MB) — zipping..."
    )

    zipdir = os.path.join(os.path.dirname(target_dir.rstrip(os.sep)), "_zips")
    os.makedirs(zipdir, exist_ok=True)
    base = os.path.basename(target_dir.rstrip(os.sep))
    max_bytes = int(MAX_ZIP_MB * 1024 * 1024)

    await status.edit_text("Zipping...")
    zips, skipped = await asyncio.to_thread(
        make_zip_parts, target_dir, zipdir, base, max_bytes,
        make_progress_cb(status, loop, "Zipping..."),
    )
    if not zips:
        if skipped:
            await status.edit_text(
                f"Zip banano jayni — {skipped} file 2GB+ (Telegram limit).")
        else:
            await status.edit_text("Could not create the zip.")
        return

    n_zips = len(zips)
    await status.edit_text(f"Uploading {n_zips} zip {'file' if n_zips == 1 else 'files'}...")
    kinds = []
    for i, zp in enumerate(zips, start=1):
        size_mb = os.path.getsize(zp) / 1048576
        kinds.append(await send_one_file(chat, zp, f"{base} — part {i}/{len(zips)} ({size_mb:.1f}MB)"))

    summary = f"doc:{kinds.count('doc')} photo:{kinds.count('photo')} other:{kinds.count('other')} failed:{kinds.count('failed')}"
    print(f"Send kinds: {summary}", flush=True)
    skip_note = f", {skipped} file 2GB+ skip" if skipped else ""
    await status.edit_text(f"Done! {n_files} files, {len(zips)} zip ({summary}){skip_note}.")


def mega_folder_api(node, payload):
    """Mega share-context (n=node) API call. int return = errno."""
    seq = random.randint(100000, 999999)
    ep = f'https://g.api.mega.co.nz/cs?id={seq}&n={node}'
    r = requests.post(ep, json=payload, timeout=30)
    d = r.json()
    d = d[0] if isinstance(d, list) else d
    if isinstance(d, int):
        raise ValueError(f'MEGA_ERRNO_{d}')
    return d


def mega_fold_key(k8):
    return (k8[0] ^ k8[4], k8[1] ^ k8[5], k8[2] ^ k8[6], k8[3] ^ k8[7])


def blocking_mega_folder_download(url, workdir, byte_cb=None):
    """Mega folder link -> download all files (with decryption). Returns target_dir."""
    from Crypto.Cipher import AES
    from Crypto.Util import Counter
    from mega.crypto import (
        a32_to_str, base64_url_decode, decrypt_attr, decrypt_key,
        get_chunks, str_to_a32,
    )
    m = re.search(r'folder/([A-Za-z0-9_-]+)#([A-Za-z0-9_-]+)', url)
    if not m:
        raise ValueError("BAD_LINK")
    node, key_b64 = m.group(1), m.group(2)
    try:
        urlkey = str_to_a32(base64_url_decode(key_b64))
    except Exception:
        raise ValueError("BAD_LINK")

    try:
        data = mega_folder_api(node, [{'a': 'f', 'c': 1, 'ca': 1, 'r': 1}])
    except ValueError as e:
        code = str(e)
        if 'MEGA_ERRNO_-9' in code:
            raise ValueError("EXPIRED")
        if 'MEGA_ERRNO_-16' in code or 'MEGA_ERRNO_-18' in code:
            raise ValueError("QUOTA")
        if 'MEGA_ERRNO_-11' in code:
            raise ValueError("EACCESS")
        raise
    nodes = data.get('f', [])

    files = []
    for f in nodes:
        if f.get('t') != 0 or ':' not in (f.get('k') or ''):
            continue
        try:
            fk8 = decrypt_key(str_to_a32(base64_url_decode(f['k'].rsplit(':', 1)[1])), urlkey)
            enc_at = f.get('a') or f.get('at')
            at = decrypt_attr(base64_url_decode(enc_at), mega_fold_key(fk8)) if enc_at else None
            if not at or not at.get('n'):
                continue
            files.append((f['h'], at['n'], int(f.get('s') or 0), fk8))
        except Exception:
            continue
    if not files:
        raise ValueError("EMPTY")

    target_dir = os.path.join(workdir, sanitize_folder_name(f"mega_{node[:8]}"))
    os.makedirs(target_dir, exist_ok=True)
    total_all = sum(s for _, _, s, _ in files)
    done_all = [0]
    done_lock = threading.Lock()
    sess = requests.Session()

    def mac_update(encryptor, mac_encryptor, chunk):
        """Mega-exact MAC, but with a C-level bulk op instead of a per-block Python loop."""
        tail_len = len(chunk) % 16
        if tail_len:
            bulk, tail = chunk[:-tail_len], chunk[-tail_len:] + b'\0' * (16 - tail_len)
        else:
            bulk, tail = chunk[:-16], chunk[-16:]
        if bulk:
            encryptor.encrypt(bulk)
        return mac_encryptor.encrypt(encryptor.encrypt(tail))

    def fetch_one(item):
        handle, name, size, fk8 = item
        safe = sanitize_file_name(name)
        out = os.path.join(target_dir, safe)
        if os.path.exists(out):
            stem, dot, ext = safe.rpartition('.')
            k = 1
            while os.path.exists(out):
                out = os.path.join(target_dir, f"{stem}({k}){dot}{ext}" if dot else f"{safe}({k})")
                k += 1
        r = None  # avoid an unbound NameError in the finally block
        try:
            try:
                g = mega_folder_api(node, [{'a': 'g', 'g': 1, 'n': handle}])
            except ValueError as e:
                if 'QUOTA' in str(e) or '-16' in str(e) or '-18' in str(e):
                    raise ValueError("QUOTA")
                return
            tmp_url = g.get('g', '') if isinstance(g, dict) else ''
            if not tmp_url:
                return
            k = mega_fold_key(fk8)
            iv = fk8[4:6]
            meta_mac = fk8[6:8]
            k_str = a32_to_str(k)
            counter = Counter.new(128, initial_value=((iv[0] << 32) + iv[1]) << 64)
            aes = AES.new(k_str, AES.MODE_CTR, counter=counter)
            mac_str = '\0' * 16
            mac_encryptor = AES.new(k_str, AES.MODE_CBC, mac_str.encode("utf8"))
            iv_str = a32_to_str([iv[0], iv[1], iv[0], iv[1]])
            r = sess.get(tmp_url, stream=True, timeout=60)
            r.raise_for_status()
            raw = r.raw
            try:
                with open(out, 'wb') as f:
                    for _, chunk_size in get_chunks(size):
                        need, parts = chunk_size, []
                        while need > 0:
                            piece = raw.read(need)
                            if not piece:
                                break
                            parts.append(piece)
                            need -= len(piece)
                        chunk = aes.decrypt(b''.join(parts))
                        if not chunk:
                            break
                        f.write(chunk)
                        with done_lock:
                            done_all[0] += len(chunk)
                            cur = done_all[0]
                        if byte_cb is not None:
                            try:
                                byte_cb(cur, total_all)
                            except Exception:
                                pass
                        encryptor = AES.new(k_str, AES.MODE_CBC, iv_str)
                        mac_str = mac_update(encryptor, mac_encryptor, chunk)
            finally:
                try:
                    r.close()
                except Exception:
                    pass
            file_mac = str_to_a32(mac_str)
            if (file_mac[0] ^ file_mac[1], file_mac[2] ^ file_mac[3]) != meta_mac:
                try:
                    os.remove(out)  # corrupt file — drop it, the rest continue
                except OSError:
                    pass
                return
        except ValueError:
            raise
        except Exception as e:
            _thread_log(f" Mega file fail {name}: {str(e)[:100]}")
            try:
                if os.path.exists(out):
                    os.remove(out)
            except OSError:
                pass
        finally:
            if r is not None:
                try:
                    r.close()
                except Exception:
                    pass

    with ThreadPoolExecutor(max_workers=4) as ex:
        list(ex.map(fetch_one, files))

    got = [p for p in Path(target_dir).rglob("*") if p.is_file()]
    if not got:
        raise ValueError("EMPTY")
    return target_dir


def blocking_mega_download(url: str, workdir: str, byte_cb=None):
    """Single file from a Mega file link, all files from a folder link.
    Returns a file path or a folder path, else raises."""
    if '/folder/' in url or '#F!' in url or re.search(r'folder/([A-Za-z0-9_-]+)#', url):
        return blocking_mega_folder_download(url, workdir, byte_cb)
    from mega import Mega
    mega = Mega()
    # pro login only when both email + password are set (raises the quota)
    m = mega.login(MEGA_EMAIL, MEGA_PASSWORD) if (MEGA_EMAIL and MEGA_PASSWORD) else mega.login()
    got = m.download_url(url, dest_path=workdir)
    path = got if isinstance(got, str) else None
    if not path or not os.path.isfile(path):
        # fallback: look for a new file in workdir
        cands = [os.path.join(workdir, f) for f in os.listdir(workdir)]
        cands = [p for p in cands if os.path.isfile(p)]
        if not cands:
            raise RuntimeError("DOWNLOAD_EMPTY")
        path = max(cands, key=os.path.getmtime)
    return path


async def send_mega(message, url: str):
    """Mega link: a single file goes as a document, a folder/multiple as zip."""
    loop = asyncio.get_running_loop()
    status = await message.reply_text("Downloading from Mega...")
    workdir = tempfile.mkdtemp(prefix="tgdl_")
    try:
        target = await asyncio.to_thread(
            blocking_mega_download, url, workdir,
            make_byte_progress_cb(status, loop, "Downloading from Mega...", 0),
        )
        if not target:
            await status.edit_text("Download failed. Check the link.")
            return

        if os.path.isdir(target):
            files = [p for p in Path(target).rglob("*") if p.is_file()]
            if len(files) == 1:
                target = files[0]
            else:
                total = 0
                for p in files:
                    try:
                        total += os.path.getsize(p)
                    except OSError:
                        pass
                await zip_and_send(status, message.chat, target, total)
                return

        size_mb = os.path.getsize(target) / 1048576
        if size_mb > 2000:
            await status.edit_text(f"File too big ({size_mb:.0f}MB) — Telegram max 2GB.")
            return

        name = os.path.basename(target)
        await status.edit_text(f"Uploading {name} ({size_mb:.1f}MB)...")
        chat = message.chat
        k = await send_one_file(chat, target, name)
        print(f"Mega send kind: {k} ({name})", flush=True)
        await status.edit_text(f"Done! {name} ({size_mb:.1f}MB).")
    except ValueError as e:
        code = str(e)
        msg = {
            "EXPIRED": "Link expired/deleted. Send a new link.",
            "EMPTY": "No files found in this folder.",
            "QUOTA": "Mega free quota exhausted (IP limit). Try later or set MEGA_EMAIL/PASSWORD.",
            "EACCESS": "Access denied. Check the link.",
            "BAD_LINK": "Could not parse the link. Send a Mega file/folder link.",
        }.get(code)
        if msg is None and code.startswith("MEGA_ERRNO_"):
            msg = "Mega error. Try again later."
        await status.edit_text(msg or f"Error: {code[:200]}")
    except Exception as e:
        err = str(e)
        if 'quota' in err.lower() or 'overquota' in err.lower() or 'EOVERQUOTA' in err:
            await status.edit_text("Mega free quota exhausted (IP limit). Try later or set MEGA_EMAIL/PASSWORD.")
        else:
            try:
                await status.edit_text(f"Error: {err[:300]}")
            except Exception:
                pass
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


TERA_ERRORS = {
    'BAD_LINK': "Could not parse the link. Send a Terabox share link.",
    'PAGE_FAIL': "Could not open the Terabox page. Check the link / network.",
    'VERIFY': "Terabox is asking for verification (VPS IP blocked). Try later or add cookies.",
    'EXPIRED': "Link expired/deleted. Send a new share link.",
    'EMPTY': "No files found in this share.",
}


async def send_terabox(message, url: str):
    """Terabox share link -> download files -> zip -> send."""
    loop = asyncio.get_running_loop()
    status = await message.reply_text("Connecting to Terabox...")
    workdir = tempfile.mkdtemp(prefix="tgdl_")
    try:
        target = await asyncio.to_thread(
            blocking_terabox_download, url, workdir,
            make_byte_progress_cb(status, loop, "Downloading from Terabox...", 0),
        )
        if not target:
            await status.edit_text("Download failed. Check the link.")
            return
        total = 0
        for root, _, fns in os.walk(target):
            for fn in fns:
                try:
                    total += os.path.getsize(os.path.join(root, fn))
                except OSError:
                    pass
        await zip_and_send(status, message.chat, target, total)
    except ValueError as e:
        msg = TERA_ERRORS.get(str(e), None)
        if msg is None and str(e).startswith('ERRNO_'):
            msg = "Terabox is asking for login/verification. Try again later."
        await status.edit_text(msg or f"Error: {str(e)[:200]}")
    except Exception as e:
        try:
            await status.edit_text(f"Error: {str(e)[:300]}")
        except Exception:
            pass
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


TORRENT_ERRORS = {
    "NO_ARIA2": "Could not start the built-in torrent engine. Try again, or send the gallery link instead.",
    "BAD_TORRENT": "Could not read this .torrent file.",
    "TOO_BIG": "Torrent is over ~1.9GB — Telegram will not take it.",
    "TIMEOUT": "Torrent timed out (60 min) — few/no peers or too slow.",
    "FAIL": "Torrent download failed. Check the magnet/.torrent and try again.",
    "EMPTY": "Torrent finished but no files were found.",
}

EH_GALLERY_IN_TEXT_RE = re.compile(
    r'https?://(?:e-hentai\.org|exhentai\.org)/g/\d+/[0-9a-f]+/?',
    re.I,
)

# Built-in static aria2 (no apt) — downloads once into ./bin/aria2c
_ARIA2_STATIC_URLS = {
    "x86_64": ("https://github.com/jingjingxyk/build-static-aria2/releases/"
               "download/v1.1.0/aria2c-1.37.0-linux-x64.tar.xz"),
    "amd64": ("https://github.com/jingjingxyk/build-static-aria2/releases/"
              "download/v1.1.0/aria2c-1.37.0-linux-x64.tar.xz"),
    "aarch64": ("https://github.com/jingjingxyk/build-static-aria2/releases/"
                "download/v1.1.0/aria2c-1.37.0-linux-arm64.tar.xz"),
    "arm64": ("https://github.com/jingjingxyk/build-static-aria2/releases/"
              "download/v1.1.0/aria2c-1.37.0-linux-arm64.tar.xz"),
}
_aria2_ensure_lock = threading.Lock()


def _aria2_bin_dir():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "bin")


def _aria2_local_path():
    return os.path.join(_aria2_bin_dir(), "aria2c")


def ensure_aria2c():
    """System aria2c, else ./bin/aria2c, else download a static build once (no apt)."""
    found = shutil.which("aria2c")
    if found:
        return found
    local = _aria2_local_path()
    if os.path.isfile(local) and os.access(local, os.X_OK):
        return local

    with _aria2_ensure_lock:
        if os.path.isfile(local) and os.access(local, os.X_OK):
            return local
        import platform
        import tarfile
        mach = (platform.machine() or "").lower()
        url = _ARIA2_STATIC_URLS.get(mach)
        if not url:
            print(f" No static aria2 for arch={mach}", flush=True)
            return None
        os.makedirs(_aria2_bin_dir(), exist_ok=True)
        archive = os.path.join(_aria2_bin_dir(), "aria2c-static.tar.xz")
        print(f" Downloading built-in aria2c ({mach})...", flush=True)
        try:
            with requests.get(url, stream=True, timeout=180) as r:
                r.raise_for_status()
                with open(archive, "wb") as f:
                    for chunk in r.iter_content(256 * 1024):
                        if chunk:
                            f.write(chunk)
            with tarfile.open(archive, "r:xz") as tar:
                member = next(
                    (m for m in tar.getmembers()
                     if m.isfile() and os.path.basename(m.name) == "aria2c"),
                    None,
                )
                if member is None:
                    print(" Static aria2 archive missing aria2c", flush=True)
                    return None
                member.name = "aria2c"
                try:
                    tar.extract(member, path=_aria2_bin_dir(), filter="data")
                except TypeError:
                    tar.extract(member, path=_aria2_bin_dir())
            os.chmod(local, 0o755)
            if os.path.isfile(local) and os.access(local, os.X_OK):
                print(f" Built-in aria2c ready: {local}", flush=True)
                return local
        except Exception as e:
            print(f" Built-in aria2 download fail: {str(e)[:160]}", flush=True)
            return None
        finally:
            try:
                if os.path.exists(archive):
                    os.remove(archive)
            except OSError:
                pass
    return None


def _bdecode(data: bytes, i: int = 0):
    """Minimal bencode decoder (no third-party torrent libs)."""
    if i >= len(data):
        raise ValueError("BAD_TORRENT")
    c = data[i:i + 1]
    if c == b'i':
        j = data.index(b'e', i)
        return int(data[i + 1:j] or 0), j + 1
    if c == b'l':
        i += 1
        out = []
        while data[i:i + 1] != b'e':
            v, i = _bdecode(data, i)
            out.append(v)
        return out, i + 1
    if c == b'd':
        i += 1
        out = {}
        while data[i:i + 1] != b'e':
            k, i = _bdecode(data, i)
            v, i = _bdecode(data, i)
            out[k] = v
        return out, i + 1
    if c.isdigit():
        j = data.index(b':', i)
        n = int(data[i:j])
        start = j + 1
        return data[start:start + n], start + n
    raise ValueError("BAD_TORRENT")


def _bdecode_root(data: bytes):
    try:
        obj, _ = _bdecode(data, 0)
        if not isinstance(obj, dict):
            raise ValueError("BAD_TORRENT")
        return obj
    except Exception:
        raise ValueError("BAD_TORRENT")


def _b_str(v) -> str:
    if isinstance(v, bytes):
        return v.decode("utf-8", "replace")
    if isinstance(v, str):
        return v
    return ""


def parse_torrent_bytes(data: bytes) -> dict:
    """Parse .torrent → name/comment/webseeds/files (raw HTTP path, no BT client)."""
    root = _bdecode_root(data)
    info = root.get(b"info") or {}
    name = _b_str(info.get(b"name"))
    comment = _b_str(root.get(b"comment"))
    publisher = _b_str(root.get(b"publisher"))
    raw_urls = root.get(b"url-list") or []
    if isinstance(raw_urls, (bytes, str)):
        raw_urls = [raw_urls]
    url_list = [_b_str(u).strip() for u in raw_urls if _b_str(u).strip()]
    files = []
    if b"files" in info:
        for f in info.get(b"files") or []:
            parts = f.get(b"path") or []
            rel = "/".join(_b_str(p) for p in parts)
            length = int(f.get(b"length") or 0)
            if rel:
                files.append({"path": rel, "length": length})
    else:
        length = int(info.get(b"length") or 0)
        if name:
            files.append({"path": name, "length": length})
    return {
        "name": name,
        "comment": comment,
        "publisher": publisher,
        "url_list": url_list,
        "files": files,
        "total": sum(f["length"] for f in files),
    }


def gallery_url_from_torrent_meta(meta: dict):
    """EH/exhentai gallery URL hidden in torrent comment/name (ehtracker torrents)."""
    blob = " ".join([
        meta.get("comment") or "",
        meta.get("name") or "",
        meta.get("publisher") or "",
    ])
    m = EH_GALLERY_IN_TEXT_RE.search(blob)
    return m.group(0).rstrip("/") + "/" if m else None


def eh_gid_from_torrent_source(source: str, torrent_bytes: bytes = None) -> str:
    """ehtracker /get/GID/... or announce URL embeds the gallery id."""
    m = re.search(r'ehtracker\.org/get/(\d+)/', source or "", re.I)
    if m:
        return m.group(1)
    m = re.search(r'ehtracker\.org/(\d+)/announce', source or "", re.I)
    if m:
        return m.group(1)
    if torrent_bytes:
        # announce is plain ASCII in the bencoded file
        m = re.search(br'ehtracker\.org/(\d+)/announce', torrent_bytes)
        if m:
            return m.group(1).decode("ascii", "replace")
        m = re.search(br'ehtracker\.org/get/(\d+)/', torrent_bytes)
        if m:
            return m.group(1).decode("ascii", "replace")
    return ""


def resolve_eh_gallery_url(gid: str) -> str:
    """Look up https://e-hentai.org/g/{gid}/{token}/ via site search (gid:N)."""
    if not gid or not gid.isdigit():
        return ""
    from urllib.parse import quote
    search = f"https://e-hentai.org/?f_search={quote('gid:' + gid)}"
    res = safe_get(search, timeout=30, retries=PAGE_RETRIES, quiet=True)
    if res is None or not res.text:
        return ""
    m = re.search(
        rf'https?://(?:e-hentai\.org|exhentai\.org)/g/{re.escape(gid)}/([0-9a-f]+)/?',
        res.text,
        re.I,
    )
    if not m:
        # relative href="/g/GID/TOKEN/"
        m = re.search(rf'href="(/g/{re.escape(gid)}/([0-9a-f]+)/?)"', res.text, re.I)
        if m:
            return f"https://e-hentai.org/g/{gid}/{m.group(2)}/"
        return ""
    token = m.group(1)
    return f"https://e-hentai.org/g/{gid}/{token}/"


def load_torrent_bytes(source: str) -> bytes:
    """Local path or http(s) .torrent URL → raw bytes."""
    if os.path.isfile(source):
        with open(source, "rb") as f:
            data = f.read()
        if not data:
            raise ValueError("BAD_TORRENT")
        return data
    if source.lower().startswith(("http://", "https://")):
        # ehtracker sometimes needs the same session stack as EH pages
        if "ehtracker.org" in source.lower():
            r = get_scraper().get(source, timeout=60)
        else:
            r = requests.get(
                source, timeout=60,
                headers={"User-Agent": TERA_UA, "Accept": "*/*"},
            )
        if r is None or getattr(r, "status_code", 0) != 200 or not r.content:
            raise ValueError("BAD_TORRENT")
        # reject HTML error pages pretending to be a torrent
        if r.content.lstrip()[:1] not in (b"d", b"l", b"i"):
            raise ValueError("BAD_TORRENT")
        return r.content
    raise ValueError("BAD_TORRENT")


def blocking_webseed_download(meta: dict, workdir: str, byte_cb=None):
    """Download torrent files via HTTP web seeds only (no BitTorrent client)."""
    seeds = meta.get("url_list") or []
    files = meta.get("files") or []
    if not seeds or not files:
        raise ValueError("NO_ARIA2")
    total = meta.get("total") or 0
    if total > TORRENT_MAX_BYTES:
        raise ValueError("TOO_BIG")
    folder = sanitize_folder_name(meta.get("name") or "torrent") or "torrent"
    target = os.path.join(workdir, folder)
    os.makedirs(target, exist_ok=True)
    done_all = [0]
    sess = requests.Session()
    sess.headers.update({"User-Agent": TERA_UA})

    for fi in files:
        rel = fi["path"].replace("\\", "/").lstrip("/")
        out = os.path.join(target, *rel.split("/"))
        os.makedirs(os.path.dirname(out) or target, exist_ok=True)
        ok = False
        for base in seeds:
            base = base.rstrip("/")
            # webseed forms: base/file  OR  base == full file URL when single-file
            candidates = [f"{base}/{rel}", f"{base}/{os.path.basename(rel)}"]
            if len(files) == 1:
                candidates.insert(0, base)
            for url in candidates:
                try:
                    with sess.get(url, stream=True, timeout=(30, 300)) as r:
                        if r.status_code != 200:
                            continue
                        wrote = 0
                        tmp = out + ".tmp"
                        with open(tmp, "wb") as f:
                            for chunk in r.iter_content(256 * 1024):
                                if not chunk:
                                    continue
                                wrote += len(chunk)
                                done_all[0] += len(chunk)
                                if done_all[0] > TORRENT_MAX_BYTES:
                                    raise ValueError("TOO_BIG")
                                f.write(chunk)
                                if byte_cb is not None:
                                    try:
                                        byte_cb(done_all[0], total)
                                    except Exception:
                                        pass
                        if wrote < 1024:
                            try:
                                os.remove(tmp)
                            except OSError:
                                pass
                            continue
                        os.replace(tmp, out)
                        ok = True
                        break
                except ValueError:
                    raise
                except Exception:
                    continue
            if ok:
                break
        if not ok:
            raise ValueError("FAIL")
    return target


def _dir_nbytes(root: str) -> int:
    total = 0
    for dirpath, _, filenames in os.walk(root):
        for fn in filenames:
            if fn.endswith(('.aria2', '.torrent')):
                continue
            try:
                total += os.path.getsize(os.path.join(dirpath, fn))
            except OSError:
                pass
    return total


def _free_tcp_port() -> int:
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(('127.0.0.1', 0))
        return int(s.getsockname()[1])


def _aria2_rpc(port: int, method: str, params=None):
    payload = {"jsonrpc": "2.0", "id": "tgdl", "method": method, "params": params or []}
    r = requests.post(f"http://127.0.0.1:{port}/jsonrpc", json=payload, timeout=2)
    r.raise_for_status()
    data = r.json()
    if "error" in data:
        raise RuntimeError(str(data["error"])[:120])
    return data.get("result")


def _aria2_active_stats(port: int):
    """Best active BT download: done/total/speed/seeds/peers. None if RPC not ready."""
    try:
        active = _aria2_rpc(port, "aria2.tellActive", [[
            "gid", "status", "totalLength", "completedLength",
            "downloadSpeed", "numSeeders", "connections",
        ]]) or []
        waiting = []
        if not active:
            waiting = _aria2_rpc(port, "aria2.tellWaiting", [0, 1, [
                "gid", "status", "totalLength", "completedLength",
                "downloadSpeed", "numSeeders", "connections",
            ]]) or []
        rows = active or waiting
        if not rows:
            return None
        d = rows[0]
        return {
            "done": int(d.get("completedLength") or 0),
            "total": int(d.get("totalLength") or 0),
            "speed": int(d.get("downloadSpeed") or 0),
            "seeds": int(d.get("numSeeders") or 0),
            "peers": int(d.get("connections") or 0),
        }
    except Exception:
        return None


def blocking_torrent_download(source: str, workdir: str, byte_cb=None):
    """Download original torrent payload via aria2c (system or built-in static binary)."""
    import subprocess

    aria = ensure_aria2c()
    if not aria:
        raise ValueError("NO_ARIA2")

    out = os.path.join(workdir, "torrent")
    os.makedirs(out, exist_ok=True)

    # If caller passed a local .torrent outside workdir, copy it in (stable path).
    src = source
    if os.path.isfile(source):
        local = os.path.join(workdir, "input.torrent")
        if os.path.abspath(source) != os.path.abspath(local):
            shutil.copy2(source, local)
        src = local

    rpc_port = _free_tcp_port()
    cmd = [
        aria,
        f"--dir={out}",
        "--enable-rpc",
        f"--rpc-listen-port={rpc_port}",
        "--rpc-listen-all=false",
        "--seed-time=0",
        "--max-upload-limit=1K",
        "--bt-enable-lpd=true",
        "--enable-dht=true",
        "--enable-peer-exchange=true",
        "--summary-interval=0",
        "--console-log-level=error",
        "--allow-overwrite=true",
        "--auto-file-renaming=false",
        "--file-allocation=none",
        "--continue=true",
        "--check-certificate=false",
        src,
    ]
    print(f" aria2c start (rpc={rpc_port}): {src[:120]}", flush=True)
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    t0 = time.time()
    last_cb = 0.0
    try:
        while proc.poll() is None:
            if time.time() - t0 > TORRENT_TIMEOUT_SEC:
                proc.kill()
                try:
                    proc.wait(timeout=10)
                except Exception:
                    pass
                raise ValueError("TIMEOUT")
            stats = _aria2_active_stats(rpc_port)
            done = (stats or {}).get("done") or _dir_nbytes(out)
            total_len = (stats or {}).get("total") or 0
            if done > TORRENT_MAX_BYTES or (total_len and total_len > TORRENT_MAX_BYTES):
                proc.kill()
                try:
                    proc.wait(timeout=10)
                except Exception:
                    pass
                raise ValueError("TOO_BIG")
            now = time.time()
            if byte_cb is not None and now - last_cb >= 3:
                try:
                    if stats:
                        byte_cb(
                            stats["done"], stats["total"],
                            speed_bps=stats["speed"],
                            seeds=stats["seeds"],
                            peers=stats["peers"],
                        )
                    else:
                        byte_cb(done, 0)
                except TypeError:
                    # plain byte_cb(done, total) from older callers
                    try:
                        byte_cb(done, total_len)
                    except Exception:
                        pass
                except Exception:
                    pass
                last_cb = now
            time.sleep(2)
        if proc.returncode not in (0, None):
            raise ValueError("FAIL")
    finally:
        if proc.poll() is None:
            proc.kill()
            try:
                proc.wait(timeout=10)
            except Exception:
                pass

    # Drop aria2 control / metadata leftovers — keep only content files.
    for dirpath, _, filenames in os.walk(out):
        for fn in filenames:
            if fn.endswith(('.aria2', '.torrent')):
                try:
                    os.remove(os.path.join(dirpath, fn))
                except OSError:
                    pass

    files = [p for p in Path(out).rglob("*") if p.is_file()]
    if not files:
        raise ValueError("EMPTY")
    total = _dir_nbytes(out)
    if total > TORRENT_MAX_BYTES:
        raise ValueError("TOO_BIG")
    print(f" aria2c done: {len(files)} files, {total // 1048576}MB", flush=True)
    return out


async def _send_torrent_result(status, chat, target):
    """Upload original torrent payload: 1 file direct, many as zip."""
    files = sorted(p for p in Path(target).rglob("*") if p.is_file())
    if not files:
        await status.edit_text(TORRENT_ERRORS["EMPTY"])
        return
    if len(files) == 1:
        fp = files[0]
        size_mb = os.path.getsize(fp) / 1048576
        if size_mb > 2000:
            await status.edit_text(f"File too big ({size_mb:.0f}MB) — Telegram max 2GB.")
            return
        await status.edit_text(f"Uploading original {fp.name} ({size_mb:.1f}MB)...")
        await send_one_file(chat, str(fp), fp.name)
        await status.edit_text(f"Done! {fp.name} ({size_mb:.1f}MB).")
        return
    await zip_and_send(status, chat, target, _dir_nbytes(target))


async def send_torrent(message, source: str):
    """Download the original files inside the torrent (not a gallery re-scrape)."""
    loop = asyncio.get_running_loop()
    src = (source or "").strip()
    status = await message.reply_text("Starting torrent download...")
    workdir = tempfile.mkdtemp(prefix="tgdl_")
    try:
        tpath = src
        meta = None

        if not src.lower().startswith("magnet:"):
            if os.path.isfile(src):
                tpath = src
                try:
                    with open(src, "rb") as f:
                        meta = parse_torrent_bytes(f.read())
                except ValueError:
                    meta = None
            else:
                await status.edit_text("Fetching .torrent metadata...")
                data = await asyncio.to_thread(load_torrent_bytes, src)
                meta = await asyncio.to_thread(parse_torrent_bytes, data)
                tpath = os.path.join(workdir, "input.torrent")
                with open(tpath, "wb") as f:
                    f.write(data)

            if meta and meta.get("total") and meta["total"] > TORRENT_MAX_BYTES:
                raise ValueError("TOO_BIG")

            # Fast path: HTTP web seeds still give the original torrent files
            if meta and meta.get("url_list"):
                await status.edit_text("Downloading original files via web seeds...")
                target = await asyncio.to_thread(
                    blocking_webseed_download, meta, workdir,
                    make_byte_progress_cb(
                        status, loop, "Downloading original...", meta.get("total") or 0
                    ),
                )
                await _send_torrent_result(status, message.chat, target)
                return

        need_engine = not shutil.which("aria2c") and not (
            os.path.isfile(_aria2_local_path()) and os.access(_aria2_local_path(), os.X_OK)
        )
        if need_engine:
            await status.edit_text("Preparing built-in torrent engine (one-time)...")

        name_hint = (meta or {}).get("name") or ""
        if name_hint:
            await status.edit_text(f"Downloading original torrent file...\n{name_hint[:80]}")
        else:
            await status.edit_text("Downloading original torrent files...")

        target = await asyncio.to_thread(
            blocking_torrent_download, tpath, workdir,
            make_torrent_progress_cb(status, loop),
        )
        await _send_torrent_result(status, message.chat, target)
    except ValueError as e:
        await status.edit_text(TORRENT_ERRORS.get(str(e), f"Error: {str(e)[:200]}"))
    except Exception as e:
        try:
            await status.edit_text(f"Error: {str(e)[:300]}")
        except Exception:
            pass
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def blocking_ytdlp_download(url, workdir, byte_cb=None, height=1080):
    """Download video/image with yt-dlp (best source <= height, 1900MB cap). Returns [file paths].
    Prefers original streams (remux only) over lower-quality mp4-only picks.
    Raises ValueError(LIVE/TOO_LONG/TOO_BIG/LOGIN/NONE)."""
    import yt_dlp

    def hook(d):
        if d.get('status') == 'downloading' and byte_cb is not None:
            try:
                byte_cb(d.get('downloaded_bytes') or 0,
                        d.get('total_bytes') or d.get('total_bytes_estimate') or 0)
            except Exception:
                pass

    opts = {
        # Best video+audio at/under height first (any codec) — remux keeps quality.
        # MP4/M4A preferred next for Telegram-friendly containers without re-encoding.
        'format': (
            f'bv*[height<={height}]+ba/'
            f'bv*[height<={height}][ext=mp4]+ba[ext=m4a]/'
            f'b[height<={height}]/best[height<={height}]/best'
        ),
        'merge_output_format': 'mp4',
        'max_filesize': 1900 * 1024 * 1024,
        'noplaylist': True,
        'quiet': True,
        'no_warnings': True,
        'retries': 3,
        'concurrent_fragment_downloads': 4,
        'outtmpl': os.path.join(workdir, '%(title).80s [%(id)s]-%(autonumber)02d.%(ext)s'),
        'progress_hooks': [hook],
    }
    cookies_path = find_cookies_file()
    if cookies_path:
        opts['cookiefile'] = cookies_path

    with yt_dlp.YoutubeDL(opts) as ydl:
        hit = INFO_CACHE.get(url)
        if hit and time.time() - hit[0] < INFO_TTL:
            info = hit[1]
        else:
            try:
                info = ydl.extract_info(url, download=False)
            except Exception as e:
                err = str(e).lower()
                if 'sign in' in err or 'login' in err or 'cookies' in err or 'private' in err:
                    raise ValueError("LOGIN")
                raise
        if not info:
            raise ValueError("NONE")
        if info.get('is_live'):
            raise ValueError("LIVE")
        dur = info.get('duration') or 0
        if dur and dur > VIDEO_MAX_MINUTES * 60:
            raise ValueError("TOO_LONG")
        try:
            ydl.download([url])
        except Exception as e:
            err = str(e).lower()
            if 'larger than' in err or 'max-filesize' in err or 'file size' in err:
                raise ValueError("TOO_BIG")
            if 'sign in' in err or 'login' in err or 'cookies' in err or 'private' in err:
                raise ValueError("LOGIN")
            raise

    cands = [os.path.join(workdir, f) for f in os.listdir(workdir)]
    cands = sorted([p for p in cands if os.path.isfile(p)])
    if not cands:
        raise ValueError("NONE")
    return cands


def probe_audio(path):
    """Check for an audio stream with ffprobe. '' / ' (no audio in source)' / ' (with audio)'."""
    import subprocess
    if not shutil.which('ffprobe'):
        return ""
    try:
        r = subprocess.run(
            ['ffprobe', '-v', 'error', '-show_entries', 'stream=codec_type',
             '-of', 'csv=p=0', path],
            capture_output=True, text=True, timeout=30,
        )
        types = r.stdout.lower()
        if 'audio' in types:
            return " (with audio)"
        return " (no audio in source)"
    except Exception:
        return ""


VIDEO_ERRORS = {
    "LIVE": "Live streams cannot be downloaded.",
    "TOO_BIG": "Video is over 1.9GB — Telegram will not take it.",
    "LOGIN": "Login wall (private/needs cookies). Provide cookies.txt.",
    "NONE": "No video found. Check the link.",
}


def fetch_video_info(url):
    """yt-dlp info only (no download). Returns (info, error_code). 10 min cache."""
    import yt_dlp
    now = time.time()
    hit = INFO_CACHE.get(url)
    if hit and now - hit[0] < INFO_TTL:
        return hit[1], ""
    opts = {
        'quiet': True, 'no_warnings': True, 'noplaylist': True,
        'retries': 3,
    }
    cookies_path = find_cookies_file()
    if cookies_path:
        opts['cookiefile'] = cookies_path
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as e:
        err = str(e).lower()
        if 'sign in' in err or 'login' in err or 'cookies' in err or 'private' in err:
            return None, "LOGIN"
        return None, "NONE"
    if not info:
        return None, "NONE"
    if info.get('is_live'):
        return None, "LIVE"
    dur = info.get('duration') or 0
    if dur and dur > VIDEO_MAX_MINUTES * 60:
        return None, "TOO_LONG"
    INFO_CACHE[url] = (now, info)
    # keep the cache small — never more than 50 entries
    while len(INFO_CACHE) > 50:
        INFO_CACHE.pop(next(iter(INFO_CACHE)))
    return info, ""


def available_heights(info, cap=1080):
    """Video heights from the info (up to cap), largest first. Max 5.
    Includes VP9/AV1 ladders — not only mp4 — so quality buttons match real best."""
    seen = set()
    for f in info.get('formats') or []:
        h = f.get('height')
        if not h or h > cap:
            continue
        if f.get('vcodec') in (None, 'none'):
            continue
        seen.add(int(h))
    return sorted(seen, reverse=True)[:5]


async def send_video(message, url: str):
    """Social video: quality buttons for regular YT, auto-highest for Shorts and others."""
    loop = asyncio.get_running_loop()
    status = await message.reply_text("Fetching video info...")
    try:
        info, err = await asyncio.to_thread(fetch_video_info, url)
    except Exception as e:
        await status.edit_text(f"Error: {str(e)[:200]}")
        return
    if err:
        if err == "TOO_LONG":
            await status.edit_text(f"Video over {VIDEO_MAX_MINUTES} min — refused.")
        else:
            await status.edit_text(VIDEO_ERRORS.get(err, "No video found."))
        return

    if is_youtube_video(url):
        heights = await asyncio.to_thread(available_heights, info)
        if len(heights) > 1:
            key = uuid.uuid4().hex[:8]
            sender = message.from_user.id if message.from_user else message.chat.id
            PENDING_Q[key] = {"url": url, "user_id": sender, "ts": time.time(),
                              "title": info.get('title') or 'video'}
            # drop old entries (30 min+)
            for k in [k for k, v in PENDING_Q.items() if time.time() - v.get("ts", 0) > 1800]:
                PENDING_Q.pop(k, None)
            kb = InlineKeyboardMarkup([[
                InlineKeyboardButton(f"{h}p", callback_data=f"q:{key}:{h}")
                for h in heights
            ]])
            await status.edit_text(
                f"{(info.get('title') or 'Video')[:80]}\nChoose quality:",
                reply_markup=kb,
            )
            return
        # only one quality available — go direct
        h = heights[0] if heights else 1080
        await download_and_send_video(status, message.chat, url, h, loop)
        return

    await download_and_send_video(status, message.chat, url, 1080, loop)


async def download_and_send_video(status, chat, url: str, height: int, loop):
    """Download at the chosen/auto quality, send, then clean up. 1 file=direct, many=zip."""
    workdir = tempfile.mkdtemp(prefix="tgdl_")
    try:
        await status.edit_text(f"Downloading video ({height}p)...")
        try:
            targets = await asyncio.to_thread(
                blocking_ytdlp_download, url, workdir,
                make_byte_progress_cb(status, loop, "Downloading video...", 0),
                height,
            )
        except ValueError as e:
            code = str(e)
            await status.edit_text(VIDEO_ERRORS.get(code, f"Error: {code[:200]}"))
            return
        if len(targets) == 1:
            target = targets[0]
            size_mb = os.path.getsize(target) / 1048576
            name = os.path.basename(target)
            audio_note = ""
            if name.lower().endswith(('.mp4', '.webm', '.mov', '.m4v', '.mkv')):
                audio_note = await asyncio.to_thread(probe_audio, target)
            await status.edit_text(f"Uploading {name} ({size_mb:.1f}MB)...")
            k = await send_one_file(chat, target, name)
            print(f"Video send kind: {k} ({name})", flush=True)
            await status.edit_text(f"Done! {name} ({size_mb:.1f}MB){audio_note}.")
            return
        # social carousel/multiple: all as direct documents (no zip)
        kinds, sent = [], 0
        await status.edit_text(f"Sending {len(targets)} files (original)...")
        for i, fp in enumerate(sorted(targets), start=1):
            try:
                kinds.append(await send_one_file(chat, fp, os.path.basename(fp)))
                sent += 1
            except Exception as e:
                kinds.append('failed')
                print(f"Social send fail {fp}: {str(e)[:120]}", flush=True)
            if i % 20 == 0:
                try:
                    await status.edit_text(f"{i}/{len(targets)} sent...")
                except Exception:
                    pass
        summary = f"doc:{kinds.count('doc')} photo:{kinds.count('photo')} failed:{kinds.count('failed')}"
        print(f"Social send kinds: {summary}", flush=True)
        await status.edit_text(f"Done! {sent}/{len(targets)} files sent ({summary}).")
    except Exception as e:
        try:
            await status.edit_text(f"Error: {str(e)[:300]}")
        except Exception:
            pass
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


async def on_quality_choice(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    try:
        _, key, h = q.data.split(":", 2)
        height = int(h)
    except ValueError:
        return
    if height <= 0 or height > 1080:
        return  # ignore forged callbacks
    # auth first — an unauthorized click must not destroy someone else's pending job
    item = PENDING_Q.get(key)
    if not item:
        await q.edit_message_text("Expired — send the link again.")
        return
    if time.time() - item.get("ts", 0) > 1800:
        PENDING_Q.pop(key, None)
        await q.edit_message_text("Expired — send the link again.")
        return
    # Only the user who requested the link may pick quality (never gate on is_allowed —
    # when ALLOWED_IDS is empty is_allowed is always True and would let anyone hijack).
    if q.from_user.id != item["user_id"]:
        await q.edit_message_text("This download belongs to another user — send your own link.")
        return
    PENDING_Q.pop(key, None)
    status = await q.edit_message_text("Starting download...")
    await download_and_send_video(status, q.message.chat, item["url"], height,
                                  asyncio.get_running_loop())


def is_fb_url(url):
    low = url.lower()
    return any(d in low for d in FB_DOMAINS)


def fb_big_variant(url):
    """ctp thumb param -> s2048 full (the signature stays valid, the CDN serves bigger)."""
    if 'ctp=' in url:
        return re.sub(r'ctp=[^&]*', 'ctp=s2048x2048', url)
    return url


def fb_attachment_nodes(page):
    """all_subattachments blocks: [(mediaset_token, declared, items)].
    items = [(fbid, viewer_uri)], viewer_image = signed full-size.
    The caller matches the post-ID to pick the right block."""
    out = []
    for m in re.finditer(r'"all_subattachments"\s*:\s*\{\s*"count"\s*:\s*(\d+)\s*,\s*"nodes"\s*:\s*\[', page):
        try:
            total = int(m.group(1))
        except ValueError:
            continue
        # use bracket balance to find the end of the nodes array
        depth, i, start = 0, m.end() - 1, m.end() - 1
        end = -1
        while i < len(page):
            c = page[i]
            if c == '[':
                depth += 1
            elif c == ']':
                depth -= 1
                if depth == 0:
                    end = i
                    break
            i += 1
        if end < 0:
            continue
        seg = page[start:end + 1]
        items = []
        for nm in re.finditer(
                r'"viewer_image"\s*:\s*\{[^}]*?"uri"\s*:\s*"([^"]+)"[^}]*?\}\s*,\s*"id"\s*:\s*"(\d+)"\s*,\s*"__isMedia"\s*:\s*"Photo"',
                seg):
            u = nm.group(1).replace('\\/', '/').replace('\\u0026', '&').replace('&amp;', '&')
            items.append((nm.group(2), u))
        tok = re.search(r'"mediaset_token"\s*:\s*"([^"]+)"', page[max(0, m.start() - 2000):m.start()])
        out.append((tok.group(1) if tok else "", total, items))
    return out


def fb_scoped_pairs(page):
    """From the WWW page take ONLY that post's photos (near story_attachment + og cover).
    Other posts (115KB away) + stickers are dropped. Returns [(big_url, orig_url)]."""
    full_by_id = {}
    for u in re.findall(r'https://scontent[^"\\\s]+?\.(?:jpg|png|webp)[^"\\\s]*', page):
        u = u.replace('\\/', '/').replace('&amp;', '&')
        m = re.search(r'(\d+_\d+_\d+_n)', u)
        if m and m.group(1) not in full_by_id:
            full_by_id[m.group(1)] = u
    marks = [m.start() for m in re.finditer('story_attachment', page)]
    scoped = []
    for m in re.finditer(r't39\.99422-6/(\d+_\d+_\d+_n)', page):
        pid = m.group(1)
        if pid in scoped:
            continue
        if marks and min(abs(m.start() - x) for x in marks) > 60000:
            continue
        scoped.append(pid)
    mo = re.search(r'property="og:image"[^>]*content="([^"]+)', page)
    if mo:
        mi = re.search(r'(\d+_\d+_\d+_n)', mo.group(1))
        if mi and mi.group(1) not in scoped:
            scoped.insert(0, mi.group(1))
    pairs = []
    for pid in scoped:
        u = full_by_id.get(pid)
        if not u:
            continue
        big = fb_big_variant(u)
        pairs.append((big, u) if big != u else (u, None))
    return pairs


def fb_unescape_url(url):
    """Turn an escaped FB JSON CDN url into a normal URL."""
    return (url.replace('\\/', '/')
            .replace('\\u0026', '&')
            .replace('\\u0025', '%')
            .replace('\\u003d', '=')
            .replace('&amp;', '&'))


def fb_parse_photo_page(html):
    """Full image url + the next photo id from the photo viewer page.
    Returns (image_url, next_id). The chain continues even when next_id is a video; nothing is saved."""
    # may be JSON-escaped inside a script block
    flat = html.replace('\\/', '/').replace('\\"', '"')
    url = ""
    for blob in (html, flat):
        um = re.search(r',"image":\{"uri":"([^"]+)"', blob)
        if not um:
            um = re.search(r'"viewer_image"\s*:\s*\{[^}]*?"uri"\s*:\s*"([^"]+)"', blob)
        if um:
            url = fb_unescape_url(um.group(1))
            break
    nxt = ""
    for blob in (html, flat):
        nm = re.search(r'"nextMediaAfterNodeId":\{"__typename":"Photo","id":"(\d+)"', blob)
        if not nm:
            nm = re.search(
                r'"nextMediaAfterNodeId":\{"__typename":"Video","id":"(\d+)"', blob)
        if nm:
            nxt = nm.group(1)
            break
    return url, nxt


def fb_walk_pcb(set_id, seed_ids, sess=None):
    """Every photo of a post collage (pcb).
    Facebook embeds only the first ~5 in the HTML and may even report count 5.
    When the chain (nextMediaAfterNodeId) loops back the set is done — it will not stop at the declared count."""
    if not set_id or not str(set_id).startswith("pcb."):
        return []
    seeds = [s for s in seed_ids if s and str(s).isdigit()]
    if not seeds:
        return []
    if sess is None:
        sess = new_scraper()
    hdr = {
        'Accept': 'text/html,application/xhtml+xml',
        'User-Agent': TERA_UA,
        'Referer': 'https://www.facebook.com/',
    }
    cap = 100
    out, seen, have = [], set(), set()
    photo_id = seeds[0]
    misses = 0
    while photo_id and len(out) < cap and misses < 6:
        if photo_id in seen:
            break
        seen.add(photo_id)
        html = ""
        for purl in (
            f"https://www.facebook.com/photo/?fbid={photo_id}&set={set_id}",
            f"https://www.facebook.com/photo.php?fbid={photo_id}&set={set_id}",
        ):
            try:
                r = sess.get(purl, headers=hdr, timeout=30)
            except Exception as e:
                print(f" FB photo {photo_id} fail: {str(e)[:80]}", flush=True)
                continue
            if r.status_code == 200 and len(r.text) > 2000 and "nextMedia" in r.text:
                html = r.text
                break
        if not html:
            misses += 1
            print(f" FB photo {photo_id} page unavailable", flush=True)
            photo_id = next((s for s in seeds if s not in seen), "")
            continue
        misses = 0
        url, nxt = fb_parse_photo_page(html)
        # emoji / sticker (t39.1997) is not a photo
        if url and "scontent" in url and "/t39.1997" not in url:
            m = re.search(r"(\d+_\d+_\d+_n)", url)
            key = m.group(1) if m else photo_id
            if key not in have:
                have.add(key)
                out.append((key, url))
        if not nxt or nxt in seen:
            break
        photo_id = nxt
        time.sleep(0.25)
    print(f" FB set walk {set_id}: {len(out)} photos", flush=True)
    return out


def fb_candidate_videos(page):
    """playable_url list (hd first)."""
    vids = []
    for pat in (r'"playable_url_quality_hd"\s*:\s*"([^"]+)"',
                r'"playable_url"\s*:\s*"([^"]+)"',
                r'"browser_native_hd_url"\s*:\s*"([^"]+)"'):
        for v in re.findall(pat, page):
            vids.append(v.replace('\\/', '/').replace('&amp;', '&'))
    seen, uniq = set(), []
    for v in vids:
        if v not in seen:
            seen.add(v)
            uniq.append(v)
    return uniq[:5]


def blocking_facebook_download(url, workdir, byte_cb=None):
    """FB share/post link -> video when there is one, else the photo set. Returns target_dir.
    Raises ValueError(PAGE_FAIL/LOGIN/NO_PHOTO)."""
    sess = get_scraper()
    # the render is session-sticky; a fresh session per attempt may give a different render
    union, declared, page, postid = {}, 0, "", ""
    set_id, seed_ids, page_sess = "", [], None
    targets = [url]
    m0 = re.search(r'/(\d+)/posts/(\d+)', url)
    if m0:
        targets.append(f"https://m.facebook.com/{m0.group(1)}/posts/{m0.group(2)}/")
    for attempt in range(6):
        u = targets[attempt % len(targets)]
        try:
            cur = new_scraper()
            r = cur.get(u, timeout=30)
        except Exception:
            time.sleep(2 * (attempt + 1))
            continue
        if r.status_code != 200 or len(r.text) < 5000:
            time.sleep(2 * (attempt + 1))
            continue
        if len(r.text) > len(page):
            page = r.text
            page_sess = cur
        if not postid:
            pm = re.search(r'/posts/(\d+)', r.url)
            if pm:
                postid = pm.group(1)
        try:
            blocks = fb_attachment_nodes(r.text)
        except Exception:
            blocks = []
        for tok, dec, items in blocks:
            if postid and postid not in tok and tok:
                continue  # skip another post's block (a block with no token is harmless)
            if dec > declared:
                declared = dec
            if not set_id and tok.startswith("pcb."):
                set_id = tok
            for fbid, uu in items:
                if str(fbid).isdigit() and fbid not in seed_ids:
                    seed_ids.append(fbid)
                m = re.search(r'(\d+_\d+_\d+_n)', uu)
                union.setdefault(m.group(1) if m else fbid, (uu, None))
        try:
            for big_u, orig_u in fb_scoped_pairs(r.text):
                m = re.search(r'(\d+_\d+_\d+_n)', orig_u or big_u)
                key = m.group(1) if m else big_u
                if key not in union:
                    union[key] = (big_u, orig_u)
        except Exception:
            pass
        print(f" FB nodes fetch {attempt + 1}: {len(union)}/{declared or '?'}", flush=True)
        # the rest of the photos are not in the HTML. Even with count 5 the set can be bigger — the walk finds them.
        if set_id and seed_ids:
            break
        time.sleep(2)
    if not set_id and postid:
        set_id = f"pcb.{postid}"
    # the declared count cannot be trusted: FB embeds only the first 5 and may report 5.
    # the chain stops at its own loop, so the rest of the post's photos still arrive.
    if set_id.startswith("pcb.") and seed_ids:
        walked = fb_walk_pcb(set_id, seed_ids, page_sess)
        if len(walked) > len(union):
            union = {key: (url, None) for key, url in walked}
            if len(union) > declared:
                declared = len(union)
            print(f" FB set filled: {len(union)}/{declared}", flush=True)
    if not page:
        raise ValueError("PAGE_FAIL")
    low = page.lower()
    if ('login' in low and 'password' in low and 'scontent' not in low
            and 'playable_url' not in low):
        raise ValueError("LOGIN")

    target_dir = os.path.join(workdir, "facebook")
    os.makedirs(target_dir, exist_ok=True)
    dl_headers = {'Referer': 'https://www.facebook.com/', 'Accept': '*/*'}
    done_all, total_known = [0], [0]

    def fetch(u, prefix, i):
        out = None
        try:
            d = sess.get(u, headers=dl_headers, timeout=(30, 120), stream=True)
            with d:
                if d.status_code != 200:
                    return None
                ctype = d.headers.get('Content-Type', '').lower().split(';')[0].strip()
                if 'text/html' in ctype:
                    return None
                ext = '.mp4' if prefix == 'video' else '.jpg'
                if 'png' in ctype:
                    ext = '.png'
                elif 'webp' in ctype:
                    ext = '.webp'
                elif 'mp4' in ctype or 'video' in ctype:
                    ext = '.mp4'
                out = os.path.join(target_dir, f"{i:03d}{ext}")
                wrote = 0
                with open(out, 'wb') as f:
                    for chunk in d.iter_content(chunk_size=1024 * 256):
                        if not chunk:
                            continue
                        if wrote + len(chunk) > 1900 * 1024 * 1024:
                            break
                        f.write(chunk)
                        wrote += len(chunk)
                        done_all[0] += len(chunk)
                        if byte_cb is not None:
                            try:
                                byte_cb(done_all[0], total_known[0])
                            except Exception:
                                pass
                if wrote < 20000:
                    try:
                        os.remove(out)
                        out = None
                    except OSError:
                        pass
                    return None
                return out
        except Exception:
            # drop partial files — no corrupt file ends up in the zip
            try:
                if out is not None and os.path.exists(out):
                    os.remove(out)
            except OSError:
                pass
            return None

    # Video only when there is no photo set. A single-photo post must not grab a stray video.
    if not union:
        for i, vu in enumerate(fb_candidate_videos(page), start=1):
            if fetch(vu, 'video', i):
                return target_dir, 1

    # 2. photo set: EXACT nodes union (viewer full-size) -> fallback scoped
    import hashlib
    seen_hash = set()
    pairs = [(b, o) for b, o in union.values()]
    print(f" FB nodes total: {len(pairs)}/{declared or '?'} photos", flush=True)
    if not pairs:
        pairs = fb_scoped_pairs(page)
        print(f" FB scoped fallback: {len(pairs)} photos", flush=True)
    if not pairs:
        # fallback: cover (og:image) only — do NOT scrape the whole page (other posts would leak in)
        m = re.search(r'property="og:image"[^>]*content="([^"]+)', page)
        if m:
            u = m.group(1).replace('&amp;', '&')
            big = fb_big_variant(u)
            pairs.append((big, u) if big != u else (u, None))
    n = 0
    for big_u, orig_u in pairs:
        n += 1
        out = fetch(big_u, 'img', n)
        if not out and orig_u:
            out = fetch(orig_u, 'img', n)
        if not out:
            continue
        try:
            with open(out, 'rb') as f:
                h = hashlib.sha256(f.read()).hexdigest()
        except OSError:
            continue
        if h in seen_hash:
            try:
                os.remove(out)
            except OSError:
                pass
            continue
        seen_hash.add(h)

    files = [p for p in Path(target_dir).rglob("*") if p.is_file()]
    if not files:
        raise ValueError("NO_PHOTO")
    print(f" FB final: {len(files)}/{declared or '?'} files", flush=True)
    return target_dir, declared


async def send_facebook(message, url: str):
    """FB link: video/photo all as direct documents (no zip)."""
    loop = asyncio.get_running_loop()
    status = await message.reply_text("Fetching Facebook post...")
    workdir = tempfile.mkdtemp(prefix="tgdl_")
    try:
        try:
            target, declared = await asyncio.to_thread(
                blocking_facebook_download, url, workdir,
                make_byte_progress_cb(status, loop, "Downloading...", 0),
            )
        except ValueError as e:
            code = str(e)
            await status.edit_text({
                "PAGE_FAIL": "Could not open the Facebook page. Check the link.",
                "LOGIN": "Facebook login wall. Send a public post link.",
                "NO_PHOTO": "No photo/video found in this post.",
            }.get(code, f"Error: {code[:200]}"))
            return
        files = sorted([p for p in Path(target).rglob("*") if p.is_file()])
        if not files:
            await status.edit_text("No files found.")
            return
        short_note = ""
        if declared and len(files) < declared:
            short_note = f" ({len(files)}/{declared} found — cookies.txt for full)"
        await status.edit_text(f"Sending {len(files)} files (original)...")
        chat = message.chat
        kinds, sent = [], 0
        for i, fp in enumerate(files, start=1):
            try:
                kinds.append(await send_one_file(chat, fp, fp.name))
                sent += 1
            except Exception as e:
                kinds.append('failed')
                print(f"FB send fail {fp.name}: {str(e)[:120]}", flush=True)
            if i % 20 == 0:
                try:
                    await status.edit_text(f"{i}/{len(files)} sent...")
                except Exception:
                    pass
        summary = f"doc:{kinds.count('doc')} photo:{kinds.count('photo')} failed:{kinds.count('failed')}"
        print(f"FB send kinds: {summary}", flush=True)
        await status.edit_text(f"Done! {sent}/{len(files)} files sent ({summary}){short_note}.")
    except Exception as e:
        try:
            await status.edit_text(f"Error: {str(e)[:300]}")
        except Exception:
            pass
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def is_instagram_url(url):
    return 'instagram.com' in url.lower()


def parse_ig_shortcode(url):
    m = re.search(r'instagram\.com/(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)', url)
    return m.group(1) if m else None


def ig_best_block_url(block):
    """Largest rendition from a candidates block (by width×height, not capped at s1080)."""
    pairs = re.findall(
        r'"width"\s*:\s*(\d+)\s*,\s*"height"\s*:\s*(\d+)\s*,\s*"url"\s*:\s*"([^"]+)"',
        block,
    )
    if not pairs:
        pairs2 = re.findall(
            r'"url"\s*:\s*"([^"]+)"\s*,\s*"width"\s*:\s*(\d+)\s*,\s*"height"\s*:\s*(\d+)',
            block,
        )
        pairs = [(w, h, u) for u, w, h in pairs2]
    if pairs:
        _w, _h, u = max(pairs, key=lambda t: int(t[0]) * int(t[1]))
        return u.replace('\\/', '/').replace('\\u0026', '&')
    urls = [u.replace('\\/', '/').replace('\\u0026', '&')
            for u in re.findall(r'"url"\s*:\s*"([^"]+)"', block)]
    if not urls:
        return None
    for pat in ('s2048', 'p2048', 's1440', 'p1440', 's1080x1080', 'p1080x1080',
                'p720x720', 's750x750', 's640x640'):
        for u in urls:
            if pat in u:
                return u
    return urls[0]


def blocking_instagram_download(url, workdir, byte_cb=None):
    """IG post: largest photo/carousel originals, or raw MP4 for video/reel.
    Returns (target_dir, is_video). Raises ValueError(PAGE_FAIL/LOGIN/NO_PHOTO)."""
    code = parse_ig_shortcode(url)
    if not code:
        raise ValueError("BAD_LINK")
    is_reel = bool(re.search(r'instagram\.com/(?:reel|reels|tv)/', url, re.I))
    sess = get_scraper()
    page = ""
    paths = (
        [f'https://www.instagram.com/reel/{code}/',
         f'https://www.instagram.com/p/{code}/']
        if is_reel else
        [f'https://www.instagram.com/p/{code}/',
         f'https://www.instagram.com/reel/{code}/']
    )
    for page_url in paths:
        try:
            r = sess.get(page_url, timeout=40)
        except Exception:
            continue
        if r.status_code == 200 and len(r.text) >= 50000:
            page = r.text
            break
    if not page:
        raise ValueError("PAGE_FAIL")

    target_dir = os.path.join(workdir, sanitize_folder_name(f"ig_{code}"))
    os.makedirs(target_dir, exist_ok=True)
    dl_headers = {'Referer': 'https://www.instagram.com/', 'Accept': '*/*'}
    done_all, total_known = [0], [0]

    def fetch(u, i, ext_hint='.jpg'):
        out = None
        try:
            d = sess.get(u, headers=dl_headers, timeout=(30, 120), stream=True)
            with d:
                if d.status_code != 200:
                    return None
                ctype = d.headers.get('Content-Type', '').lower().split(';')[0].strip()
                if 'text/html' in ctype:
                    return None
                ext = ext_hint
                if 'png' in ctype:
                    ext = '.png'
                elif 'webp' in ctype:
                    ext = '.webp'
                elif 'mp4' in ctype or 'video' in ctype:
                    ext = '.mp4'
                out = os.path.join(target_dir, f"{i:03d}{ext}")
                wrote = 0
                with open(out, 'wb') as f:
                    for chunk in d.iter_content(chunk_size=1024 * 256):
                        if not chunk:
                            continue
                        if wrote + len(chunk) > 1900 * 1024 * 1024:
                            break
                        f.write(chunk)
                        wrote += len(chunk)
                        done_all[0] += len(chunk)
                        if byte_cb is not None:
                            try:
                                byte_cb(done_all[0], total_known[0])
                            except Exception:
                                pass
                if wrote < 10240:
                    try:
                        os.remove(out)
                        out = None
                    except OSError:
                        pass
                    return None
                return out
        except Exception:
            # drop partial files — no corrupt file ends up in the zip
            try:
                if out is not None and os.path.exists(out):
                    os.remove(out)
            except OSError:
                pass
            return None

    vids = sorted(set(
        u.replace('\\/', '/').replace('\\u0026', '&')
        for u in re.findall(r'"video_url"\s*:\s*"([^"]+)"', page)
    ))
    # Video/reel first — candidates blocks are often just the poster JPEG.
    if is_reel or vids:
        for i, vu in enumerate(vids[:3], start=1):
            if fetch(vu, i, '.mp4'):
                return target_dir, True

    # Photo / carousel: largest candidate per block
    seen, wins = set(), []
    for b in re.findall(r'"candidates"\s*:\s*\[(.*?)\]', page):
        pick = ig_best_block_url(b)
        if pick and pick not in seen:
            seen.add(pick)
            wins.append(pick)
    if wins:
        import hashlib
        seen_hash = set()
        for i, u in enumerate(wins, start=1):
            out = fetch(u, i)
            if not out:
                continue
            try:
                with open(out, 'rb') as f:
                    h = hashlib.sha256(f.read()).hexdigest()
            except OSError:
                continue
            if h in seen_hash:
                try:
                    os.remove(out)
                except OSError:
                    pass
                continue
            seen_hash.add(h)
        files = [p for p in Path(target_dir).rglob("*") if p.is_file()]
        if files:
            return target_dir, False

    files = [p for p in Path(target_dir).rglob("*") if p.is_file()]
    if not files:
        raise ValueError("NO_PHOTO")
    return target_dir, False


async def send_instagram(message, url: str):
    """IG post: photo/carousel as direct documents, video direct, else a yt-dlp fallback."""
    loop = asyncio.get_running_loop()
    status = await message.reply_text("Fetching Instagram post...")
    workdir = tempfile.mkdtemp(prefix="tgdl_")
    try:
        try:
            target, is_video = await asyncio.to_thread(
                blocking_instagram_download, url, workdir,
                make_byte_progress_cb(status, loop, "Downloading...", 0),
            )
        except ValueError as e:
            code = str(e)
            if code == "BAD_LINK":
                await status.edit_text("Could not parse the link. Send an IG post/reel link.")
            elif code == "NO_PHOTO":
                # reels/login-wall: yt-dlp fallback
                await _safe_edit(status, "No photo — trying the video with yt-dlp...")
                await send_video(message, url)
            else:
                await status.edit_text("Could not open the Instagram page. Check the link.")
            return
        files = sorted([p for p in Path(target).rglob("*") if p.is_file()])
        if not files:
            await status.edit_text("No files found.")
            return
        await status.edit_text(f"Sending {len(files)} files (original)...")
        chat = message.chat
        kinds, sent = [], 0
        for i, fp in enumerate(files, start=1):
            try:
                kinds.append(await send_one_file(chat, fp, fp.name))
                sent += 1
            except Exception as e:
                kinds.append('failed')
                print(f"IG send fail {fp.name}: {str(e)[:120]}", flush=True)
            if i % 20 == 0:
                try:
                    await status.edit_text(f"{i}/{len(files)} sent...")
                except Exception:
                    pass
        summary = f"doc:{kinds.count('doc')} photo:{kinds.count('photo')} failed:{kinds.count('failed')}"
        print(f"IG send kinds: {summary}", flush=True)
        await status.edit_text(f"Done! {sent}/{len(files)} files sent ({summary}).")
    except Exception as e:
        try:
            await status.edit_text(f"Error: {str(e)[:300]}")
        except Exception:
            pass
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def direct_filename(url, resp):
    """Filename from Content-Disposition, else from the URL tail."""
    cd = resp.headers.get('Content-Disposition', '') if resp is not None else ''
    if cd:
        m = re.search(r"filename\*\s*=\s*UTF-8''([^;\s]+)", cd, re.I)
        if not m:
            m = re.search(r'filename\s*=\s*"([^"]+)"', cd, re.I)
        if m:
            fn = sanitize_file_name(unquote(m.group(1).strip()))
            if fn and fn != "image":
                return fn
    tail = unquote(url.rsplit('/', 1)[-1].split('?')[0].split('#')[0]).strip()
    tail = sanitize_file_name(tail)
    return tail if tail and tail != "image" and '.' in tail else ""


def blocking_direct_download(urls, workdir, byte_cb=None):
    """Download a list of direct file URLs. Webpages/oversize are skipped. Returns target_dir.
    Raises ValueError(NO_FILE) when nothing could be downloaded."""
    target_dir = os.path.join(workdir, "direct")
    os.makedirs(target_dir, exist_ok=True)
    sess = requests.Session()
    sess.headers.update({'User-Agent': TERA_UA})
    done_all, lock, total_known = [0], threading.Lock(), [0]
    saved = []

    def fetch_one(url):
        r = None  # avoid an unbound NameError in the finally block
        try:
            r = sess.get(url, stream=True, timeout=(30, 120), allow_redirects=True)
            ctype = r.headers.get('Content-Type', '').lower().split(';')[0].strip()
            disp = r.headers.get('Content-Disposition', '').lower()
            # always drop html; take text/plain only with an attachment header
            if 'text/html' in ctype or ('text/plain' in ctype and 'attachment' not in disp):
                return
            try:
                length = int(r.headers.get('Content-Length') or 0)
            except (TypeError, ValueError):
                length = 0
            if length > 2000 * 1024 * 1024:
                return  # 2GB+ single file skip (Telegram limit)
            name = direct_filename(url, r)
            chunks = []
            if not name:
                # inspect the first 256KB chunk for html (reuse the same iterator;
                # building a new one can be undefined behaviour on a urllib3 stream)
                it = r.iter_content(chunk_size=1024 * 256)
                chunks_iter = it
                first = next(it, None)
                if not first:
                    return
                if first.lstrip()[:15].lower().startswith((b'<html', b'<!doctype')):
                    return
                name = sanitize_file_name(f"file_{abs(hash(url)) % 100000}.bin")
                chunks = [first]
            else:
                chunks_iter = None
            out = os.path.join(target_dir, name)
            if os.path.exists(out):
                stem, dot, ext = name.rpartition('.')
                k = 1
                while os.path.exists(out):
                    out = os.path.join(target_dir, f"{stem}({k}){dot}{ext}" if dot else f"{name}({k})")
                    k += 1
            if length:
                with lock:
                    total_known[0] += length
            wrote = 0
            with open(out, 'wb') as f:
                for c in chunks:
                    f.write(c)
                    wrote += len(c)
                chunks_src = chunks_iter if chunks_iter is not None else r.iter_content(chunk_size=1024 * 256)
                for chunk in chunks_src:
                    if not chunk:
                        continue
                    if wrote + len(chunk) > 2000 * 1024 * 1024:
                        break
                    f.write(chunk)
                    wrote += len(chunk)
                    with lock:
                        done_all[0] += len(chunk)
                        cur = done_all[0]
                    if byte_cb is not None:
                        try:
                            byte_cb(cur, total_known[0])
                        except Exception:
                            pass
            if wrote < 1024:
                try:
                    os.remove(out)
                except OSError:
                    pass
                return
            saved.append(out)
        except Exception:
            # drop partial/failed files — no corrupt file ends up in the zip
            try:
                if 'out' in locals() and os.path.exists(out):
                    os.remove(out)
            except OSError:
                pass
            return
        finally:
            if r is not None:
                try:
                    r.close()
                except Exception:
                    pass

    with ThreadPoolExecutor(max_workers=4) as ex:
        list(ex.map(fetch_one, urls))

    if not saved:
        raise ValueError("NO_FILE")
    return target_dir


async def send_direct(message, urls):
    """Any direct file link: 1 file as a document, several zipped."""
    loop = asyncio.get_running_loop()
    status = await message.reply_text("Checking link...")
    workdir = tempfile.mkdtemp(prefix="tgdl_")
    try:
        target = await asyncio.to_thread(
            blocking_direct_download, urls, workdir,
            make_byte_progress_cb(status, loop, "Downloading...", 0),
        )
        files = sorted([p for p in Path(target).rglob("*") if p.is_file()])
        if len(files) == 1:
            fp = files[0]
            size_mb = os.path.getsize(fp) / 1048576
            if size_mb > 2000:
                await status.edit_text(f"File too big ({size_mb:.0f}MB) — Telegram max 2GB.")
                return
            await status.edit_text(f"Uploading {fp.name} ({size_mb:.1f}MB)...")
            k = await send_one_file(message.chat, fp, fp.name)
            print(f"Direct send kind: {k} ({fp.name})", flush=True)
            await status.edit_text(f"Done! {fp.name} ({size_mb:.1f}MB).")
            return
        total = 0
        for p in files:
            try:
                total += os.path.getsize(p)
            except OSError:
                pass
        await zip_and_send(status, message.chat, target, total)
    except ValueError as e:
        if str(e) == "NO_FILE":
            await status.edit_text("No direct file found. If it is a webpage, send a link from a supported site.")
        else:
            await status.edit_text(f"Error: {str(e)[:200]}")
    except Exception as e:
        try:
            await status.edit_text(f"Error: {str(e)[:300]}")
        except Exception:
            pass
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


BOT_COMMANDS = [
    BotCommand("start", "Start the bot"),
    BotCommand("ping", "Check latency"),
    BotCommand("help", "How to use"),
]


async def post_init(app):
    """Register the command menu with Telegram at startup."""
    try:
        await app.bot.set_my_commands(BOT_COMMANDS)
    except Exception as e:
        print(f"set_my_commands fail: {e}")


def clean_stale_workdirs():
    """Delete leftover tgdl_* dirs from a previous crash at startup."""
    try:
        tmp = tempfile.gettempdir()
        for name in os.listdir(tmp):
            if name.startswith("tgdl_"):
                shutil.rmtree(os.path.join(tmp, name), ignore_errors=True)
    except OSError:
        pass


def wait_for_local_api():
    """Docker's local Bot API server (botapi) takes 1-2 min to become ready.
    When it is not ready, run_polling's get_me fails and the container enters a
    restart loop — so wait until the server answers (any HTTP reply = ready)."""
    if not API_BASE_URL:
        return
    print(f"Waiting for local Bot API ({API_BASE_URL})...", flush=True)
    deadline = time.time() + 300  # max 5 min
    while time.time() < deadline:
        try:
            requests.get(API_BASE_URL, timeout=5)
            print(" Local Bot API ready.", flush=True)
            return
        except Exception:
            time.sleep(2)
    print(" Local Bot API not ready — trying anyway...", flush=True)


def main():
    if not BOT_TOKEN:
        raise SystemExit("Set BOT_TOKEN in .env. (see .env.example)")
    clean_stale_workdirs()
    wait_for_local_api()
    builder = ApplicationBuilder().token(BOT_TOKEN)
    # maximum timeouts for up to 2GB files — no "Timed out" even on a slow VPS upload.
    builder = builder.connect_timeout(120).read_timeout(3600).write_timeout(7200).pool_timeout(120)
    builder = builder.post_init(post_init)
    if API_BASE_URL:
        builder = builder.base_url(API_BASE_URL)
    if API_BASE_FILE_URL:
        builder = builder.base_file_url(API_BASE_FILE_URL)
    app = builder.build()
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("ping", ping_cmd))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CallbackQueryHandler(on_quality_choice, pattern=r"^q:"))
    app.add_handler(MessageHandler(filters.Document.ALL, torrent_doc_listener))
    app.add_handler(MessageHandler(
        (filters.TEXT | filters.CAPTION) & ~filters.COMMAND, url_listener))
    ids_txt = ",".join(sorted(ALLOWED_ID_SET)) if ALLOWED_ID_SET else "everyone"
    if shutil.which("aria2c"):
        aria_ok = "system"
    elif os.path.isfile(_aria2_local_path()) and os.access(_aria2_local_path(), os.X_OK):
        aria_ok = "bundled"
    else:
        aria_ok = "auto (first torrent)"
    print(f"Bot running... (MAX_ZIP_MB={MAX_ZIP_MB}, JOBS={MAX_CONCURRENT_JOBS}, "
          f"ALLOWED_IDS={ids_txt}, aria2c={aria_ok})", flush=True)
    app.run_polling()


if __name__ == "__main__":
    main()
