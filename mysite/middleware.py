import os

from django.conf import settings
from django.http import HttpResponse

from . import ratelimit


class AdminSubdomainMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        host = request.get_host().split(':')[0]

        admin_host = os.getenv('DJANGO_ADMIN_HOST', '')
        shop_host = os.getenv('DJANGO_SHOP_HOST', '')

        if admin_host and host == admin_host:
            request.urlconf = 'mysite.admin_urls'
        elif shop_host and host == shop_host:
            request.urlconf = 'mysite.shop_urls'

        response = self.get_response(request)
        return response


# Страницы входа: сайт и магазин, а на admin-поддомене /login/ — это вход в админку
LOGIN_PATHS = {'/login/', '/shop/login/', '/admin/login/'}


def client_ip(request):
    # Сайт работает за nginx: он дописывает настоящий IP посетителя в конец X-Forwarded-For.
    # Всё, что левее (и X-Real-IP, если nginx его не задаёт), посетитель может подделать
    forwarded = request.META.get('HTTP_X_FORWARDED_FOR', '').split(',')[-1].strip()
    return (forwarded or request.META.get('REMOTE_ADDR') or 'unknown')[:64]


class LoginThrottleMiddleware:
    """Защита от подбора паролей: после LOGIN_FAILURE_LIMIT неудачных входов с одного IP
    вход с этого IP закрыт на LOGIN_FAILURE_WINDOW секунд."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.method != 'POST' or request.path not in LOGIN_PATHS:
            return self.get_response(request)

        key = 'login-failures:' + client_ip(request)
        window = settings.LOGIN_FAILURE_WINDOW
        # Попытку засчитываем до проверки пароля: иначе пачка параллельных запросов
        # успеет пройти, пока счётчик ещё не вырос
        if ratelimit.hit(key, window) > settings.LOGIN_FAILURE_LIMIT:
            return HttpResponse(
                f'Too many failed login attempts. Please try again in {window // 60} minutes.',
                status=429, content_type='text/plain; charset=utf-8',
            )

        response = self.get_response(request)
        # Неудачный вход показывает форму ещё раз (200), удачный — перенаправляет дальше (302)
        if response.status_code != 200:
            ratelimit.release(key)
        return response
