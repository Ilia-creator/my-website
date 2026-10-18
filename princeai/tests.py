import json
from unittest import mock

from django.contrib.admin.models import LogEntry
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from django.contrib import admin
from django.urls import include, path

from .models import PrinceAISettings
from .views import GROUP_NAME, access_group

# На сайте админка живёт на отдельном поддомене (mysite/admin_urls.py),
# поэтому в тестах подключаем её вместе с основными адресами
urlpatterns = [
    path('admin/', admin.site.urls),
    path('', include('mysite.urls')),
]

User = get_user_model()
PASSWORD = 'Sup3r-secret-pass'


class FakeChunk:
    def __init__(self, text):
        self.text = text


@override_settings(ROOT_URLCONF='princeai.tests')
class PrinceAITests(TestCase):
    def setUp(self):
        cache.clear()  # счётчики лимита сообщений
        # Админ PrinceAI: сотрудник с правом менять настройки PrinceAI
        self.admin = User.objects.create_user('boss', 'boss@example.com', PASSWORD, phone='', is_staff=True)
        self.admin.user_permissions.add(Permission.objects.get(codename='change_princeaisettings'))
        self.member = User.objects.create_user('member', 'member@example.com', PASSWORD, phone='')
        self.member.groups.add(access_group())
        self.outsider = User.objects.create_user('outsider', 'outsider@example.com', PASSWORD, phone='')

    def post_json(self, name, data, *args):
        return self.client.post(reverse(name, args=args), json.dumps(data), content_type='application/json')

    # ---------- Page access ----------

    def test_page_requires_login(self):
        response = self.client.get(reverse('princeai:chat'))
        self.assertEqual(response.status_code, 302)
        self.assertIn('/login/', response['Location'])

    def test_user_without_access_sees_no_access_page(self):
        self.client.force_login(self.outsider)
        response = self.client.get(reverse('princeai:chat'))
        self.assertEqual(response.status_code, 403)
        self.assertContains(response, 'No access yet', status_code=403)

    def test_member_and_admin_see_chat(self):
        for user in (self.member, self.admin):
            self.client.force_login(user)
            response = self.client.get(reverse('princeai:chat'))
            self.assertContains(response, 'What can I help with?')
            self.assertContains(response, reverse('princeai:api_chat'))

    def test_staff_without_princeai_permission_is_not_admin(self):
        clerk = User.objects.create_user('clerk', 'clerk@example.com', PASSWORD, phone='', is_staff=True)
        self.client.force_login(clerk)
        self.assertEqual(self.client.get(reverse('princeai:chat')).status_code, 403)
        self.assertEqual(self.client.get(reverse('princeai:api_users')).status_code, 403)

    def test_api_me_roles(self):
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(reverse('princeai:api_me')).json()['role'], 'admin')
        self.client.force_login(self.member)
        self.assertEqual(self.client.get(reverse('princeai:api_me')).json()['role'], 'user')

    def test_api_requires_login(self):
        self.assertEqual(self.client.get(reverse('princeai:api_me')).status_code, 401)
        self.assertEqual(self.post_json('princeai:api_chat', {'messages': []}).status_code, 401)

    # ---------- Chat ----------

    def set_key(self, key='test-key', model_name='gemini-3-flash-preview'):
        s = PrinceAISettings.load()
        s.set_api_key(key)
        s.model_name = model_name
        s.save()

    def test_chat_streams_answer(self):
        self.set_key()
        self.client.force_login(self.member)
        fake = mock.Mock()
        fake.models.generate_content_stream.return_value = [FakeChunk('Hello'), FakeChunk(', world')]
        with mock.patch('princeai.views.gemini', return_value=fake):
            response = self.post_json('princeai:api_chat', {
                'mode': 'thinking',
                'messages': [
                    {'role': 'model', 'text': 'dropped: history must start with the user'},
                    {'role': 'user', 'text': 'Hi', 'images': ['data:image/png;base64,iVBORw0KGgo=']},
                ],
            })
            body = b''.join(response.streaming_content).decode()
        self.assertEqual(body, 'Hello, world')
        kwargs = fake.models.generate_content_stream.call_args.kwargs
        self.assertEqual(len(kwargs['contents']), 1)
        self.assertEqual(len(kwargs['contents'][0].parts), 2)  # image + text
        self.assertEqual(kwargs['config'].thinking_config.thinking_level.value, 'HIGH')

    def test_chat_without_key_explains_setup(self):
        self.client.force_login(self.member)
        response = self.post_json('princeai:api_chat', {'messages': [{'role': 'user', 'text': 'Hi'}]})
        self.assertIn('Django admin', b''.join(response.streaming_content).decode())

    def test_chat_uses_key_and_model_from_admin(self):
        self.set_key('admin-key', 'gemini-test-model')
        self.client.force_login(self.member)
        fake = mock.Mock()
        fake.models.generate_content_stream.return_value = [FakeChunk('OK')]
        with mock.patch('princeai.views.gemini', return_value=fake) as gemini:
            response = self.post_json('princeai:api_chat', {'messages': [{'role': 'user', 'text': 'Hi'}]})
            b''.join(response.streaming_content)
        gemini.assert_called_once_with('admin-key')
        self.assertEqual(fake.models.generate_content_stream.call_args.kwargs['model'], 'gemini-test-model')

    # ---------- Key in Django admin ----------

    def admin_change(self, data):
        superuser = User.objects.filter(username='root').first() or \
            User.objects.create_superuser('root', 'root@example.com', PASSWORD, phone='')
        self.client.force_login(superuser)
        url = reverse('admin:princeai_princeaisettings_change', args=[PrinceAISettings.load().pk])
        with mock.patch('princeai.admin.check_key', return_value=None):
            return self.client.post(url, {'model_name': 'gemini-3-flash-preview', **data}, follow=True)

    def test_admin_sets_new_key_and_never_shows_it(self):
        response = self.admin_change({'new_api_key': 'AQ.secret-key-1234'})
        saved = PrinceAISettings.load()
        self.assertEqual(saved.api_key(), 'AQ.secret-key-1234')
        self.assertTrue(saved.gemini_api_key.startswith('enc:'))  # в базе только шифр
        self.assertNotIn('secret-key', saved.gemini_api_key)
        self.assertNotContains(response, 'secret-key')
        self.assertContains(response, '••••1234')
        # и в истории изменений админки ключа тоже нет
        history = ' '.join(LogEntry.objects.values_list('change_message', flat=True))
        self.assertNotIn('secret-key', history)
        self.assertIn('Gemini API key', history)

    def test_admin_empty_field_keeps_key_and_remove_clears_it(self):
        self.set_key('old-key-9999')
        self.admin_change({'new_api_key': ''})
        self.assertEqual(PrinceAISettings.load().api_key(), 'old-key-9999')
        self.admin_change({'new_api_key': '', 'remove_key': 'on'})
        self.assertEqual(PrinceAISettings.load().api_key(), '')

    def test_key_cannot_be_read_with_another_secret_key(self):
        self.set_key('AQ.secret-key-1234')
        with override_settings(SECRET_KEY='a-completely-different-secret-key-for-this-test'):
            saved = PrinceAISettings.load()
            self.assertEqual(saved.api_key(), '')
            self.assertTrue(saved.key_unreadable())

    def test_old_plain_text_key_still_works(self):
        PrinceAISettings.objects.create(gemini_api_key='plain-old-key')
        self.assertEqual(PrinceAISettings.load().api_key(), 'plain-old-key')

    def test_chat_is_rate_limited_per_user(self):
        self.set_key()
        self.client.force_login(self.member)
        fake = mock.Mock()
        fake.models.generate_content_stream.return_value = [FakeChunk('OK')]
        message = {'messages': [{'role': 'user', 'text': 'Hi'}]}
        with mock.patch('princeai.views.gemini', return_value=fake), \
                mock.patch('princeai.views.RATE_LIMITS', ((60, 2, 'minute'),)):
            for _ in range(2):
                self.assertEqual(self.post_json('princeai:api_chat', message).status_code, 200)
            response = self.post_json('princeai:api_chat', message)
        self.assertEqual(response.status_code, 429)
        self.assertIn('2 messages this minute', response.json()['error'])

    def test_too_large_request_is_rejected(self):
        self.set_key()
        self.client.force_login(self.member)
        with mock.patch('princeai.views.MAX_CHAT_BODY', 100):
            response = self.post_json('princeai:api_chat', {'messages': [{'role': 'user', 'text': 'x' * 200}]})
        self.assertEqual(response.status_code, 413)
        self.client.force_login(self.admin)
        big = {'username': 'u' * 10, 'email': 'a@example.com', 'password': 'p' * 70_000}
        self.assertEqual(self.post_json('princeai:api_users', big).status_code, 413)

    def test_admin_list_opens_the_single_settings_page(self):
        superuser = User.objects.create_superuser('root', 'root@example.com', PASSWORD, phone='')
        self.client.force_login(superuser)
        response = self.client.get(reverse('admin:princeai_princeaisettings_changelist'))
        self.assertRedirects(response, reverse('admin:princeai_princeaisettings_change', args=[1]))

    def test_chat_rejects_outsider_and_empty(self):
        self.client.force_login(self.outsider)
        self.assertEqual(self.post_json('princeai:api_chat', {'messages': [{'role': 'user', 'text': 'Hi'}]}).status_code, 403)
        self.client.force_login(self.member)
        self.assertEqual(self.post_json('princeai:api_chat', {'messages': []}).status_code, 400)

    # ---------- Accounts ----------

    def test_only_admin_manages_accounts(self):
        self.client.force_login(self.member)
        self.assertEqual(self.client.get(reverse('princeai:api_users')).status_code, 403)
        self.assertEqual(self.post_json('princeai:api_users', {}).status_code, 403)

    def test_admin_lists_admins_and_members_only(self):
        self.client.force_login(self.admin)
        names = [u['username'] for u in self.client.get(reverse('princeai:api_users')).json()['users']]
        self.assertEqual(sorted(names), ['boss', 'member'])

    def test_admin_creates_account_that_can_log_in(self):
        self.client.force_login(self.admin)
        response = self.post_json('princeai:api_users', {'username': 'alex', 'email': 'alex@example.com', 'password': PASSWORD})
        self.assertEqual(response.status_code, 200)
        alex = User.objects.get(username='alex')
        self.assertTrue(alex.groups.filter(name=GROUP_NAME).exists())
        self.client.logout()
        self.assertTrue(self.client.login(username='alex', password=PASSWORD))
        self.assertEqual(self.client.get(reverse('princeai:chat')).status_code, 200)

    def test_create_account_validation(self):
        self.client.force_login(self.admin)
        cases = [
            ({'username': 'bad name!', 'email': 'a@example.com', 'password': PASSWORD}, 400),
            ({'username': 'MEMBER', 'email': 'a@example.com', 'password': PASSWORD}, 409),
            ({'username': 'alex', 'email': 'not-an-email', 'password': PASSWORD}, 400),
            ({'username': 'alex', 'email': 'Member@example.com', 'password': PASSWORD}, 409),
            ({'username': 'alex', 'email': 'a@example.com', 'password': '123'}, 400),
        ]
        for data, status in cases:
            with self.subTest(data=data):
                self.assertEqual(self.post_json('princeai:api_users', data).status_code, status)
        self.assertFalse(User.objects.filter(username='alex').exists())

    def test_admin_resets_member_password(self):
        self.client.force_login(self.admin)
        new_password = 'An0ther-good-pass'
        response = self.post_json('princeai:api_user_password', {'password': new_password}, self.member.pk)
        self.assertEqual(response.status_code, 200)
        self.member.refresh_from_db()
        self.assertTrue(self.member.check_password(new_password))

    def test_admin_removes_access_but_keeps_account(self):
        self.client.force_login(self.admin)
        self.assertEqual(self.post_json('princeai:api_user_revoke', {}, self.member.pk).status_code, 200)
        self.assertTrue(User.objects.filter(pk=self.member.pk).exists())
        self.assertFalse(self.member.groups.filter(name=GROUP_NAME).exists())

    def test_cannot_touch_users_outside_princeai(self):
        self.client.force_login(self.admin)
        self.assertEqual(self.post_json('princeai:api_user_revoke', {}, self.outsider.pk).status_code, 404)
        self.assertEqual(self.post_json('princeai:api_user_password', {'password': PASSWORD}, self.outsider.pk).status_code, 404)

    def test_csrf_is_enforced(self):
        client = self.client_class(enforce_csrf_checks=True)
        client.force_login(self.admin)
        response = client.post(reverse('princeai:api_users'), '{}', content_type='application/json')
        self.assertEqual(response.status_code, 403)
