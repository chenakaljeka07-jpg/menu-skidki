#!/usr/bin/env python3
"""Собирает продуктовые акции магазина из листовки и сохраняет в data/discounts.json.

Использование: python scripts/fetch_discounts.py Lidl|Kaufland|Billa
Нужна переменная окружения GEMINI_API_KEY (бесплатный ключ из Google AI Studio).
"""
import base64
import datetime as dt
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from PIL import Image

MODELS = [m for m in [os.environ.get("GEMINI_MODEL"), "gemini-3.5-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"] if m]
API = "https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent"
OUT = os.path.join(os.path.dirname(__file__), "..", "data", "discounts.json")
START = time.time()
DEADLINE = 18 * 60  # секунд на весь запуск
HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36",
    "Accept-Language": "sk-SK,sk;q=0.9",
}
HUBS = {
    "Lidl": "https://www.letakomat.sk/lidl/",
    "Kaufland": "https://www.letakomat.sk/kaufland/",
    "Billa": "https://www.billa.sk/letaky-a-akcie/letaky",
}
SKIP_WORDS = ("hracky", "kralovstvo", "nabytok", "spotrebny", "magazin", "parkside", "textil", "katalog")
MAX_IMAGES = 80
BATCH = 30  # меньше запросов: у бесплатного тарифа маленький дневной лимит

PROMPT = """Toto je časť letáku obchodu {store}. Vypíš VŠETKY akciové POTRAVINY a NÁPOJE (nie drogériu, oblečenie, náradie, elektroniku).
Vráť IBA JSON pole objektov bez ďalšieho textu:
[{{"name":"názov produktu","qty":"balenie/váha alebo null","price":akciová cena v eurách ako číslo,"old_price":pôvodná cena ako číslo alebo null,"note":"napr. s kartou/Lidl Plus/max kusov alebo null"}}]
Ak na obrázkoch nie sú žiadne potraviny, vráť []. Ceny prepíš presne, nič si nevymýšľaj."""


def log(*a):
    print(*a, file=sys.stderr)


def get(url, **kw):
    r = requests.get(url, headers=HEADERS, timeout=60, **kw)
    r.raise_for_status()
    return r


def parse_json_array(text):
    a, b = text.find("["), text.rfind("]")
    if a < 0 or b < a:
        return []
    try:
        data = json.loads(text[a:b + 1])
    except json.JSONDecodeError:
        return []
    return [x for x in data if isinstance(x, dict) and x.get("name") and x.get("price") is not None]


def ask(client, store, parts):
    if time.time() - START > DEADLINE:
        raise SystemExit("Слишком долго, останавливаюсь, старые данные не трогаю")
    key = os.environ["GEMINI_API_KEY"]
    body = {
        "contents": [{"parts": parts + [{"text": PROMPT.format(store=store)}]}],
        "generationConfig": {"temperature": 0, "responseMimeType": "application/json"},
    }
    last = None
    for model in MODELS:
        for attempt in range(4):
            try:
                r = requests.post(API.format(m=model), headers={"x-goog-api-key": key}, json=body, timeout=150)
            except requests.exceptions.RequestException as e:
                last = f"{model}: {type(e).__name__}"
                log(last)
                if attempt < 2:
                    time.sleep(20)
                    continue
                break
            if r.status_code == 200:
                try:
                    text = "".join(p.get("text", "") for p in r.json()["candidates"][0]["content"]["parts"])
                except (KeyError, IndexError):
                    log(f"{model}: пустой ответ {r.text[:200]}")
                    return []
                time.sleep(15)  # не упираемся в лимит запросов в минуту
                return parse_json_array(text)
            last = f"{model}: {r.status_code} {r.text[:300]}"
            log(last)
            body_text = r.text
            per_minute = r.status_code == 429 and "PerMinute" in body_text and "PerDay" not in body_text
            overloaded = r.status_code in (500, 502, 503, 504)
            if r.status_code == 429 and not per_minute:
                log(f"{model}: дневной лимит исчерпан, пробую другую модель")
                break
            if (per_minute or overloaded) and attempt < 2 and time.time() - START < DEADLINE:
                time.sleep(65 if per_minute else 30 * (attempt + 1))
                continue
            break
    raise SystemExit("Gemini недоступен: " + str(last))


def find_validity(text):
    m = re.search(r"od\s+(\d{1,2})\.\s*(\d{1,2})\.\s*(?:(\d{4}))?\s*do\s+(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})", text)
    if m:
        d1, m1, y1, d2, m2, y2 = m.groups()
        y1 = y1 or y2
        try:
            return (dt.date(int(y1), int(m1), int(d1)).isoformat(), dt.date(int(y2), int(m2), int(d2)).isoformat())
        except ValueError:
            pass
    m = re.findall(r"(\d{1,2})\.(\d{1,2})\.(20\d\d)", text)
    if len(m) >= 2:
        try:
            f = [dt.date(int(y), int(mo), int(d)) for d, mo, y in m[:2]]
            return (min(f).isoformat(), max(f).isoformat())
        except ValueError:
            pass
    return (None, None)


# ---------- Billa: PDF с текстом ----------
def billa(client):
    page = get(HUBS["Billa"]).text
    valid = find_validity(BeautifulSoup(page, "html.parser").get_text(" "))
    links = re.findall(r"https://view\.publitas\.com/[^\s\"'<>]+?\.pdf[^\s\"'<>]*", page)
    if not links:
        raise SystemExit("Billa: не нашёл ссылку на PDF на странице листовок")
    pdf = get(links[0].replace("&amp;", "&")).content
    with tempfile.NamedTemporaryFile(suffix=".pdf") as f:
        f.write(pdf)
        f.flush()
        text = subprocess.run(["pdftotext", "-layout", f.name, "-"], capture_output=True, text=True, check=True).stdout
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    log(f"Billa: PDF {len(pdf)//1024} КБ, текста после очистки {len(text)} символов")
    if len(text) < 2000:
        raise SystemExit("Billa: в PDF почти нет текста, нужен другой способ")
    items = []
    for i in range(0, len(text), 30000):
        items += ask(client, "Billa", [{"text": text[i:i + 30000]}])
    return valid, items


# ---------- Lidl / Kaufland: картинки листовки через letakomat ----------
def pick_leaflets(store, hub_html):
    today = dt.date.today()
    cands = []
    for a in BeautifulSoup(hub_html, "html.parser").find_all("a", href=True):
        h = a["href"]
        m = re.search(rf"/{store.lower()}/([a-z0-9\-]+)-(\d{{2}})-(\d{{2}})-(\d{{4}})-(\d+)/?$", h)
        if not m or any(w in m.group(1) for w in SKIP_WORDS):
            continue
        d = dt.date(int(m.group(4)), int(m.group(3)), int(m.group(2)))
        if d <= today:
            cands.append((d, urljoin(HUBS[store], h)))
    if not cands:
        return []
    newest = max(c[0] for c in cands)
    out = []
    for d, u in sorted(set(cands), reverse=True):
        if (newest - d).days <= 4 and u not in out:
            out.append(u)
    generic = [u for u in out if f"/{store.lower()}-letak" in u]
    out = generic + [u for u in out if u not in generic]
    return out[:1] if store == "Kaufland" else out[:2]


def cdn_pages(html, soup):
    """Страницы листовки на letakomat подгружаются скриптом; берём адрес обложки (og:image)
    и подставляем номера страниц: .../sk/data/1/<id>/<n>.jpg"""
    meta = soup.find("meta", attrs={"property": "og:image"})
    cover = meta.get("content") if meta else None
    m = re.match(r"^(.*/)(\d+)\.(jpg|jpeg|webp|png)(\?.*)?$", cover or "")
    if not m:
        log("  og:image не найден или другой формат:", cover)
        return []
    base, ext = m.group(1), m.group(3)
    nums = [int(x) for x in re.findall(r"strana\s+(\d+)", html)]
    count = max(nums) if nums else 40
    host = re.match(r"^(https?://[^/]+)/", base).group(1)
    tail = re.search(r"(sk/data/.*)$", base)
    bases = [base, re.sub(r"/thumbor/.*?/(?=sk/data/)", "/", base)]
    if tail:
        bases.append(f"{host}/thumbor/unsafe/0x0/filters:quality(80)/{tail.group(1)}")
    for b in dict.fromkeys(bases):
        try:
            r = requests.get(f"{b}1.{ext}", headers=HEADERS, timeout=30)
            log(f"  проверка {b}1.{ext}: {r.status_code} {r.headers.get('content-type')}")
            if r.status_code == 200 and r.headers.get("content-type", "").startswith("image"):
                log(f"  страниц в листовке: {count}, база: {b}")
                return [f"{b}{n}.{ext}" for n in range(0, min(count, MAX_IMAGES))]
        except requests.RequestException as e:
            log("  ошибка проверки", b, e)
    return []


def leaflet_images(url):
    html = get(url).text
    soup = BeautifulSoup(html, "html.parser")
    urls = []
    for img in soup.find_all("img"):
        for attr in ("data-src", "data-lazy-src", "data-original", "src"):
            v = img.get(attr)
            if v and not v.startswith("data:"):
                urls.append(urljoin(url, v))
                break
        ss = img.get("srcset")
        if ss:
            urls.append(urljoin(url, ss.split(",")[-1].strip().split(" ")[0]))
    cdn = cdn_pages(html, soup)
    if cdn:
        return html, cdn
    seen, res = set(), []
    for u in urls:
        if u in seen or re.search(r"logo|icon|avatar|sprite|banner|\.svg", u, re.I):
            continue
        seen.add(u)
        res.append(u)
    return html, res


def to_block(data):
    im = Image.open(io.BytesIO(data)).convert("RGB")
    if min(im.size) < 400:
        return None
    im.thumbnail((1600, 1600))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=85)
    return {"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(buf.getvalue()).decode()}}


def image_store(client, store):
    hub = get(HUBS[store]).text
    leaflets = pick_leaflets(store, hub)
    log(f"{store}: листовки: {leaflets}")
    if not leaflets:
        raise SystemExit(f"{store}: не нашёл актуальную листовку на {HUBS[store]}")
    items, valid = [], (None, None)
    for lurl in leaflets:
        html, imgs = leaflet_images(lurl)
        if valid == (None, None):
            valid = find_validity(BeautifulSoup(html, "html.parser").get_text(" "))
        log(f"  {lurl}: найдено картинок {len(imgs)}")
        blocks = []
        for u in imgs:
            if len(blocks) >= MAX_IMAGES:
                break
            try:
                b = to_block(get(u).content)
            except Exception as e:  # noqa
                log("  пропуск", u, e)
                continue
            if b:
                blocks.append(b)
        log(f"  в работу взято {len(blocks)} картинок")
        for i in range(0, len(blocks), BATCH):
            items += ask(client, store, blocks[i:i + BATCH])
    return valid, items


def dedupe(items):
    seen, out = set(), []
    for x in items:
        k = (str(x.get("name", "")).lower().strip(), x.get("price"))
        if k not in seen:
            seen.add(k)
            out.append(x)
    return out


def main():
    store = sys.argv[1] if len(sys.argv) > 1 else ""
    if store not in HUBS:
        raise SystemExit("Используй: fetch_discounts.py Lidl|Kaufland|Billa")
    client = None
    valid, items = billa(client) if store == "Billa" else image_store(client, store)
    items = dedupe(items)
    log(f"{store}: акций найдено {len(items)}")
    if len(items) < 10:
        raise SystemExit(f"{store}: подозрительно мало акций ({len(items)}), старые данные не трогаю")
    path = os.path.abspath(OUT)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    data = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    data.setdefault("stores", {})[store] = {
        "valid_from": valid[0], "valid_to": valid[1],
        "fetched": dt.datetime.utcnow().isoformat(timespec="seconds") + "Z",
        "items": items,
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
