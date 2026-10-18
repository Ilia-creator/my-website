import base64
import binascii
import json
import logging
from functools import wraps

from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import Group
from django.contrib.auth.password_validation import validate_password
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db.models import Q
from django.http import JsonResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404, render
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from .models import PrinceAISettings
from .prompt import SYSTEM_PROMPT

logger = logging.getLogger(__name__)

GROUP_NAME = 'PrinceAI'   # участники этой группы могут пользоваться чатом
MAX_HISTORY = 40          # сколько последних сообщений отправлять модели
MAX_IMAGES = 4            # картинок в одном сообщении
MAX_CHAT_BODY = 20 * 1024 * 1024   # запрос чата с фото (столько же пропускает nginx)
MAX_JSON_BODY = 64 * 1024          # остальные запросы API
# Сколько сообщений можно отправить — чтобы никто не израсходовал лимит ключа Gemini
RATE_LIMITS = ((60, 10, 'minute'), (24 * 60 * 60, 300, 'day'))

User = get_user_model()


# ---------- Доступ ----------
# Админы PrinceAI — суперпользователи и сотрудники с правом менять настройки PrinceAI
# (выдаётся в Django admin). Обычные пользователи получают доступ, только если
# админ создал им аккаунт (группа PrinceAI).

MANAGER_PERMISSION = 'princeai.change_princeaisettings'


def access_group():
    return Group.objects.get_or_create(name=GROUP_NAME)[0]


def is_manager(user):
    return user.is_authenticated and user.is_active and (
        user.is_superuser or (user.is_staff and user.has_perm(MANAGER_PERMISSION))
    )


def has_access(user):
    return is_manager(user) or (
        user.is_authenticated and user.is_active and user.groups.filter(name=GROUP_NAME).exists()
    )


class BodyTooLarge(Exception):
    pass


def api(manager_only=False):
    # Для API отвечаем JSON-ом вместо редиректа на страницу входа
    def decorator(view):
        @wraps(view)
        def wrapper(request, *args, **kwargs):
            if not request.user.is_authenticated:
                return JsonResponse({'error': 'Unauthorized'}, status=401)
            if not has_access(request.user) or (manager_only and not is_manager(request.user)):
                return JsonResponse({'error': 'You don’t have access to this.'}, status=403)
            try:
                return view(request, *args, **kwargs)
            except BodyTooLarge:
                return JsonResponse({'error': 'The message is too large. Try fewer or smaller photos.'}, status=413)
        return wrapper
    return decorator


def read_json(request, limit=MAX_JSON_BODY):
    # Читаем тело сами, со своим лимитом: общий лимит Django для всего сайта не трогаем
    try:
        length = int(request.META.get('CONTENT_LENGTH') or 0)
    except ValueError:
        length = 0
    if length > limit:
        raise BodyTooLarge
    raw = request.read(limit + 1)
    if len(raw) > limit:
        raise BodyTooLarge
    try:
        data = json.loads(raw or b'{}')
    except (json.JSONDecodeError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def rate_limited(user):
    """Считает сообщения пользователя. Возвращает текст ошибки, если лимит превышен."""
    for seconds, limit, name in RATE_LIMITS:
        key = f'princeai:rate:{user.pk}:{seconds}'
        cache.add(key, 0, timeout=seconds)  # окно начинается с первого сообщения
        try:
            count = cache.incr(key)
        except ValueError:  # запись истекла между add и incr
            cache.set(key, 1, timeout=seconds)
            count = 1
        if count > limit:
            return f'You’ve sent {limit} messages this {name}. Please wait a bit and try again.'
    return None


# ---------- Страница ----------

@login_required
@require_GET
def chat_page(request):
    if not has_access(request.user):
        return render(request, 'princeai/no_access.html', status=403)
    return render(request, 'princeai/chat.html')


@api()
@require_GET
def api_me(request):
    return JsonResponse({
        'user': request.user.get_username(),
        'role': 'admin' if is_manager(request.user) else 'user',
    })


# ---------- Чат с Gemini ----------

_client = (None, None)  # (ключ, клиент) — пересоздаём, когда ключ меняют в админке


def gemini(api_key):
    global _client
    if _client[0] != api_key:
        from google import genai
        _client = (api_key, genai.Client(api_key=api_key))
    return _client[1]


def to_parts(m):
    # Сообщение из браузера -> части для Gemini: сначала картинки, потом текст
    from google.genai import types
    parts = []
    if m.get('role') == 'user':
        for src in (m.get('images') or [])[:MAX_IMAGES]:
            # картинка приходит как data URL: "data:image/jpeg;base64,...."
            header, _, b64 = str(src).partition(',')
            mime = header.removeprefix('data:').split(';')[0]
            if not mime.startswith('image/'):
                continue
            try:
                parts.append(types.Part.from_bytes(data=base64.b64decode(b64), mime_type=mime))
            except (binascii.Error, ValueError):
                continue
    if isinstance(m.get('text'), str) and m['text']:
        parts.append(types.Part(text=m['text']))
    return parts


def build_contents(messages):
    from google.genai import types
    contents = []
    for m in messages[-MAX_HISTORY:]:
        if not isinstance(m, dict) or m.get('role') not in ('user', 'model'):
            continue
        parts = to_parts(m)
        if not parts:
            continue
        if contents and contents[-1].role == m['role']:
            # два сообщения подряд от одного автора (например, ответ остановили) — склеиваем
            contents[-1].parts.extend(parts)
        else:
            contents.append(types.Content(role=m['role'], parts=parts))
    while contents and contents[0].role != 'user':  # история должна начинаться с пользователя
        contents.pop(0)
    return contents


@api()
@require_POST
def api_chat(request):
    data = read_json(request, MAX_CHAT_BODY)
    messages = data.get('messages')
    contents = build_contents(messages if isinstance(messages, list) else [])
    if not contents:
        return JsonResponse({'error': 'Empty message'}, status=400)
    if error := rate_limited(request.user):
        return JsonResponse({'error': error}, status=429)

    ai_settings = PrinceAISettings.load()
    api_key, model_name = ai_settings.api_key(), ai_settings.model()
    if not api_key:
        def not_configured():
            yield ('⚠️ PrinceAI isn’t set up yet: add the Gemini API key in the Django admin '
                   '(**PrinceAI settings**).')
        return StreamingHttpResponse(not_configured(), content_type='text/plain; charset=utf-8')

    from google.genai import errors, types
    config = types.GenerateContentConfig(
        system_instruction=SYSTEM_PROMPT,
        # 'fast' — быстрые ответы, 'thinking' — модель дольше думает над сложными задачами
        thinking_config=types.ThinkingConfig(thinking_level='high' if data.get('mode') == 'thinking' else 'low'),
        max_output_tokens=16384,
    )

    def stream():
        # Отдаём ответ по кусочкам, чтобы текст появлялся постепенно
        try:
            for chunk in gemini(api_key).models.generate_content_stream(
                model=model_name, contents=contents, config=config,
            ):
                if chunk.text:
                    yield chunk.text
        except errors.APIError as e:
            logger.warning('Gemini API error %s: %s', e.code, e.message)
            if e.code == 429:
                yield '\n\n⚠️ Too many requests right now. Please wait a minute and try again.'
            else:
                yield '\n\n⚠️ Something went wrong. Please try again.'

    response = StreamingHttpResponse(stream(), content_type='text/plain; charset=utf-8')
    response['Cache-Control'] = 'no-cache'
    response['X-Accel-Buffering'] = 'no'  # чтобы nginx не копил ответ, а сразу отдавал по кусочкам
    return response


# ---------- Аккаунты (только для админов) ----------

def user_json(user):
    return {
        'id': user.pk,
        'username': user.get_username(),
        'email': user.email,
        'created': int(user.date_joined.timestamp()),
        'is_manager': is_manager(user),
    }


def password_error(password, user=None):
    try:
        validate_password(password, user)
    except ValidationError as e:
        return ' '.join(e.messages)
    return None


@api(manager_only=True)
@require_http_methods(['GET', 'POST'])
def api_users(request):
    if request.method == 'GET':
        app, codename = MANAGER_PERMISSION.split('.')
        has_perm = (
            Q(user_permissions__codename=codename, user_permissions__content_type__app_label=app)
            | Q(groups__permissions__codename=codename, groups__permissions__content_type__app_label=app)
        )
        users = (
            User.objects.filter(is_active=True)
            .filter(Q(groups__name=GROUP_NAME) | Q(is_superuser=True) | (Q(is_staff=True) & has_perm))
            .distinct()
            .order_by('-is_superuser', '-is_staff', '-date_joined')
        )
        return JsonResponse({'users': [user_json(u) for u in users]})

    data = read_json(request)
    username = str(data.get('username', '')).strip()
    email = str(data.get('email', '')).strip()
    password = str(data.get('password', ''))

    try:
        User._meta.get_field('username').run_validators(username)
    except ValidationError:
        username = ''
    if not username:
        return JsonResponse({'error': 'Enter a valid username: letters, numbers and @ . + - _ only.'}, status=400)
    if User.objects.filter(username__iexact=username).exists():
        return JsonResponse({'error': 'This username is already taken.'}, status=409)
    try:
        validate_email(email)
    except ValidationError:
        return JsonResponse({'error': 'Enter a valid email address.'}, status=400)
    if User.objects.filter(email__iexact=email).exists():
        return JsonResponse({'error': 'An account with this email already exists.'}, status=409)
    if err := password_error(password, User(username=username, email=email)):
        return JsonResponse({'error': err}, status=400)

    # phone='' — в базе это поле пока NOT NULL (нет миграции для null=True в users.User)
    user = User.objects.create_user(username=username, email=email, password=password, phone='')
    user.groups.add(access_group())
    logger.info('PrinceAI: %s created account %s', request.user, username)
    return JsonResponse({'ok': True, 'user': user_json(user)})


def managed_user(user_id):
    # Админ может менять только обычных участников PrinceAI, но не других админов
    user = get_object_or_404(User, pk=user_id, groups__name=GROUP_NAME)
    return None if is_manager(user) else user


@api(manager_only=True)
@require_POST
def api_user_password(request, user_id):
    user = managed_user(user_id)
    if user is None:
        return JsonResponse({'error': 'Admin passwords can only be changed in Django admin.'}, status=403)
    password = str(read_json(request).get('password', ''))
    if err := password_error(password, user):
        return JsonResponse({'error': err}, status=400)
    user.set_password(password)  # старые входы этого пользователя перестают действовать
    user.save(update_fields=['password'])
    return JsonResponse({'ok': True})


@api(manager_only=True)
@require_POST
def api_user_revoke(request, user_id):
    user = managed_user(user_id)
    if user is None:
        return JsonResponse({'error': 'You can’t remove access from an admin.'}, status=403)
    user.groups.remove(access_group())  # сам аккаунт на сайте остаётся
    logger.info('PrinceAI: %s removed access for %s', request.user, user)
    return JsonResponse({'ok': True})
