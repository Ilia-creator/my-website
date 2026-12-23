"""PrinceAI через сервисы с API как у OpenAI Chat Completions: OpenRouter, Groq и локальные
серверы на этом компьютере (LM Studio, Ollama).

Сообщения с ролями system / user / assistant / tool, функции (tools) и потоковый
ответ (SSE) у них одинаковые. Отличаются мелочи — они описаны в PROVIDERS.
Ключ, модель и сервис задаются в Django admin → PrinceAI settings.
"""
import base64
import binascii
import datetime
import json
import logging
import re
import time

import requests

logger = logging.getLogger(__name__)

SITE_URL = 'https://shubnikov.me'   # OpenRouter просит указывать сайт и название приложения
APP_NAME = 'PrinceAI'
TIMEOUT = (10, 300)                 # подключение / ожидание ответа (думающие модели отвечают долго)
MAX_TOKENS = 8192
KEY_CACHE_SECONDS = 60
# Пока модель молча думает (мысли в чат не идут), раз в 15 секунд шлём пустое событие «ping»:
# иначе nginx (proxy_read_timeout, по умолчанию 60 с) решит, что сайт завис, и оборвёт ответ
PING_SECONDS = 15

PROVIDERS = {
    'openrouter': {
        'name': 'OpenRouter',
        'base_url': 'https://openrouter.ai/api/v1',
        # думает, но мысли в чат не присылает
        'reasoning': lambda effort: {'reasoning': {'effort': effort, 'exclude': True}},
    },
    'groq': {
        'name': 'Groq',
        'base_url': 'https://api.groq.com/openai/v1',
        'reasoning': lambda effort: {'reasoning_effort': effort, 'include_reasoning': False},
    },
    'nvidia': {
        'name': 'NVIDIA',
        'base_url': 'https://integrate.api.nvidia.com/v1',
        # Nemotron думает только в режиме Thinking; мысли приходят отдельно (reasoning_content) и в чат не попадают
        'reasoning': lambda effort: {'chat_template_kwargs': {'enable_thinking': effort == 'high'}},
    },
    'local': {
        'name': 'Local AI',
        'base_url': 'http://127.0.0.1:1234/v1',   # LM Studio; у Ollama — http://127.0.0.1:11434/v1
        'reasoning': None,
    },
}
# Обычный http (без шифрования) разрешён только для сервера на этом же компьютере
LOCAL_HOSTS = {'localhost', '127.0.0.1', '::1', 'host.docker.internal'}
DEFAULT_BASE_URLS = {p['base_url'] for p in PROVIDERS.values()}

_key_cache = {}  # (адрес, ключ) -> (время, данные)


class ApiError(Exception):
    def __init__(self, status, message, reset_at=None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.reset_at = reset_at  # когда снова можно (для 429), datetime или None


def _complete(url):
    """'https://openrouter.ai' -> 'https://openrouter.ai/api/v1' (и так же для Groq)."""
    url = (url or '').strip().rstrip('/')
    if url.endswith('openrouter.ai'):
        url += '/api/v1'
    elif url.endswith('api.groq.com'):
        url += '/openai/v1'
    return url


def is_default_url(url):
    """Это стандартный адрес одного из сервисов? Такой храним пустым, чтобы смена сервиса меняла и адрес."""
    return _complete(url) in DEFAULT_BASE_URLS


def base_url_for(provider, url):
    """Адрес API: свой, если админ его вписал, иначе стандартный адрес выбранного сервиса."""
    url = _complete(url)
    if not url or url in DEFAULT_BASE_URLS:
        return PROVIDERS[provider]['base_url']
    return url


def _headers(key):
    headers = {'HTTP-Referer': SITE_URL, 'X-Title': APP_NAME, 'Content-Type': 'application/json'}
    if key:
        headers['Authorization'] = f'Bearer {key}'
    return headers


def _seconds(text):
    """'1m26.4s' / '3.03s' / '120' -> секунды."""
    text = str(text or '').strip()
    if re.fullmatch(r'\d+(\.\d+)?', text):
        return float(text)
    total = 0.0
    for value, unit in re.findall(r'(\d+(?:\.\d+)?)(ms|h|m|s)', text):
        total += float(value) * {'h': 3600, 'm': 60, 's': 1, 'ms': 0.001}[unit]
    return total or None


def _error_from(response):
    try:
        body = response.json()
    except ValueError:
        body = None
    error = body.get('error') if isinstance(body, dict) else None
    if isinstance(error, dict):
        error = error.get('message')
    message = error or response.reason or f'HTTP {response.status_code}'  # у Ollama error — просто строка
    reset_at = None
    reset = response.headers.get('X-RateLimit-Reset')  # OpenRouter: миллисекунды с 1970 года
    if reset and str(reset).isdigit():
        reset_at = datetime.datetime.fromtimestamp(int(reset) / 1000, tz=datetime.timezone.utc)
    elif seconds := _seconds(response.headers.get('retry-after')):  # Groq: через сколько секунд
        reset_at = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=seconds)
    return ApiError(response.status_code, str(message), reset_at)


def _data_from(response, kind, name):
    """Поле data из ответа 200. Чужой сервер может прислать HTML или что угодно — это тоже ApiError."""
    try:
        body = response.json()
    except ValueError:
        body = None
    data = (body.get('data') or kind()) if isinstance(body, dict) else None
    if not isinstance(data, kind):
        raise ApiError(502, f'{name} sent an unexpected answer — check the base URL')
    return data


def limits_from_headers(headers):
    """Groq сообщает дневной лимит запросов в заголовках каждого ответа."""
    limit, remaining = headers.get('x-ratelimit-limit-requests'), headers.get('x-ratelimit-remaining-requests')
    if str(limit).isdigit() and str(remaining).isdigit():
        return {'limit': int(limit), 'remaining': int(remaining)}
    return None


# ---------- История чата -> сообщения ----------

def to_messages(system_prompt, messages, max_history, max_images):
    """Сообщения из браузера -> формат OpenAI (картинки — только у пользователя)."""
    result = []
    for m in messages[-max_history:]:
        if not isinstance(m, dict) or m.get('role') not in ('user', 'model'):
            continue
        role = 'user' if m['role'] == 'user' else 'assistant'
        parts = []
        if role == 'user':
            for src in (m.get('images') or [])[:max_images]:
                header, _, b64 = str(src).partition(',')
                mime = header.removeprefix('data:').split(';')[0]
                if not mime.startswith('image/'):
                    continue
                try:
                    base64.b64decode(b64, validate=True)
                except (binascii.Error, ValueError):
                    continue
                parts.append({'type': 'image_url', 'image_url': {'url': f'data:{mime};base64,{b64}'}})
        if isinstance(m.get('text'), str) and m['text']:
            parts.append({'type': 'text', 'text': m['text']})
        if not parts:
            continue
        if result and result[-1]['role'] == role:
            # два сообщения подряд от одного автора (например, ответ остановили) — склеиваем
            result[-1]['content'] += parts
        else:
            result.append({'role': role, 'content': parts})
    while result and result[0]['role'] != 'user':  # история должна начинаться с пользователя
        result.pop(0)
    if not result:
        return []
    for item in result:
        # Без картинок отправляем обычный текст — так понимают все модели
        if not any(p['type'] == 'image_url' for p in item['content']):
            item['content'] = '\n\n'.join(p['text'] for p in item['content'])
    return [{'role': 'system', 'content': system_prompt}] + result


def without_images(messages):
    """Для моделей, которые не видят картинок: оставляем текст и пометку о картинке."""
    result = []
    for m in messages:
        if isinstance(m.get('content'), list):
            count = sum(p['type'] == 'image_url' for p in m['content'])
            text = '\n\n'.join(p['text'] for p in m['content'] if p['type'] == 'text')
            note = (f'[The user attached {count} picture(s), but this AI model cannot see pictures. '
                    'Tell the user that briefly.]')
            m = {**m, 'content': f'{text}\n\n{note}'.strip()}
        result.append(m)
    return result


def to_tools(functions):
    """Наши описания функций (как для Gemini) -> формат OpenAI tools."""
    return [{'type': 'function', 'function': {
        'name': f['name'],
        'description': f.get('description', ''),
        'parameters': f.get('parameters_json_schema') or {'type': 'object', 'properties': {}},
    }} for f in functions]


# ---------- Потоковый ответ ----------

def _open_stream(url, key, body):
    """Отправляет запрос. Если модель чего-то не умеет (ответ 400), повторяет попроще."""
    has_images = any(isinstance(m.get('content'), list) for m in body['messages'])
    reasoning_keys = [k for k in ('reasoning', 'reasoning_effort', 'include_reasoning', 'chat_template_kwargs',
                                  'stream_options') if k in body]
    attempts = [body]
    if reasoning_keys:  # модель не умеет «думать» (или не знает дополнительных настроек)
        attempts.append({k: v for k, v in attempts[-1].items() if k not in reasoning_keys})
    if has_images:      # модель не видит картинок
        attempts.append({**attempts[-1], 'messages': without_images(body['messages'])})
    for number, attempt in enumerate(attempts):
        try:
            response = requests.post(url, headers=_headers(key), json=attempt, stream=True, timeout=TIMEOUT)
        except requests.RequestException as e:
            raise ApiError(0, f'could not reach the AI service ({e.__class__.__name__})') from e
        if response.status_code == 200:
            return response
        error = _error_from(response)
        response.close()
        if error.status != 400 or number == len(attempts) - 1:
            raise error
        logger.info('AI service refused a request (%s), retrying a simpler one', error.message)
    raise ApiError(500, 'no response')


def _lines(response):
    """Строки потока. Обрыв связи посреди ответа превращаем в понятную ошибку, а не в падение."""
    try:
        yield from response.iter_lines(decode_unicode=True)
    except requests.RequestException as e:
        raise ApiError(0, f'the connection to the AI service broke ({e.__class__.__name__})') from e


def stream_chat(provider, base_url, key, model, messages, tools=None, tool_choice='auto', effort=None):
    """Отдаёт по кусочкам: ('text', str), ('tool_calls', [...]), ('usage', токены), ('limits', {...}),
    ('ping', None) — модель ещё думает."""
    body = {'model': model, 'messages': messages, 'stream': True, 'max_tokens': MAX_TOKENS}
    if provider in ('groq', 'nvidia'):
        body['stream_options'] = {'include_usage': True}  # число токенов в конце ответа
    if tools:
        body['tools'] = tools
        body['tool_choice'] = tool_choice
    if effort and PROVIDERS[provider]['reasoning']:
        body.update(PROVIDERS[provider]['reasoning'](effort))

    response = _open_stream(f'{base_url_for(provider, base_url)}/chat/completions', key, body)
    # Groq не указывает кодировку потока, и requests по умолчанию читал бы его как Latin-1
    response.encoding = 'utf-8'
    with response:
        if limits := limits_from_headers(response.headers):
            yield 'limits', limits
        calls = {}  # номер вызова -> {'id', 'name', 'arguments'}
        last_sent = time.monotonic()
        for line in _lines(response):
            if time.monotonic() - last_sent >= PING_SECONDS:
                yield 'ping', None
                last_sent = time.monotonic()
            if not line or line.startswith(':'):  # пустые строки и ": OPENROUTER PROCESSING"
                continue
            if not line.startswith('data:'):
                continue
            payload = line[5:].strip()
            if payload == '[DONE]':
                break
            try:
                chunk = json.loads(payload)
            except ValueError:
                continue
            if not isinstance(chunk, dict):
                continue
            if chunk.get('error'):  # ошибка посреди ответа приходит отдельным куском
                error = chunk['error']
                if not isinstance(error, dict):
                    error = {'message': error}
                code = str(error.get('code', ''))
                raise ApiError(int(code) if code.isdigit() else 500, str(error.get('message') or 'error'))
            usage = chunk.get('usage') or (chunk.get('x_groq') or {}).get('usage')
            if usage:
                yield 'usage', int(usage.get('total_tokens') or 0)
            for choice in chunk.get('choices') or []:
                delta = choice.get('delta') or {}
                if delta.get('content'):
                    yield 'text', delta['content']
                    last_sent = time.monotonic()
                for tc in delta.get('tool_calls') or []:
                    slot = calls.setdefault(tc.get('index', len(calls)), {'id': '', 'name': '', 'arguments': ''})
                    slot['id'] = tc.get('id') or slot['id']
                    function = tc.get('function') or {}
                    slot['name'] = function.get('name') or slot['name']
                    slot['arguments'] += function.get('arguments') or ''
        if calls:
            ordered = [calls[i] for i in sorted(calls)]
            for i, call in enumerate(ordered):
                call['id'] = call['id'] or f'call_{i}'
            yield 'tool_calls', ordered


def parse_arguments(text):
    try:
        args = json.loads(text or '{}')
    except ValueError:
        return {}
    return args if isinstance(args, dict) else {}


# ---------- Ключ: проверка и остаток запросов ----------

def key_info(base_url, key, use_cache=True):
    """OpenRouter: данные ключа (GET /key), в том числе остаток бесплатных запросов."""
    url = base_url_for('openrouter', base_url)
    hit = _key_cache.get((url, key))
    if use_cache and hit and time.monotonic() - hit[0] < KEY_CACHE_SECONDS:
        return hit[1]
    try:
        response = requests.get(f'{url}/key', headers=_headers(key), timeout=15)
    except requests.RequestException as e:
        raise ApiError(0, f'could not reach OpenRouter ({e.__class__.__name__})') from e
    if response.status_code != 200:
        raise _error_from(response)
    data = _data_from(response, dict, 'OpenRouter')
    if len(_key_cache) > 20:
        _key_cache.clear()
    _key_cache[(url, key)] = (time.monotonic(), data)
    return data


def _models(provider, base_url, key):
    url = base_url_for(provider, base_url)
    try:
        # каталог OpenRouter открыт всем, Groq показывает модели только с ключом
        response = requests.get(f'{url}/models', headers=_headers(key) if provider != 'openrouter' else {}, timeout=20)
    except requests.RequestException as e:
        raise ApiError(0, f'could not reach {PROVIDERS[provider]["name"]} ({e.__class__.__name__})') from e
    if response.status_code != 200:
        raise _error_from(response)
    models = _data_from(response, list, PROVIDERS[provider]['name'])
    return [m for m in models if isinstance(m, dict)]


def check(provider, base_url, key, model):
    """Проверка для админки. Возвращает (ошибка или None, предупреждения, сводка)."""
    name = PROVIDERS[provider]['name']
    warnings, report = [], ''
    try:
        if provider == 'openrouter':
            free = key_info(base_url, key, use_cache=False).get('free_model_daily_requests') or {}
            if free.get('limit') is not None:
                report = f'{free.get("remaining")} of {free.get("limit")} free requests left today'
        models = _models(provider, base_url, key)
    except ApiError as e:
        if e.status in (401, 403):
            return f'{name} rejected the key', [], ''
        if provider == 'local' and e.status == 0:
            return 'the local AI server is not running (start the server in LM Studio or Ollama)', [], ''
        return e.message, [], ''
    model_data = next((m for m in models if m.get('id') == model), None)
    if model_data is None:
        return f'model “{model}” was not found on {name}', [], ''
    params = model_data.get('supported_parameters')
    if params is not None and 'tools' not in params:
        warnings.append('this model can’t call functions, so presentations and picture search won’t work')
    inputs = (model_data.get('architecture') or {}).get('input_modalities')
    if inputs is not None and 'image' not in inputs:
        warnings.append('this model can’t see pictures that users attach')
    return None, warnings, report
