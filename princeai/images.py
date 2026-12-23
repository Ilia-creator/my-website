"""Поиск картинок для PrinceAI в Wikimedia Commons (бесплатно, без ключа, свободные лицензии).

Картинки скачиваются только с серверов Wikimedia, проверяются и пересохраняются в JPEG —
так сайт никогда не ходит по чужим адресам и не хранит присланные кем-то файлы как есть.
"""
import html
import io
import logging
import re
import time
from urllib.parse import urlsplit

import requests
from PIL import Image, UnidentifiedImageError

logger = logging.getLogger(__name__)

API_URL = 'https://commons.wikimedia.org/w/api.php'
# Wikimedia просит подписывать запросы понятным User-Agent
USER_AGENT = 'PrinceAI/1.0 (https://shubnikov.me; AI chat for school projects)'
TIMEOUT = 15
MAX_DOWNLOAD = 8 * 1024 * 1024   # больше 8 МБ не качаем
MAX_SIDE = 1600                  # в презентацию кладём картинку не больше 1600 px
THUMB_WIDTH = 1280
CACHE_SECONDS = 60 * 60
IMAGE_TYPES = {'image/jpeg', 'image/png', 'image/webp'}

# Слова, по которым не ищем и которые отбрасываем в названиях (сайтом пользуются и дети)
BLOCKED_WORDS = {
    'nude', 'nudes', 'nudity', 'naked', 'sex', 'sexual', 'porn', 'pornography', 'erotic', 'erotica',
    'penis', 'vagina', 'genitals', 'genitalia', 'topless', 'nsfw', 'fetish', 'bdsm', 'masturbation',
    'gore', 'corpse', 'beheading',
}
EXCLUDE = ' '.join(f'-{w}' for w in ('nude', 'nudity', 'naked', 'sex', 'porn', 'erotic', 'genitalia'))

_cache = {}  # запрос -> (время, результаты)


class ImageError(Exception):
    pass


def _words(text):
    return set(re.findall(r'[a-zа-яё]+', str(text).lower()))


def is_safe(*texts):
    return not any(_words(t) & BLOCKED_WORDS for t in texts)


def _plain(value, limit=120):
    # В метаданных Commons бывает HTML (ссылки на автора) — оставляем только текст
    text = html.unescape(re.sub(r'<[^>]+>', '', str(value or '')))
    return ' '.join(text.split())[:limit]


def search(query, count=6):
    """Ищет картинки. Возвращает список словарей (title, thumb, page, author, license, credit)."""
    query = ' '.join(str(query or '').split())[:100]
    if not query or not is_safe(query):
        return []
    key = (query.lower(), count)
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
        return hit[1]

    try:
        response = requests.get(API_URL, params={
            'action': 'query', 'format': 'json', 'generator': 'search',
            'gsrsearch': f'{query} filetype:bitmap {EXCLUDE}', 'gsrnamespace': 6, 'gsrlimit': count * 2,
            'prop': 'imageinfo', 'iiprop': 'url|extmetadata|size|mime', 'iiurlwidth': THUMB_WIDTH,
        }, headers={'User-Agent': USER_AGENT}, timeout=TIMEOUT)
        pages = (response.json().get('query') or {}).get('pages') or {}
    except (requests.RequestException, ValueError) as e:
        logger.warning('Wikimedia search failed: %s', e)
        raise ImageError('the image search did not respond') from e

    results = []
    for page in sorted(pages.values(), key=lambda p: p.get('index', 0)):
        info = (page.get('imageinfo') or [{}])[0]
        meta = info.get('extmetadata') or {}
        get = lambda k: (meta.get(k) or {}).get('value', '')  # noqa: E731
        title = _plain(page.get('title', '').removeprefix('File:').rsplit('.', 1)[0])
        thumb = info.get('thumburl') or ''
        if info.get('mime') not in IMAGE_TYPES or not allowed_url(thumb):
            continue
        if not is_safe(title, get('ImageDescription'), get('Categories')):
            continue
        author = _plain(get('Artist'), 80) or 'Unknown author'
        license_name = _plain(get('LicenseShortName'), 40) or 'see source'
        results.append({
            'title': title,
            'thumb': thumb,
            'page': info.get('descriptionurl') or '',
            'author': author,
            'license': license_name,
            'credit': f'{title} — {author}, {license_name} (Wikimedia Commons)',
        })
        if len(results) >= count:
            break

    if len(_cache) > 300:
        _cache.clear()
    _cache[key] = (time.monotonic(), results)
    return results


def allowed_url(url):
    # Скачиваем только по https с серверов Wikimedia — никаких других адресов
    parts = urlsplit(url or '')
    return parts.scheme == 'https' and (parts.hostname or '').endswith('.wikimedia.org')


def download(url):
    """Скачивает картинку и пересохраняет её в JPEG. Возвращает (байты, ширина, высота)."""
    if not allowed_url(url):
        raise ImageError('this address is not allowed')
    try:
        with requests.get(url, headers={'User-Agent': USER_AGENT}, timeout=TIMEOUT, stream=True,
                          allow_redirects=False) as response:
            response.raise_for_status()
            data = b''
            for chunk in response.iter_content(64 * 1024):
                data += chunk
                if len(data) > MAX_DOWNLOAD:
                    raise ImageError('the image is too large')
    except requests.RequestException as e:
        raise ImageError('the image could not be downloaded') from e

    try:
        with Image.open(io.BytesIO(data)) as img:
            if img.width * img.height > 50_000_000:  # защита от "бомбы" из огромного изображения
                raise ImageError('the image is too large')
            img = img.convert('RGB')
            img.thumbnail((MAX_SIDE, MAX_SIDE))
            out = io.BytesIO()
            img.save(out, 'JPEG', quality=85, optimize=True)
            return out.getvalue(), img.width, img.height
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as e:
        raise ImageError('the file is not a valid image') from e


def find_image(query):
    """Первая подходящая картинка по запросу: (данные из search(), байты JPEG, ширина, высота) или None."""
    try:
        results = search(query, count=3)
    except ImageError:
        return None
    for result in results:
        try:
            data, width, height = download(result['thumb'])
        except ImageError as e:
            logger.info('Skipping image %s: %s', result['thumb'], e)
            continue
        return result, data, width, height
    return None
