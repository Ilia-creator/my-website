import base64
import binascii
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from functools import wraps
from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import Group
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db.models import Q
from django.http import HttpResponse, JsonResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import content_disposition_header
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from mysite import ratelimit

from . import images, openai_compat, presentations, usage
from .models import KEYLESS, OPENAI_COMPATIBLE, PROVIDER_LOCAL, Presentation, PresentationImage, PrinceAISettings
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
        if ratelimit.hit(f'princeai:rate:{user.pk}:{seconds}', seconds) > limit:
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
    if not isinstance(messages, list):
        messages = []

    ai_settings = PrinceAISettings.load()
    with_images = ai_settings.image_search_enabled
    functions = [presentations.function(with_images)] + ([SEARCH_IMAGES] if with_images else [])
    if ai_settings.provider == PROVIDER_LOCAL:
        # Небольшие локальные модели вызывают функции ненадёжно (пишут JSON прямо в ответ),
        # поэтому презентации и поиск картинок для них выключены
        functions = []

    # История — только в формате того сервиса, которому она уйдёт (разбор картинок не бесплатный)
    compat = ai_settings.provider in OPENAI_COMPATIBLE
    if compat:
        system = SYSTEM_PROMPT if functions else SYSTEM_PROMPT + NO_FUNCTIONS_NOTE
        prepared = openai_compat.to_messages(system, messages, MAX_HISTORY, MAX_IMAGES)
    else:
        prepared = build_contents(messages)
    if not prepared:
        return JsonResponse({'error': 'Empty message'}, status=400)
    if error := rate_limited(request.user):
        return JsonResponse({'error': error}, status=429)

    api_key, model_name = ai_settings.api_key(), ai_settings.model()
    if not api_key and ai_settings.provider not in KEYLESS:
        return event_response([text_event(
            '⚠️ PrinceAI isn’t set up yet: add the API key in the Django admin (**PrinceAI settings**).'
        )])

    if compat:
        return event_response(compat_stream(request.user, ai_settings, prepared, functions, with_images,
                                            data.get('mode') == 'thinking'))

    from google.genai import errors, types
    base = dict(
        system_instruction=SYSTEM_PROMPT,
        # 'fast' — быстрые ответы, 'thinking' — модель дольше думает над сложными задачами
        thinking_config=types.ThinkingConfig(thinking_level='high' if data.get('mode') == 'thinking' else 'low'),
        max_output_tokens=16384,
        tools=[types.Tool(function_declarations=[types.FunctionDeclaration(**f) for f in functions])],
        # Вызов функции обрабатываем сами (см. ниже), а не автоматически в SDK
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
    )
    config = types.GenerateContentConfig(**base)
    # После того как презентация готова, модель только пишет короткий ответ — без новых вызовов
    reply_config = types.GenerateContentConfig(
        **base, tool_config=types.ToolConfig(function_calling_config=types.FunctionCallingConfig(mode='NONE')),
    )

    def stream():
        history = list(prepared)
        try:
            for step_config in (config, reply_config):
                model_parts, calls = [], []
                usage.count_request()  # каждый запрос к Gemini тратит дневной лимит ключа
                tokens = 0
                for chunk in gemini(api_key).models.generate_content_stream(
                    model=model_name, contents=history, config=step_config,
                ):
                    meta = getattr(chunk, 'usage_metadata', None)
                    if meta is not None and getattr(meta, 'total_token_count', None):
                        tokens = meta.total_token_count  # в последнем куске — итог за запрос
                    for part in chunk_parts(chunk):
                        model_parts.append(part)
                        if part.function_call:
                            calls.append(part.function_call)
                        elif part.text and not part.thought:
                            yield text_event(part.text)  # текст появляется постепенно
                usage.add_tokens(tokens)
                if not calls:
                    break

                # Модель вызвала функцию: выполняем её и сообщаем модели результат
                results = []
                for call in calls:
                    yield {'type': 'status', 'label': status_label(call, with_images)}
                    result, event = run_function(request.user, call, with_images)
                    if event:
                        yield event
                    results.append(types.Part.from_function_response(name=call.name, response=result))
                history += [types.Content(role='model', parts=model_parts), types.Content(role='user', parts=results)]
        except errors.APIError as e:
            logger.warning('Gemini API error %s: %s', e.code, e.message)
            if e.code == 429:
                limit = usage.record_limit_error(e)
                if limit['daily']:
                    seconds = limit['retry_seconds'] or (usage.next_reset() - timezone.now()).total_seconds()
                    hours = max(1, round(seconds / 3600))
                    yield text_event('\n\n⚠️ PrinceAI has used up today’s free requests. '
                                     f'It will work again in about {hours} hour{"s" if hours != 1 else ""}.')
                else:
                    yield text_event('\n\n⚠️ Too many requests right now. Please wait a minute and try again.')
            else:
                yield text_event(SOMETHING_WRONG)
        except Exception:
            # обрыв связи с Google и всё остальное: ответ уже идёт, поэтому пишем об ошибке прямо в чат
            logger.exception('Gemini stream failed')
            yield text_event(SOMETHING_WRONG)

    return event_response(stream())


SOMETHING_WRONG = '\n\n⚠️ Something went wrong. Please try again.'

NO_FUNCTIONS_NOTE = '''
## Not available right now
In this setup you have no functions: you can't create presentation files and can't search for pictures.
If the user asks for a presentation, write the slides as text (a title and short bullet points for each slide).
If the user asks for pictures, say you can't search for pictures right now. Never write function calls or JSON instead of an answer.
'''


def compat_stream(user, ai_settings, messages, functions, with_images, thinking):
    """Тот же чат через OpenRouter или Groq (формат OpenAI): текст по кусочкам и вызовы функций."""
    tools = openai_compat.to_tools(functions)
    provider, key, model = ai_settings.provider, ai_settings.api_key(), ai_settings.model()
    effort = 'high' if thinking else 'low'
    try:
        for last_round in (False, True):
            usage.count_request()
            text, calls = [], []
            # Во втором запросе модель только пишет короткий ответ — без новых вызовов
            for kind, value in openai_compat.stream_chat(provider, ai_settings.base_url, key, model, messages, tools,
                                                         'none' if last_round else 'auto', effort):
                if kind == 'text':
                    text.append(value)
                    yield text_event(value)  # текст появляется постепенно
                elif kind == 'tool_calls':
                    calls = value
                elif kind == 'usage':
                    usage.add_tokens(value)
                elif kind == 'limits':
                    usage.record_reported(value['limit'], value['remaining'])  # Groq сообщает остаток сам
                elif kind == 'ping':
                    yield {'type': 'ping'}  # модель ещё думает — держим соединение (чат это событие пропускает)
            if not calls or last_round:
                break

            # Модель вызвала функцию: выполняем её и сообщаем модели результат
            messages.append({'role': 'assistant', 'content': ''.join(text) or None, 'tool_calls': [
                {'id': c['id'], 'type': 'function', 'function': {'name': c['name'], 'arguments': c['arguments']}}
                for c in calls
            ]})
            for c in calls:
                call = SimpleNamespace(name=c['name'], args=openai_compat.parse_arguments(c['arguments']))
                yield {'type': 'status', 'label': status_label(call, with_images)}
                result, event = run_function(user, call, with_images)
                if event:
                    yield event
                messages.append({'role': 'tool', 'tool_call_id': c['id'],
                                 'content': json.dumps(result, ensure_ascii=False)})
    except openai_compat.ApiError as e:
        logger.warning('%s error %s: %s', provider, e.status, e.message)
        if e.status == 429:
            usage.record_blocked(e.reset_at)
            yield text_event('\n\n⚠️ PrinceAI has reached its request limit for now. Please try again later.')
        elif e.status in (401, 403):
            yield text_event('\n\n⚠️ The AI service rejected the API key. The admin should check PrinceAI settings.')
        elif e.status == 402:
            yield text_event('\n\n⚠️ The AI service account has no credits left. The admin should check it.')
        elif e.status == 0 and provider == PROVIDER_LOCAL:
            yield text_event('\n\n⚠️ The local AI server is not running. Start it in LM Studio (or Ollama) and try again.')
        else:
            yield text_event(SOMETHING_WRONG)
    except Exception:
        logger.exception('%s stream failed', provider)
        yield text_event(SOMETHING_WRONG)


def chunk_parts(chunk):
    try:
        return chunk.candidates[0].content.parts or []
    except (AttributeError, IndexError, TypeError):
        return []


SEARCH_IMAGES = {
    'name': 'search_images',
    'description': (
        'Finds free pictures on Wikimedia Commons and shows them to the user as a gallery in the chat. '
        'Use it when the user asks to find, show or send pictures/photos of something.'
    ),
    'parameters_json_schema': {
        'type': 'object',
        'properties': {
            'query': {'type': 'string', 'description': 'A short English search query, e.g. "red panda".'},
        },
        'required': ['query'],
    },
}
GALLERY_SIZE = 6


def status_label(call, with_images):
    if call.name == 'search_images':
        return 'Searching for images'
    if with_images and any(isinstance(s, dict) and s.get('image_query') for s in (call.args or {}).get('slides') or []):
        return 'Creating presentation and finding pictures'
    return 'Creating presentation'


def run_function(user, call, with_images=False):
    """Выполняет функцию, которую вызвала модель. Возвращает (ответ для модели, событие для чата)."""
    if call.name == presentations.NAME:
        return make_presentation(user, dict(call.args or {}), with_images)
    if call.name == 'search_images' and with_images:
        return show_images(str((call.args or {}).get('query', '')))
    return {'error': f'Unknown function {call.name}.'}, None


def show_images(query):
    try:
        found = images.search(query, GALLERY_SIZE)
    except images.ImageError as e:
        return {'error': f'Image search failed: {e}.'}, None
    if not found:
        return {'found': 0, 'note': 'Nothing suitable was found. Tell the user and suggest another query.'}, None
    event = {'type': 'images', 'query': query, 'images': [
        {k: img[k] for k in ('title', 'thumb', 'page', 'credit')} for img in found
    ]}
    result = {
        'found': len(found),
        'titles': [img['title'] for img in found],
        'note': 'The user already sees these pictures with their credits. Reply in 1-2 sentences.',
    }
    return result, event


def find_slide_images(spec):
    """Ищет картинки к слайдам параллельно. Возвращает {номер слайда: (байты, ширина, высота)}."""
    wanted = {n: s['image_query'] for n, s in enumerate(spec['slides'], start=1) if s.get('image_query')}
    found = {}
    if not wanted:
        return found
    with ThreadPoolExecutor(max_workers=6) as pool:
        for number, result in zip(wanted, pool.map(images.find_image, wanted.values())):
            if result:
                info, data, width, height = result
                spec['slides'][number - 1]['image'] = {k: info[k] for k in ('credit', 'page')}
                found[number] = (data, width, height)
    return found


def make_presentation(user, args, with_images):
    try:
        spec = presentations.clean_spec(args)
        slide_images = find_slide_images(spec) if with_images else {}
        file = presentations.build_pptx(spec, slide_images)
    except ValueError as e:
        return {'error': str(e)}, None
    except Exception:
        logger.exception('PrinceAI: could not build a presentation')
        return {'error': 'The presentation could not be created.'}, None

    deck = Presentation.objects.create(user=user, title=spec['title'], spec=spec, file=file)
    PresentationImage.objects.bulk_create([
        PresentationImage(presentation=deck, slide=number, data=data)
        for number, (data, _, _) in slide_images.items()
    ])
    Presentation.remove_old(user)

    for number, slide in enumerate(spec['slides'], start=1):
        if 'image' in slide:
            slide['image']['url'] = reverse('princeai:presentation_image', args=[deck.pk, number])
    event = {
        'type': 'presentation',
        'id': str(deck.pk),
        'download_url': reverse('princeai:presentation_download', args=[deck.pk]),
        **spec,
    }
    result = {
        'status': 'created',
        'title': spec['title'],
        'slides': len(spec['slides']) + 1,  # вместе с титульным
        'pictures': len(slide_images),
        'note': 'The user already sees the slides and a Download button. Reply in 1-2 sentences; '
                'do not repeat the slide contents.',
    }
    return result, event


def text_event(text):
    return {'type': 'text', 'text': text}


def event_response(events):
    # По одному JSON-событию на строку: text — кусок ответа, status — что сейчас делается,
    # presentation — готовая презентация
    lines = (json.dumps(e, ensure_ascii=False) + '\n' for e in events)
    response = StreamingHttpResponse(lines, content_type='application/x-ndjson; charset=utf-8')
    response['Cache-Control'] = 'no-cache'
    response['X-Accel-Buffering'] = 'no'  # чтобы nginx не копил ответ, а сразу отдавал по кусочкам
    return response


@api(manager_only=True)
@require_GET
def api_usage(request):
    # Сколько запросов к Gemini осталось сегодня — видят только админы PrinceAI
    return JsonResponse(usage.summary(PrinceAISettings.load()))


@api()
@require_GET
def presentation_download(request, deck_id):
    deck = get_object_or_404(Presentation, pk=deck_id, user=request.user)  # только автор
    response = HttpResponse(
        bytes(deck.file),
        content_type='application/vnd.openxmlformats-officedocument.presentationml.presentation',
    )
    response['Content-Disposition'] = content_disposition_header(True, presentations.filename(deck.spec))
    response['X-Content-Type-Options'] = 'nosniff'
    return response


@api()
@require_GET
def presentation_image(request, deck_id, slide):
    image = get_object_or_404(PresentationImage, presentation_id=deck_id, presentation__user=request.user, slide=slide)
    response = HttpResponse(bytes(image.data), content_type='image/jpeg')
    response['Cache-Control'] = 'private, max-age=86400'
    response['X-Content-Type-Options'] = 'nosniff'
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
    # Админ PrinceAI может менять только обычных участников PrinceAI: не других админов и не сотрудников
    # сайта (у сотрудника могут быть права в админке, которых нет у самого админа PrinceAI)
    user = get_object_or_404(User, pk=user_id, groups__name=GROUP_NAME)
    return None if is_manager(user) or user.is_staff or user.is_superuser else user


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
