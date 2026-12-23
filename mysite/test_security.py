"""Проверки безопасности всего сайта: редиректы после входа, защита от подбора паролей,
Telegram-бот заказов, игра, заказы, админка пользователей, ключ Django и то, что страницы открываются."""
import json
import os
import subprocess
import sys
from types import SimpleNamespace
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.http import HttpResponse
from django.test import Client, RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from crm.models import Order
from game.models import PlayerProgress
from mysite import ratelimit
from mysite.middleware import LoginThrottleMiddleware
from mysite.models import RateCounter
from telebot import handlers
from telebot.models import TeleSettings
from telebot.orders import order_text

User = get_user_model()
PASSWORD = 'Sup3r-secret-pass'
# Адреса, которые раньше проходили проверку «начинается с /» или не проверялись вовсе
EVIL = ['https://evil.example/phish', '//evil.example/phish', '/\\evil.example/phish', 'http:evil.example']


def make_user(username='alice', **extra):
    return User.objects.create_user(username, f'{username}@example.com', PASSWORD, phone='+100', **extra)


def fake_clock(start):
    """Подменяет время только в mysite.ratelimit (кэш при этом живёт по настоящему времени)."""
    clock = SimpleNamespace(now=start)
    return clock, mock.patch('mysite.ratelimit.time', SimpleNamespace(time=lambda: clock.now))


class OpenRedirectTests(TestCase):
    def setUp(self):
        cache.clear()
        make_user()

    def login(self, url, next_url):
        self.client.logout()
        return self.client.post(url, {'username': 'alice', 'password': PASSWORD, 'next': next_url})

    def test_site_login_only_returns_to_this_site(self):
        for evil in EVIL:
            response = self.login(reverse('login'), evil)
            self.assertEqual((response.status_code, response['Location']), (302, reverse('profile')), evil)
        self.assertEqual(self.login(reverse('login'), '/shop/')['Location'], '/shop/')

    def test_shop_login_only_returns_to_this_site(self):
        for evil in EVIL:
            response = self.login(reverse('shop_login'), evil)
            self.assertEqual((response.status_code, response['Location']), (302, '/shop/'), evil)
        self.assertEqual(self.login(reverse('shop_login'), '/thanks/')['Location'], '/thanks/')

    def test_registration_only_returns_to_this_site(self):
        for number, evil in enumerate(EVIL):
            self.client.logout()
            for url in (reverse('register'), reverse('shop_register')):
                name = f'bob{number}{url.count("/")}'
                response = self.client.post(url, {
                    'username': name, 'email': f'{name}@example.com', 'phone': '+200',
                    'password1': PASSWORD, 'password2': PASSWORD, 'next': evil})
                self.assertEqual(response.status_code, 302, evil)
                self.assertNotIn('evil.example', response['Location'])
                self.client.logout()


class LoginThrottleTests(TestCase):
    def setUp(self):
        cache.clear()
        make_user()

    def attempt(self, path='/login/', password='wrong-password', ip='203.0.113.5', **extra):
        return self.client.post(path, {'username': 'alice', 'password': password}, HTTP_X_FORWARDED_FOR=ip, **extra)

    def test_failed_logins_block_the_ip_for_a_while(self):
        for _ in range(settings.LOGIN_FAILURE_LIMIT):
            self.assertEqual(self.attempt().status_code, 200)  # форма показана снова
        # Даже с правильным паролем — подбор с этого IP остановлен
        self.assertEqual(self.attempt(password=PASSWORD).status_code, 429)
        # Других посетителей это не касается
        self.assertEqual(self.attempt(password=PASSWORD, ip='198.51.100.7').status_code, 302)

    def test_headers_sent_by_the_visitor_do_not_change_the_ip(self):
        # nginx дописывает настоящий IP последним, остальное посетитель придумывает сам
        def spoofed(number, password='wrong-password'):
            return self.client.post(
                '/login/', {'username': 'alice', 'password': password},
                HTTP_X_FORWARDED_FOR=f'10.0.0.{number}, 203.0.113.5', HTTP_X_REAL_IP=f'10.0.1.{number}')

        for number in range(settings.LOGIN_FAILURE_LIMIT):
            spoofed(number)
        self.assertEqual(spoofed(99, PASSWORD).status_code, 429)

    def test_attempt_is_counted_before_the_password_is_checked(self):
        seen = []

        def view(request):
            seen.append(ratelimit.count('login-failures:203.0.113.5', 900))
            return HttpResponse(status=200)

        request = RequestFactory().post('/login/', HTTP_X_FORWARDED_FOR='203.0.113.5')
        LoginThrottleMiddleware(view)(request)
        self.assertEqual(seen, [1])  # параллельный запрос уже видит эту попытку

    def test_block_ends_after_the_window(self):
        clock, patch = fake_clock(1000.0)
        with patch:
            for _ in range(settings.LOGIN_FAILURE_LIMIT):
                self.attempt()
            self.assertEqual(self.attempt(password=PASSWORD).status_code, 429)
            clock.now += settings.LOGIN_FAILURE_WINDOW + 1
            self.assertEqual(self.attempt(password=PASSWORD).status_code, 302)

    def test_site_and_shop_logins_share_the_limit(self):
        for _ in range(settings.LOGIN_FAILURE_LIMIT):
            self.attempt(path='/shop/login/')
        self.assertEqual(self.attempt(path='/login/', password=PASSWORD).status_code, 429)

    def test_successful_logins_are_not_counted(self):
        for _ in range(settings.LOGIN_FAILURE_LIMIT + 2):
            self.assertEqual(self.attempt(password=PASSWORD).status_code, 302)
            self.client.logout()

    @override_settings(ALLOWED_HOSTS=['admin.example.com', 'testserver'])
    def test_admin_login_is_protected_too(self):
        with mock.patch.dict(os.environ, {'DJANGO_ADMIN_HOST': 'admin.example.com'}):
            for _ in range(settings.LOGIN_FAILURE_LIMIT):
                self.assertEqual(self.attempt(HTTP_HOST='admin.example.com').status_code, 200)
            self.assertEqual(self.attempt(HTTP_HOST='admin.example.com').status_code, 429)


class RateLimitTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_window_starts_with_the_first_hit_and_is_not_extended(self):
        clock, patch = fake_clock(1000.0)
        with patch:
            self.assertEqual(ratelimit.hit('k', 60), 1)
            clock.now = 1059.0
            self.assertEqual(ratelimit.hit('k', 60), 2)
            self.assertEqual(ratelimit.count('k', 60), 2)
            clock.now = 1060.5  # минута с первой попытки прошла
            self.assertEqual(ratelimit.count('k', 60), 0)
            self.assertEqual(ratelimit.hit('k', 60), 1)

    def test_cache_is_shared_by_all_gunicorn_processes(self):
        self.assertEqual(settings.CACHES['default']['BACKEND'], 'django.core.cache.backends.db.DatabaseCache')
        cache.set('probe', 42)
        self.assertEqual(cache.get('probe'), 42)


    def test_finished_counters_are_removed(self):
        clock, patch = fake_clock(1000.0)
        with patch:
            ratelimit.hit('old', 60)
            clock.now = 2000.0
            ratelimit.hit('new', 60)
        self.assertEqual(list(RateCounter.objects.values_list('key', flat=True)), ['new'])

    def test_clearing_the_cache_does_not_reset_limits(self):
        ratelimit.hit('k', 60)
        cache.clear()
        self.assertEqual(ratelimit.count('k', 60), 1)


class TelegramTests(TestCase):
    def settings_row(self, token='123:ABC', chat='555'):
        return TeleSettings.objects.create(pk=1, tg_token=token, tg_chat=chat, tg_message='')

    def post_update(self, token, update=None):
        return self.client.post(f'/telebot/webhook/{token}/', json.dumps(update or {'message': {}}),
                                content_type='application/json')

    def test_order_card_escapes_what_the_customer_typed(self):
        order = Order.objects.create(order_name='<a href="https://evil.example">Pay here</a>', order_phone='<b>1')
        text = order_text(order)
        self.assertIn('&lt;a href=&quot;https://evil.example&quot;&gt;Pay here&lt;/a&gt;', text)
        self.assertIn('Телефон: &lt;b&gt;1', text)
        self.assertTrue(text.startswith(f'<b>Заказ #{order.pk}</b>'))  # наша разметка осталась

    def test_webhook_is_closed_while_no_token_is_set(self):
        self.assertEqual(self.post_update('None').status_code, 403)  # настроек нет совсем
        self.settings_row(token=None, chat=None)
        self.assertEqual(self.post_update('None').status_code, 403)  # пустой токен больше не равен 'None'

    def test_webhook_checks_the_token(self):
        self.settings_row()
        with mock.patch('telebot.views.process_update') as process:
            self.assertEqual(self.post_update('123:WRONG').status_code, 403)
            self.assertEqual(self.post_update('123:ABC').status_code, 200)
        process.assert_called_once()

    def test_broken_update_still_gets_200_so_telegram_does_not_resend_it(self):
        self.settings_row()
        with mock.patch('telebot.views.process_update', side_effect=RuntimeError('boom')), \
                self.assertLogs('telebot.views', 'ERROR'):
            self.assertEqual(self.post_update('123:ABC').status_code, 200)

    def test_nobody_is_the_manager_while_the_chat_is_not_set(self):
        self.settings_row(chat=None)
        for chat_id in ('None', '', None):
            self.assertFalse(handlers.is_authorized(chat_id))

    def test_strangers_cannot_change_order_status(self):
        self.settings_row()
        order = Order.objects.create(order_name='A', order_phone='1')
        with mock.patch('telebot.handlers.answer_callback_query'), mock.patch('telebot.handlers.edit_message_text'):
            handlers.process_update({'callback_query': {
                'id': '1', 'data': f'order:{order.pk}:declined', 'message': {'chat': {'id': 999}, 'message_id': 1}}})
        order.refresh_from_db()
        self.assertIsNone(order.order_status)

    def test_order_number_that_is_not_a_number_is_answered_politely(self):
        self.settings_row()
        with mock.patch('telebot.handlers.send_message') as send:
            handlers.process_update({'message': {'chat': {'id': 555}, 'text': '/order_abc'}})
        self.assertIn('число', send.call_args.args[1])

    def test_unicode_digits_are_not_an_order_number(self):
        self.settings_row()
        with mock.patch('telebot.handlers.send_message') as send:
            handlers.process_update({'message': {'chat': {'id': 555}, 'text': '/order_\u00b2'}})
        self.assertIn('число', send.call_args.args[1])

    def test_requests_to_telegram_have_a_timeout(self):
        self.settings_row()
        with mock.patch('telebot.bot_api.requests.post') as post:
            handlers.send_message('555', 'hi')
        self.assertIn('timeout', post.call_args.kwargs)


class GameTests(TestCase):
    def setUp(self):
        self.user = make_user()
        self.client = Client(enforce_csrf_checks=True)  # как в браузере: без токена POST не пройдёт
        self.client.force_login(self.user)

    def csrf(self):
        self.client.get(reverse('hamster_clicker'))  # страница игры ставит cookie csrftoken
        return self.client.cookies['csrftoken'].value

    def save(self, data, token=None):
        headers = {'HTTP_X_CSRFTOKEN': token} if token else {}
        return self.client.post('/game/save/', json.dumps(data), content_type='application/json', **headers)

    def test_saving_needs_the_csrf_token(self):
        self.assertEqual(self.save({'money': 5}).status_code, 403)
        self.assertEqual(self.save({'money': 5}, self.csrf()).json()['status'], 'success')
        self.assertEqual(PlayerProgress.objects.get(user=self.user).money, 5)

    def test_bad_values_are_rejected_or_kept_in_range(self):
        token = self.csrf()
        for bad in ({'money': 'lots'}, {'money': True}, {'money': [1]}, [1, 2]):
            response = self.save(bad, token)
            self.assertEqual(response.status_code, 400, bad)
            self.assertEqual(response.json()['message'], 'Invalid progress data')
        self.save({'money': 10 ** 20, 'money_per_click': -5}, token)
        progress = PlayerProgress.objects.get(user=self.user)
        self.assertEqual((progress.money, progress.money_per_click), (2_147_483_647, 0))

    def test_new_game_only_by_post(self):
        token = self.csrf()
        self.assertEqual(self.client.get('/game/new/').status_code, 405)
        response = self.client.post('/game/new/', {'csrfmiddlewaretoken': token})
        self.assertEqual(response.json()['status'], 'reset')


class OrderTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client.force_login(make_user())

    def order(self, **extra):
        data = {'name': 'Alice', 'phone': '+100', 'contact_method': 'telegram', **extra}
        with mock.patch('crm.views.notify_new_order'):
            return self.client.post(reverse('thanks_page'), data)

    def test_package_that_is_not_a_number_is_not_an_error(self):
        self.assertEqual(self.order(package_id='abc').status_code, 200)
        self.assertIsNone(Order.objects.get().order_package)

    def test_unicode_digits_are_not_a_package(self):
        for bad in ('\u00b2', '9' * 30):
            self.assertEqual(self.order(package_id=bad).status_code, 200, bad)

    def test_forms_with_mistakes_do_not_use_up_the_limit(self):
        from crm.views import ORDER_LIMIT
        for _ in range(ORDER_LIMIT + 1):
            self.order(phone='')
        self.assertEqual(Order.objects.count(), 0)
        self.order()
        self.assertEqual(Order.objects.count(), 1)

    def test_too_many_orders_in_an_hour_are_refused(self):
        from crm.views import ORDER_LIMIT
        for _ in range(ORDER_LIMIT):
            self.assertEqual(self.order().status_code, 200)
        self.assertEqual(self.order().status_code, 429)
        self.assertEqual(Order.objects.count(), ORDER_LIMIT)


@override_settings(ROOT_URLCONF='mysite.admin_urls')
class UserAdminTests(TestCase):
    def setUp(self):
        self.root = User.objects.create_superuser('root', 'root@example.com', PASSWORD, phone='')
        self.client.force_login(self.root)

    def test_new_user_password_is_stored_hashed(self):
        response = self.client.post(reverse('admin:users_user_add'), {
            'username': 'carol', 'email': 'carol@example.com', 'phone': '',
            'usable_password': 'true', 'password1': PASSWORD, 'password2': PASSWORD})
        self.assertEqual(response.status_code, 302)
        carol = User.objects.get(username='carol')
        self.assertNotEqual(carol.password, PASSWORD)
        self.assertTrue(carol.check_password(PASSWORD))

    def test_password_hash_is_not_an_editable_field(self):
        response = self.client.get(reverse('admin:users_user_change', args=[self.root.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'name="password"')


class PagesOpenTests(TestCase):
    PUBLIC = ['home', 'football', 'swimming', 'programming', 'music', 'games', 'games_to_play', 'hamster_clicker',
              'art', 'treasure', 'error_page', 'register', 'login', 'play_learn', 'shop', 'shop_login',
              'shop_register', 'thanks_page', 'hamster_images']
    PRIVATE = ['profile', 'shop_profile', 'load_progress', 'princeai:chat']

    def test_every_page_opens_for_visitors(self):
        for name in self.PUBLIC:
            self.assertEqual(self.client.get(reverse(name)).status_code, 200, name)
        for name in self.PRIVATE:
            self.assertEqual(self.client.get(reverse(name)).status_code, 302, name)  # сначала вход

    def test_every_page_opens_for_a_logged_in_user(self):
        self.client.force_login(make_user())
        for name in self.PUBLIC + self.PRIVATE:
            if name != 'princeai:chat':
                self.assertLess(self.client.get(reverse(name)).status_code, 400, name)
        # В PrinceAI пускают только аккаунты, которые создал админ
        self.assertEqual(self.client.get(reverse('princeai:chat')).status_code, 403)

    @override_settings(ALLOWED_HOSTS=['shop.example.com', 'testserver'])
    def test_shop_subdomain_opens(self):
        with mock.patch.dict(os.environ, {'DJANGO_SHOP_HOST': 'shop.example.com'}):
            for path in ['/', '/shop/', '/shop/login/', '/thanks/']:
                self.assertEqual(self.client.get(path, HTTP_HOST='shop.example.com').status_code, 200, path)


class SecretKeyTests(SimpleTestCase):
    def import_settings(self, **env):
        # Настройки читаются в отдельном процессе с нужными переменными окружения
        return subprocess.run([sys.executable, '-c', 'import mysite.settings'], cwd=settings.BASE_DIR,
                              env={**os.environ, **env}, capture_output=True, text=True)

    def test_production_refuses_to_start_without_a_real_key(self):
        for key in (settings.DEV_SECRET_KEY, 'too-short'):
            result = self.import_settings(DJANGO_DEBUG='False', DJANGO_SECRET_KEY=key)
            self.assertNotEqual(result.returncode, 0, key)
            self.assertIn('DJANGO_SECRET_KEY is missing or too short', result.stderr)

    def test_real_key_or_debug_mode_starts(self):
        for debug, key in (('False', 'k' * 50), ('True', settings.DEV_SECRET_KEY)):
            result = self.import_settings(DJANGO_DEBUG=debug, DJANGO_SECRET_KEY=key)
            self.assertEqual(result.returncode, 0, result.stderr)
