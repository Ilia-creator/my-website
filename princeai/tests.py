import datetime
import io
import json
from types import SimpleNamespace
from unittest import mock

from pptx import Presentation as PptxFile

from django.contrib.admin.models import LogEntry
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from django.contrib import admin
from django.urls import include, path

from PIL import Image

from . import images, openai_compat, presentations, usage
from .models import GeminiUsage, Presentation, PresentationImage, PrinceAISettings
from .views import GROUP_NAME, access_group

# На сайте админка живёт на отдельном поддомене (mysite/admin_urls.py),
# поэтому в тестах подключаем её вместе с основными адресами
urlpatterns = [
    path('admin/', admin.site.urls),
    path('', include('mysite.urls')),
]

User = get_user_model()
PASSWORD = 'Sup3r-secret-pass'


def FakeChunk(text=None, call=None):
    # Похоже на кусок ответа Gemini: candidates[0].content.parts[*]
    part = SimpleNamespace(text=text, thought=False, function_call=call)
    return SimpleNamespace(candidates=[SimpleNamespace(content=SimpleNamespace(parts=[part]))])


def FakeCall(args, name='create_presentation'):
    return SimpleNamespace(name=name, args=args)


def read_events(response):
    body = b''.join(response.streaming_content).decode()
    return [json.loads(line) for line in body.splitlines() if line.strip()]


def answer_text(response):
    return ''.join(e['text'] for e in read_events(response) if e['type'] == 'text')


DECK = {
    'title': 'The Solar System', 'subtitle': 'For class 5', 'theme': 'ocean',
    'slides': [
        {'title': 'The Sun', 'bullets': ['A star', 'Very hot'], 'notes': 'Start with the Sun.'},
        {'title': 'Planets', 'bullets': ['Eight planets', 'Earth is third']},
    ],
}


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
        s.provider = 'gemini'  # эти тесты проверяют Gemini (стандартный провайдер теперь NVIDIA)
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
            body = answer_text(response)
        self.assertEqual(body, 'Hello, world')
        kwargs = fake.models.generate_content_stream.call_args.kwargs
        self.assertEqual(len(kwargs['contents']), 1)
        self.assertEqual(len(kwargs['contents'][0].parts), 2)  # image + text
        self.assertEqual(kwargs['config'].thinking_config.thinking_level.value, 'HIGH')

    def test_chat_without_key_explains_setup(self):
        self.client.force_login(self.member)
        response = self.post_json('princeai:api_chat', {'messages': [{'role': 'user', 'text': 'Hi'}]})
        self.assertIn('Django admin', answer_text(response))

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
            return self.client.post(url, {'model_name': 'gemini-3-flash-preview', 'daily_limit': '20', 'provider': 'gemini', **data}, follow=True)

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
        self.assertIn('API key', history)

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

    # ---------- Presentations ----------

    def make_deck_with_fake_gemini(self, args=DECK):
        self.set_key()
        self.client.force_login(self.member)
        fake = mock.Mock()
        # 1-й запрос: модель вызывает create_presentation; 2-й: пишет короткий ответ
        fake.models.generate_content_stream.side_effect = [
            [FakeChunk(call=FakeCall(args))],
            [FakeChunk('Here is your presentation!')],
        ]
        with mock.patch('princeai.views.gemini', return_value=fake):
            events = read_events(self.post_json('princeai:api_chat', {
                'messages': [{'role': 'user', 'text': 'Make slides about the Solar System'}],
            }))
        return events, fake

    def test_chat_creates_presentation(self):
        events, fake = self.make_deck_with_fake_gemini()
        self.assertEqual([e['type'] for e in events], ['status', 'presentation', 'text'])
        deck_event = events[1]
        self.assertEqual(deck_event['title'], 'The Solar System')
        self.assertEqual(deck_event['theme'], 'ocean')
        self.assertEqual(len(deck_event['slides']), 2)

        deck = Presentation.objects.get(pk=deck_event['id'])
        self.assertEqual(deck.user, self.member)
        self.assertEqual(len(PptxFile(io.BytesIO(bytes(deck.file))).slides), 3)  # титульный + 2

        # Во втором запросе модель получает результат и уже не может вызывать функции
        second = fake.models.generate_content_stream.call_args_list[1].kwargs
        self.assertEqual(second['config'].tool_config.function_calling_config.mode.value, 'NONE')
        result = second['contents'][-1].parts[0].function_response
        self.assertEqual(result.response['status'], 'created')
        self.assertEqual(result.response['slides'], 3)

    def test_bad_presentation_data_is_reported_to_the_model(self):
        events, fake = self.make_deck_with_fake_gemini({'title': 'Empty', 'slides': []})
        self.assertNotIn('presentation', [e['type'] for e in events])
        self.assertFalse(Presentation.objects.exists())
        result = fake.models.generate_content_stream.call_args_list[1].kwargs['contents'][-1].parts[0].function_response
        self.assertIn('no slides', result.response['error'])

    def test_only_the_author_can_download(self):
        events, _ = self.make_deck_with_fake_gemini()
        url = events[1]['download_url']

        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'],
                         'application/vnd.openxmlformats-officedocument.presentationml.presentation')
        self.assertIn('The_Solar_System.pptx', response['Content-Disposition'])
        self.assertEqual(len(PptxFile(io.BytesIO(response.content)).slides), 3)

        other = User.objects.create_user('other', 'other@example.com', PASSWORD, phone='')
        other.groups.add(access_group())
        self.client.force_login(other)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get(url).status_code, 401)

    def test_old_presentations_are_removed(self):
        with mock.patch.object(Presentation, 'KEEP_PER_USER', 2):
            for i in range(3):
                Presentation.objects.create(user=self.member, title=f'Deck {i}', spec={}, file=b'x')
                Presentation.remove_old(self.member)
        self.assertEqual(sorted(Presentation.objects.values_list('title', flat=True)), ['Deck 1', 'Deck 2'])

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


class PresentationSpecTests(TestCase):
    def test_clean_spec_limits_and_defaults(self):
        spec = presentations.clean_spec({
            'title': '  Big   title ', 'theme': 'neon',
            'slides': [{'title': f'S{i}', 'bullets': ['b'] * 20} for i in range(30)] + ['junk'],
        })
        self.assertEqual(spec['title'], 'Big title')
        self.assertEqual(spec['theme'], presentations.DEFAULT_THEME)
        self.assertEqual(len(spec['slides']), presentations.MAX_SLIDES)
        self.assertEqual(len(spec['slides'][0]['bullets']), presentations.MAX_BULLETS)

    def test_clean_spec_needs_slides(self):
        with self.assertRaises(ValueError):
            presentations.clean_spec({'title': 'x', 'slides': [{'title': '', 'bullets': []}]})

    def test_every_theme_builds_a_valid_file(self):
        for theme in presentations.THEMES:
            with self.subTest(theme=theme):
                data = presentations.build_pptx(presentations.clean_spec({**DECK, 'theme': theme}))
                deck = PptxFile(io.BytesIO(data))
                self.assertEqual(len(deck.slides), 3)
                self.assertEqual(deck.slides[1].notes_slide.notes_text_frame.text, 'Start with the Sun.')

    def test_filename_is_safe(self):
        self.assertEqual(presentations.filename({'title': '../../etc/passwd'}), 'etcpasswd.pptx')
        self.assertEqual(presentations.filename({'title': 'Солнечная система'}), 'Солнечная_система.pptx')


def jpeg_bytes(width=40, height=30, fmt='JPEG'):
    out = io.BytesIO()
    Image.new('RGB', (width, height), (200, 80, 40)).save(out, fmt)
    return out.getvalue()


FOUND = {'title': 'Saturn', 'thumb': 'https://upload.wikimedia.org/saturn.jpg',
         'page': 'https://commons.wikimedia.org/wiki/File:Saturn.jpg', 'author': 'NASA',
         'license': 'Public domain', 'credit': 'Saturn — NASA, Public domain (Wikimedia Commons)'}


@override_settings(ROOT_URLCONF='princeai.tests')
class ImageTests(TestCase):
    def setUp(self):
        cache.clear()
        images._cache.clear()
        self.member = User.objects.create_user('member', 'member@example.com', PASSWORD, phone='')
        self.member.groups.add(access_group())
        s = PrinceAISettings.load()
        s.provider = 'gemini'
        s.set_api_key('test-key')
        s.save()
        self.client.force_login(self.member)

    def post_json(self, data):
        return self.client.post(reverse('princeai:api_chat'), json.dumps(data), content_type='application/json')

    def chat_with_call(self, call):
        fake = mock.Mock()
        fake.models.generate_content_stream.side_effect = [[FakeChunk(call=call)], [FakeChunk('Done!')]]
        with mock.patch('princeai.views.gemini', return_value=fake):
            events = read_events(self.post_json({'messages': [{'role': 'user', 'text': 'Hi'}]}))
        return events, fake

    # ---------- Search ----------

    def test_search_keeps_safe_wikimedia_pictures_only(self):
        def page(i, title, thumb, mime='image/jpeg', categories=''):
            return {'index': i, 'title': f'File:{title}.jpg', 'imageinfo': [{
                'thumburl': thumb, 'mime': mime,
                'descriptionurl': f'https://commons.wikimedia.org/wiki/File:{title}.jpg',
                'extmetadata': {'Artist': {'value': '<a href="//x">NASA</a>'},
                                'LicenseShortName': {'value': 'CC BY 4.0'},
                                'Categories': {'value': categories}},
            }]}
        api = {'query': {'pages': {
            '1': page(1, 'Saturn', 'https://upload.wikimedia.org/a.jpg'),
            '2': page(2, 'Elsewhere', 'https://evil.example.com/b.jpg'),
            '3': page(3, 'Animation', 'https://upload.wikimedia.org/c.gif', mime='image/gif'),
            '4': page(4, 'Nude study', 'https://upload.wikimedia.org/d.jpg'),
            '5': page(5, 'Statue', 'https://upload.wikimedia.org/e.jpg', categories='Nudity in art'),
        }}}
        with mock.patch('princeai.images.requests.get', return_value=mock.Mock(json=lambda: api)) as get:
            found = images.search('Saturn', 6)
        self.assertEqual([f['title'] for f in found], ['Saturn'])
        self.assertEqual(found[0]['credit'], 'Saturn — NASA, CC BY 4.0 (Wikimedia Commons)')
        self.assertIn('-nude', get.call_args.kwargs['params']['gsrsearch'])

    def test_unsafe_query_is_not_sent(self):
        with mock.patch('princeai.images.requests.get') as get:
            self.assertEqual(images.search('naked people'), [])
        get.assert_not_called()

    # ---------- Download ----------

    def fake_download(self, body):
        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.iter_content.return_value = [body]
        return mock.patch('princeai.images.requests.get', return_value=response)

    def test_download_only_from_wikimedia_and_converts_to_jpeg(self):
        with self.assertRaises(images.ImageError):
            images.download('https://example.com/a.png')
        with self.assertRaises(images.ImageError):
            images.download('http://upload.wikimedia.org/a.png')  # без https нельзя
        with self.fake_download(jpeg_bytes(3000, 1500, 'PNG')):
            data, width, height = images.download('https://upload.wikimedia.org/a.png')
        self.assertTrue(data.startswith(b'\xff\xd8'))  # JPEG
        self.assertEqual((width, height), (images.MAX_SIDE, images.MAX_SIDE // 2))

    def test_download_rejects_non_images_and_huge_files(self):
        with self.fake_download(b'<html>not an image</html>'), self.assertRaises(images.ImageError):
            images.download('https://upload.wikimedia.org/a.jpg')
        with self.fake_download(b'x' * (images.MAX_DOWNLOAD + 1)), self.assertRaises(images.ImageError):
            images.download('https://upload.wikimedia.org/a.jpg')

    # ---------- In the chat ----------

    def test_search_images_shows_a_gallery(self):
        with mock.patch('princeai.images.search', return_value=[FOUND]):
            events, fake = self.chat_with_call(FakeCall({'query': 'Saturn'}, name='search_images'))
        self.assertEqual([e['type'] for e in events], ['status', 'images', 'text'])
        self.assertEqual(events[0]['label'], 'Searching for images')
        self.assertEqual(events[1]['images'][0]['thumb'], FOUND['thumb'])
        second = fake.models.generate_content_stream.call_args_list[1].kwargs
        self.assertEqual(second['contents'][-1].parts[0].function_response.response['titles'], ['Saturn'])

    def test_presentation_gets_pictures(self):
        deck_args = {**DECK, 'slides': [{**DECK['slides'][0], 'image_query': 'Sun photo'}, DECK['slides'][1]]}
        with mock.patch('princeai.images.find_image', return_value=(FOUND, jpeg_bytes(), 40, 30)) as find:
            events, _ = self.chat_with_call(FakeCall(deck_args))
        find.assert_called_once_with('Sun photo')
        self.assertEqual(events[0]['label'], 'Creating presentation and finding pictures')
        deck_event = events[1]
        image = deck_event['slides'][0]['image']
        self.assertEqual(image['credit'], FOUND['credit'])
        self.assertNotIn('image', deck_event['slides'][1])

        # Картинка есть в .pptx, а для превью она доступна только автору
        deck = Presentation.objects.get(pk=deck_event['id'])
        shapes = PptxFile(io.BytesIO(bytes(deck.file))).slides[1].shapes
        self.assertEqual(len([s for s in shapes if s.shape_type == 13]), 1)  # 13 = picture
        response = self.client.get(image['url'])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'image/jpeg')
        other = User.objects.create_user('other', 'other@example.com', PASSWORD, phone='')
        other.groups.add(access_group())
        self.client.force_login(other)
        self.assertEqual(self.client.get(image['url']).status_code, 404)
        self.assertEqual(PresentationImage.objects.count(), 1)

    def test_admin_switch_turns_image_search_off(self):
        PrinceAISettings.objects.filter(pk=1).update(image_search_enabled=False)
        with mock.patch('princeai.images.search') as search:
            events, fake = self.chat_with_call(FakeCall({'query': 'Saturn'}, name='search_images'))
        search.assert_not_called()
        self.assertNotIn('images', [e['type'] for e in events])
        config = fake.models.generate_content_stream.call_args_list[0].kwargs['config']
        declarations = config.tools[0].function_declarations
        self.assertEqual([d.name for d in declarations], ['create_presentation'])
        slide_schema = declarations[0].parameters_json_schema['properties']['slides']['items']['properties']
        self.assertNotIn('image_query', slide_schema)


def quota_error(daily=True, retry='3600s', limit='20'):
    from google.genai import errors
    quota_id = 'GenerateRequestsPerDayPerProjectPerModel-FreeTier' if daily else 'GenerateRequestsPerMinute'
    return errors.ClientError(429, {'error': {'code': 429, 'message': 'quota', 'status': 'RESOURCE_EXHAUSTED', 'details': [
        {'@type': 'type.googleapis.com/google.rpc.QuotaFailure',
         'violations': [{'quotaId': quota_id, 'quotaValue': limit}]},
        {'@type': 'type.googleapis.com/google.rpc.RetryInfo', 'retryDelay': retry},
    ]}})


@override_settings(ROOT_URLCONF='princeai.tests')
class UsageTests(TestCase):
    def setUp(self):
        cache.clear()
        self.root = User.objects.create_superuser('root', 'root@example.com', PASSWORD, phone='')
        self.member = User.objects.create_user('member', 'member@example.com', PASSWORD, phone='')
        self.member.groups.add(access_group())
        s = PrinceAISettings.load()
        s.provider = 'gemini'
        s.set_api_key('test-key')
        s.save()

    def chat(self, user, responses):
        self.client.force_login(user)
        fake = mock.Mock()
        fake.models.generate_content_stream.side_effect = responses
        with mock.patch('princeai.views.gemini', return_value=fake):
            response = self.client.post(reverse('princeai:api_chat'), json.dumps(
                {'messages': [{'role': 'user', 'text': 'Hi'}]}), content_type='application/json')
            return answer_text(response)

    def summary(self):
        self.client.force_login(self.root)
        return self.client.get(reverse('princeai:api_usage')).json()

    def test_every_gemini_request_is_counted_with_tokens(self):
        last = FakeChunk('Hello')
        last.usage_metadata = SimpleNamespace(total_token_count=120)
        self.chat(self.member, [[last]])
        # Презентация: 2 запроса (вызов функции + короткий ответ)
        self.chat(self.member, [[FakeChunk(call=FakeCall(DECK))], [FakeChunk('Here it is')]])
        data = self.summary()
        self.assertEqual(data['used'], 3)
        self.assertEqual(data['remaining'], 17)
        self.assertEqual(data['limit'], 20)
        self.assertEqual(data['tokens'], 120)
        self.assertEqual(data['history'][-1]['requests'], 3)
        self.assertEqual(len(data['history']), 7)

    def test_only_admins_see_usage(self):
        self.client.force_login(self.member)
        self.assertEqual(self.client.get(reverse('princeai:api_usage')).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get(reverse('princeai:api_usage')).status_code, 401)

    def test_daily_limit_from_google_is_remembered(self):
        text = self.chat(self.member, [quota_error(daily=True, retry='7200s')])
        self.assertIn('used up today', text)
        self.assertIn('about 2 hours', text)
        data = self.summary()
        self.assertEqual(data['remaining'], 0)
        self.assertEqual(data['limit_reported'], 20)
        self.assertIsNotNone(data['blocked_until'])

    def test_minute_limit_is_not_a_daily_block(self):
        text = self.chat(self.member, [quota_error(daily=False, retry='30s')])
        self.assertIn('wait a minute', text)
        data = self.summary()
        self.assertIsNone(data['limit_reported'])
        self.assertEqual(data['remaining'], 19)

    def test_day_changes_at_midnight_pacific(self):
        before = datetime.datetime(2026, 10, 19, 6, 59, tzinfo=datetime.timezone.utc)  # 23:59 в Калифорнии
        after = datetime.datetime(2026, 10, 19, 7, 1, tzinfo=datetime.timezone.utc)    # 00:01
        with mock.patch('princeai.usage.timezone.now', return_value=before):
            usage.count_request()
            self.assertEqual(usage.today(), datetime.date(2026, 10, 18))
        with mock.patch('princeai.usage.timezone.now', return_value=after):
            usage.count_request()
            usage.count_request()
            self.assertEqual(usage.today(), datetime.date(2026, 10, 19))
            self.assertEqual(usage.next_reset().astimezone(datetime.timezone.utc),
                             datetime.datetime(2026, 10, 20, 7, 0, tzinfo=datetime.timezone.utc))
        self.assertEqual(dict(GeminiUsage.objects.values_list('day', 'requests')),
                         {datetime.date(2026, 10, 18): 1, datetime.date(2026, 10, 19): 2})

    def test_admin_page_shows_usage_and_limit_can_be_changed(self):
        usage.count_request()
        self.client.force_login(self.root)
        url = reverse('admin:princeai_princeaisettings_change', args=[1])
        self.assertContains(self.client.get(url), '1 of 20 requests — 19 left')
        with mock.patch('princeai.admin.check_key', return_value=None):
            self.client.post(url, {'model_name': 'gemini-3-flash-preview', 'image_search_enabled': 'on',
                                   'daily_limit': '250', 'provider': 'gemini'})
        self.assertEqual(self.summary()['remaining'], 249)


def sse_response(lines, status=200, body=None, headers=None):
    response = mock.MagicMock()
    response.__enter__.return_value = response
    response.status_code = status
    response.iter_lines.return_value = lines
    response.json.return_value = body or {}
    response.headers = headers or {}
    response.reason = 'Error'
    return response


def sse(obj):
    return 'data: ' + json.dumps(obj)


PNG = 'data:image/png;base64,iVBORw0KGgo='


class OpenAICompatClientTests(TestCase):
    def test_base_url_defaults_to_the_provider(self):
        self.assertEqual(openai_compat.base_url_for('openrouter', ''), 'https://openrouter.ai/api/v1')
        self.assertEqual(openai_compat.base_url_for('groq', ''), 'https://api.groq.com/openai/v1')
        self.assertEqual(openai_compat.base_url_for('openrouter', 'https://openrouter.ai'), 'https://openrouter.ai/api/v1')
        # Стандартный адрес другого сервиса не мешает при смене провайдера
        self.assertEqual(openai_compat.base_url_for('groq', 'https://openrouter.ai/api/v1/'), 'https://api.groq.com/openai/v1')
        self.assertEqual(openai_compat.base_url_for('groq', 'https://my-proxy.example/v1'), 'https://my-proxy.example/v1')

    def test_history_becomes_openai_messages(self):
        messages = openai_compat.to_messages('SYSTEM', [
            {'role': 'model', 'text': 'dropped: history must start with the user'},
            {'role': 'user', 'text': 'What is this?', 'images': [PNG, 'data:text/html;base64,PGI+']},
            {'role': 'model', 'text': 'A picture.', 'images': [PNG]},
            {'role': 'user', 'text': 'Thanks'},
            {'role': 'user', 'text': 'And more'},
        ], max_history=40, max_images=4)
        self.assertEqual([m['role'] for m in messages], ['system', 'user', 'assistant', 'user'])
        self.assertEqual([p['type'] for p in messages[1]['content']], ['image_url', 'text'])  # html отброшен
        self.assertEqual(messages[2]['content'], 'A picture.')       # у ответа — просто текст
        self.assertEqual(messages[3]['content'], 'Thanks\n\nAnd more')  # склеены, без картинок — строкой

    def test_stream_gives_text_tool_calls_usage_and_limits(self):
        lines = [
            ': OPENROUTER PROCESSING', '',
            sse({'choices': [{'delta': {'content': 'Let me '}}]}),
            sse({'choices': [{'delta': {'content': 'build it.'}}]}),
            sse({'choices': [{'delta': {'tool_calls': [{'index': 0, 'id': 'call_1', 'function': {
                'name': 'create_presentation', 'arguments': '{"title": "Ca'}}]}}]}),
            sse({'choices': [{'delta': {'tool_calls': [{'index': 0, 'function': {'arguments': 'ts", "slides": []}'}}]}}]}),
            sse({'choices': [{'delta': {}, 'finish_reason': 'tool_calls'}], 'x_groq': {'usage': {'total_tokens': 321}}}),
            'data: [DONE]',
        ]
        headers = {'x-ratelimit-limit-requests': '1000', 'x-ratelimit-remaining-requests': '998'}
        with mock.patch('princeai.openai_compat.requests.post', return_value=sse_response(lines, headers=headers)) as post:
            out = list(openai_compat.stream_chat('groq', '', 'gsk-test', 'openai/gpt-oss-120b', [{'role': 'user', 'content': 'x'}],
                                                 tools=[{'type': 'function'}], tool_choice='auto', effort='high'))
        self.assertEqual(out, [
            ('limits', {'limit': 1000, 'remaining': 998}),
            ('text', 'Let me '), ('text', 'build it.'), ('usage', 321),
            ('tool_calls', [{'id': 'call_1', 'name': 'create_presentation', 'arguments': '{"title": "Cats", "slides": []}'}]),
        ])
        args, kwargs = post.call_args
        self.assertEqual(args[0], 'https://api.groq.com/openai/v1/chat/completions')
        self.assertEqual(kwargs['headers']['Authorization'], 'Bearer gsk-test')
        self.assertEqual(kwargs['json']['reasoning_effort'], 'high')      # у Groq свой параметр «думания»
        self.assertFalse(kwargs['json']['include_reasoning'])
        self.assertEqual(kwargs['json']['stream_options'], {'include_usage': True})

    def test_stream_is_read_as_utf8(self):
        response = sse_response([sse({'choices': [{'delta': {'content': 'I’m PrinceAI — привет'}}]})])
        with mock.patch('princeai.openai_compat.requests.post', return_value=response):
            out = list(openai_compat.stream_chat('groq', '', 'k', 'm', [{'role': 'user', 'content': 'x'}]))
        self.assertEqual(response.encoding, 'utf-8')  # Groq не присылает charset — задаём сами
        self.assertEqual(out, [('text', 'I’m PrinceAI — привет')])

    def test_openrouter_uses_its_reasoning_format(self):
        with mock.patch('princeai.openai_compat.requests.post', return_value=sse_response(['data: [DONE]'])) as post:
            list(openai_compat.stream_chat('openrouter', '', 'k', 'm', [{'role': 'user', 'content': 'x'}], effort='low'))
        body = post.call_args.kwargs['json']
        self.assertEqual(body['reasoning'], {'effort': 'low', 'exclude': True})
        self.assertNotIn('reasoning_effort', body)

    def test_retries_without_reasoning_and_without_pictures(self):
        refused = [sse_response([], status=400, body={'error': {'message': 'reasoning_effort is not supported'}}),
                   sse_response([], status=400, body={'error': {'message': 'messages[0].content must be a string'}}),
                   sse_response([sse({'choices': [{'delta': {'content': 'I cannot see pictures.'}}]})])]
        messages = [{'role': 'user', 'content': [{'type': 'image_url', 'image_url': {'url': PNG}},
                                                 {'type': 'text', 'text': 'What is this?'}]}]
        with mock.patch('princeai.openai_compat.requests.post', side_effect=refused) as post:
            out = list(openai_compat.stream_chat('groq', '', 'k', 'm', messages, effort='low'))
        self.assertEqual(out, [('text', 'I cannot see pictures.')])
        bodies = [c.kwargs['json'] for c in post.call_args_list]
        self.assertIn('reasoning_effort', bodies[0])
        self.assertNotIn('reasoning_effort', bodies[1])
        last = bodies[2]['messages'][0]['content']
        self.assertIsInstance(last, str)
        self.assertIn('cannot see pictures', last)

    def test_errors_before_and_during_the_stream(self):
        bad_key = sse_response([], status=401, body={'error': {'message': 'Invalid API Key'}})
        with mock.patch('princeai.openai_compat.requests.post', return_value=bad_key):
            with self.assertRaises(openai_compat.ApiError) as error:
                list(openai_compat.stream_chat('groq', '', 'k', 'm', []))
        self.assertEqual(error.exception.status, 401)
        limited = sse_response([], status=429, body={'error': {'message': 'Rate limit'}}, headers={'retry-after': '30'})
        with mock.patch('princeai.openai_compat.requests.post', return_value=limited):
            with self.assertRaises(openai_compat.ApiError) as error:
                list(openai_compat.stream_chat('groq', '', 'k', 'm', []))
        self.assertIsNotNone(error.exception.reset_at)
        broken = sse_response([sse({'choices': [{'delta': {'content': 'Hi'}}]}),
                               sse({'error': {'code': 502, 'message': 'Provider disconnected'}})])
        with mock.patch('princeai.openai_compat.requests.post', return_value=broken):
            with self.assertRaises(openai_compat.ApiError) as error:
                list(openai_compat.stream_chat('openrouter', '', 'k', 'm', []))
        self.assertEqual(error.exception.status, 502)

    def test_check_groq_key_and_model(self):
        models = sse_response([], body={'data': [{'id': 'openai/gpt-oss-120b'}]})
        with mock.patch('princeai.openai_compat.requests.get', return_value=models) as get:
            self.assertEqual(openai_compat.check('groq', '', 'gsk-k', 'openai/gpt-oss-120b'), (None, [], ''))
            self.assertIn('not found', openai_compat.check('groq', '', 'gsk-k', 'nope')[0])
        self.assertEqual(get.call_args.args[0], 'https://api.groq.com/openai/v1/models')
        self.assertEqual(get.call_args.kwargs['headers']['Authorization'], 'Bearer gsk-k')
        with mock.patch('princeai.openai_compat.requests.get', return_value=sse_response([], status=401)):
            self.assertEqual(openai_compat.check('groq', '', 'bad', 'm')[0], 'Groq rejected the key')


@override_settings(ROOT_URLCONF='princeai.tests')
class OpenAICompatChatTests(TestCase):
    def setUp(self):
        cache.clear()
        openai_compat._key_cache.clear()
        self.root = User.objects.create_superuser('root', 'root@example.com', PASSWORD, phone='')
        self.member = User.objects.create_user('member', 'member@example.com', PASSWORD, phone='')
        self.member.groups.add(access_group())
        self.use('groq', 'openai/gpt-oss-120b', 'gsk-test')

    def use(self, provider, model, key):
        s = PrinceAISettings.load()
        s.provider, s.model_name = provider, model
        s.set_api_key(key)
        s.save()

    def chat(self, rounds):
        self.client.force_login(self.member)
        calls = []

        def fake_stream(*args):
            calls.append(args)
            yield from rounds.pop(0)
        with mock.patch('princeai.openai_compat.stream_chat', side_effect=fake_stream):
            response = self.client.post(reverse('princeai:api_chat'), json.dumps(
                {'messages': [{'role': 'user', 'text': 'Make slides about the Solar System'}]}),
                content_type='application/json')
            return read_events(response), calls

    def test_simple_answer_with_groq(self):
        events, calls = self.chat([[('limits', {'limit': 1000, 'remaining': 997}), ('text', 'Hello'), ('usage', 50)]])
        self.assertEqual(events, [{'type': 'text', 'text': 'Hello'}])
        provider, base_url, key, model, messages, tools, tool_choice, effort = calls[0]
        self.assertEqual((provider, key, model, tool_choice, effort), ('groq', 'gsk-test', 'openai/gpt-oss-120b', 'auto', 'low'))
        self.assertEqual(messages[0]['role'], 'system')
        self.assertIn('create_presentation', [t['function']['name'] for t in tools])
        row = GeminiUsage.objects.get()
        self.assertEqual((row.tokens, row.limit_reported, row.remaining_reported), (50, 1000, 997))

    def test_presentation_through_openrouter(self):
        self.use('openrouter', 'nvidia/nemotron-3.5-super-vl:free', 'sk-or-v1-test')
        call = {'id': 'call_9', 'name': 'create_presentation', 'arguments': json.dumps(DECK)}
        events, calls = self.chat([[('tool_calls', [call])], [('text', 'Here it is!')]])
        self.assertEqual([e['type'] for e in events], ['status', 'presentation', 'text'])
        self.assertTrue(Presentation.objects.filter(user=self.member, title='The Solar System').exists())
        messages, tool_choice = calls[1][4], calls[1][6]
        self.assertEqual(tool_choice, 'none')  # второй запрос — только короткий ответ
        self.assertEqual(messages[-2]['tool_calls'][0]['id'], 'call_9')
        self.assertEqual(messages[-1]['role'], 'tool')
        self.assertEqual(json.loads(messages[-1]['content'])['status'], 'created')
        self.assertEqual(GeminiUsage.objects.get().requests, 2)

    def test_errors_are_explained(self):
        def failing(status):
            def stream(*args):
                raise openai_compat.ApiError(status, 'nope')
                yield  # noqa: делает функцию генератором
            return stream
        for status, text in ((401, 'rejected the API key'), (402, 'no credits'), (429, 'request limit')):
            with self.subTest(status=status), mock.patch('princeai.openai_compat.stream_chat', side_effect=failing(status)):
                self.client.force_login(self.member)
                response = self.client.post(reverse('princeai:api_chat'), json.dumps(
                    {'messages': [{'role': 'user', 'text': 'Hi'}]}), content_type='application/json')
                self.assertIn(text, answer_text(response))
        self.assertIsNotNone(GeminiUsage.objects.get().blocked_until)

    def summary(self):
        self.client.force_login(self.root)
        return self.client.get(reverse('princeai:api_usage')).json()

    def test_usage_from_groq_headers(self):
        data = self.summary()
        self.assertEqual((data['source'], data['remaining']), ('site', 1000))
        self.assertIn('first message', data['note'])
        usage.record_reported(1000, 940)
        data = self.summary()
        self.assertEqual((data['source'], data['provider'], data['used'], data['remaining']), ('service', 'Groq', 60, 940))
        self.assertIsNone(data['resets_at'])

    def test_usage_from_openrouter(self):
        self.use('openrouter', 'm', 'sk-or-v1-test')
        info = {'free_model_daily_requests': {'used': 7, 'limit': 50, 'remaining': 43}}
        with mock.patch('princeai.openai_compat.key_info', return_value=info):
            data = self.summary()
        self.assertEqual((data['source'], data['used'], data['limit'], data['remaining']), ('service', 7, 50, 43))
        self.assertTrue(data['resets_at'].endswith('+00:00'))  # сброс в полночь UTC

    def test_admin_switches_to_groq(self):
        self.client.force_login(self.root)
        url = reverse('admin:princeai_princeaisettings_change', args=[1])
        form = {'provider': 'groq', 'base_url': '', 'daily_limit': '20',
                'model_name': 'openai/gpt-oss-120b', 'image_search_enabled': 'on'}
        with mock.patch('princeai.openai_compat.check', return_value=(None, [], '')) as check:
            response = self.client.post(url, {**form, 'new_api_key': 'gsk_new-key-1234'}, follow=True)
        check.assert_called_once_with('groq', '', 'gsk_new-key-1234', 'openai/gpt-oss-120b')
        self.assertContains(response, 'Groq key ••••1234 works with openai/gpt-oss-120b')
        self.assertNotContains(response, 'gsk_new-key')
        # Стандартный адрес сохраняется пустым, чужой http — нельзя
        with mock.patch('princeai.openai_compat.check', return_value=(None, [], '')):
            self.client.post(url, {**form, 'base_url': 'https://api.groq.com/openai/v1/'})
        self.assertEqual(PrinceAISettings.load().base_url, '')
        response = self.client.post(url, {**form, 'base_url': 'http://evil.example.com'})
        self.assertContains(response, 'Use an https:// address')


@override_settings(ROOT_URLCONF='princeai.tests')
class LocalAITests(TestCase):
    def setUp(self):
        cache.clear()
        self.root = User.objects.create_superuser('root', 'root@example.com', PASSWORD, phone='')
        self.member = User.objects.create_user('member', 'member@example.com', PASSWORD, phone='')
        self.member.groups.add(access_group())
        s = PrinceAISettings.load()
        s.provider, s.base_url, s.model_name = 'local', '', 'qwen2.5-coder-7b-instruct'
        s.set_api_key('')
        s.save()

    def chat(self, stream):
        self.client.force_login(self.member)
        with mock.patch('princeai.openai_compat.stream_chat', side_effect=stream) as fake:
            response = self.client.post(reverse('princeai:api_chat'), json.dumps(
                {'messages': [{'role': 'user', 'text': 'Make a presentation about cats'}]}), content_type='application/json')
            return answer_text(response), fake

    def test_local_model_needs_no_key_and_gets_no_functions(self):
        def stream(*args):
            yield 'text', 'Slide 1: Cats'
        text, fake = self.chat(stream)
        self.assertEqual(text, 'Slide 1: Cats')
        provider, base_url, key, model, messages, tools, tool_choice, effort = fake.call_args.args
        self.assertEqual((provider, key, model), ('local', '', 'qwen2.5-coder-7b-instruct'))
        self.assertEqual(tools, [])  # презентации и картинки выключены
        self.assertIn('write the slides as text', messages[0]['content'])
        self.assertEqual(fake.call_count, 1)

    def test_server_not_running_is_explained(self):
        def stream(*args):
            raise openai_compat.ApiError(0, 'could not reach the AI service (ConnectionError)')
            yield  # noqa: делает функцию генератором
        text, _ = self.chat(stream)
        self.assertIn('local AI server is not running', text)

    def test_request_goes_to_lm_studio_without_key(self):
        with mock.patch('princeai.openai_compat.requests.post', return_value=sse_response(['data: [DONE]'])) as post:
            list(openai_compat.stream_chat('local', '', '', 'qwen2.5-coder-7b-instruct',
                                           [{'role': 'user', 'content': 'hi'}], effort='high'))
        args, kwargs = post.call_args
        self.assertEqual(args[0], 'http://127.0.0.1:1234/v1/chat/completions')
        self.assertNotIn('Authorization', kwargs['headers'])
        self.assertNotIn('reasoning', kwargs['json'])
        self.assertNotIn('reasoning_effort', kwargs['json'])

    def test_usage_has_no_limit(self):
        self.client.force_login(self.root)
        data = self.client.get(reverse('princeai:api_usage')).json()
        self.assertEqual(data['source'], 'unlimited')

    def admin_save(self, base_url, **extra):
        self.client.force_login(self.root)
        url = reverse('admin:princeai_princeaisettings_change', args=[1])
        form = {'provider': 'local', 'base_url': base_url, 'daily_limit': '20',
                'model_name': 'qwen2.5-coder-7b-instruct', 'image_search_enabled': 'on', **extra}
        return self.client.post(url, form, follow=True)

    def test_admin_allows_http_only_on_this_computer(self):
        models = sse_response([], body={'data': [{'id': 'qwen2.5-coder-7b-instruct'}]})
        with mock.patch('princeai.openai_compat.requests.get', return_value=models) as get:
            response = self.admin_save('http://127.0.0.1:1234/v1/')
        self.assertContains(response, 'Local AI at http://127.0.0.1:1234/v1 works with qwen2.5-coder-7b-instruct')
        self.assertEqual(PrinceAISettings.load().base_url, '')  # стандартный адрес LM Studio хранится пустым
        self.assertEqual(get.call_args.args[0], 'http://127.0.0.1:1234/v1/models')

        with mock.patch('princeai.openai_compat.requests.get', return_value=models):
            self.admin_save('http://localhost:11434/v1')  # Ollama — свой адрес сохраняется
        self.assertEqual(PrinceAISettings.load().base_url, 'http://localhost:11434/v1')

        response = self.admin_save('http://192.168.1.20:1234/v1')
        self.assertContains(response, 'http:// is allowed only for this computer')

    def test_admin_says_when_server_is_off(self):
        with mock.patch('princeai.openai_compat.requests.get', side_effect=openai_compat.requests.ConnectionError()):
            response = self.admin_save('')
        self.assertContains(response, 'local AI server is not running')


class NvidiaTests(TestCase):
    def body_for(self, effort):
        with mock.patch('princeai.openai_compat.requests.post', return_value=sse_response(['data: [DONE]'])) as post:
            list(openai_compat.stream_chat('nvidia', '', 'nvapi-test', 'nvidia/nemotron-3.5-super-vl-120b-a12b',
                                           [{'role': 'user', 'content': 'hi'}], effort=effort))
        args, kwargs = post.call_args
        self.assertEqual(args[0], 'https://integrate.api.nvidia.com/v1/chat/completions')
        self.assertEqual(kwargs['headers']['Authorization'], 'Bearer nvapi-test')
        return kwargs['json']

    def test_thinking_mode_turns_on_nemotron_thinking(self):
        self.assertEqual(self.body_for('high')['chat_template_kwargs'], {'enable_thinking': True})
        self.assertEqual(self.body_for('low')['chat_template_kwargs'], {'enable_thinking': False})

    def test_thoughts_do_not_reach_the_chat(self):
        lines = ['data: ' + json.dumps({'choices': [{'delta': {'reasoning_content': 'secret thoughts'}}]}),
                 'data: ' + json.dumps({'choices': [{'delta': {'content': 'Hello'}}]}),
                 'data: [DONE]']
        with mock.patch('princeai.openai_compat.requests.post', return_value=sse_response(lines)):
            events = list(openai_compat.stream_chat('nvidia', '', 'k', 'm', [{'role': 'user', 'content': 'hi'}]))
        self.assertEqual(events, [('text', 'Hello')])


class DefaultProviderTests(TestCase):
    def test_nvidia_is_the_standard_provider(self):
        s = PrinceAISettings.load()
        self.assertEqual((s.provider, s.model()), ('nvidia', 'nvidia/nemotron-3.5-super-vl-120b-a12b'))
        s.provider, s.model_name = 'groq', ''
        self.assertEqual(s.model(), 'openai/gpt-oss-120b')  # пустое поле — стандартная модель провайдера


class HardeningTests(TestCase):
    def setUp(self):
        cache.clear()
        self.root = User.objects.create_superuser('root', 'root@example.com', PASSWORD, phone='')
        self.member = User.objects.create_user('member', 'member@example.com', PASSWORD, phone='')
        self.member.groups.add(access_group())

    def test_admin_cannot_change_password_of_a_staff_member(self):
        # У сотрудника могут быть права в админке, которых нет у админа PrinceAI
        staff = User.objects.create_user('helper', 'helper@example.com', PASSWORD, phone='', is_staff=True)
        staff.groups.add(access_group())
        self.client.force_login(self.root)
        for name in ('princeai:api_user_password', 'princeai:api_user_revoke'):
            response = self.client.post(reverse(name, args=[staff.pk]), json.dumps({'password': 'An0ther-long-pass'}),
                                        content_type='application/json')
            self.assertEqual(response.status_code, 403, name)
        staff.refresh_from_db()
        self.assertTrue(staff.check_password(PASSWORD))
        self.assertTrue(staff.groups.filter(name=GROUP_NAME).exists())

    def test_unexpected_answers_from_the_service_are_reported_not_crashed(self):
        def answer(status, body=None):
            json_method = mock.Mock(return_value=body) if body is not None else mock.Mock(side_effect=ValueError)
            return mock.Mock(status_code=status, reason='Nope', headers={}, json=json_method)

        for response in (answer(200), answer(200, ['x']), answer(200, {'data': 'x'}),
                         answer(404, {'error': 'model not found'}), answer(500, ['x'])):
            openai_compat._key_cache.clear()
            with mock.patch('princeai.openai_compat.requests.get', return_value=response):
                with self.assertRaises(openai_compat.ApiError):
                    openai_compat.key_info('', 'k', use_cache=False)
                for provider in ('openrouter', 'local'):
                    error, _, _ = openai_compat.check(provider, '', 'k', 'm')
                    self.assertTrue(error)

    def test_network_error_from_gemini_is_shown_in_the_chat(self):
        ai_settings = PrinceAISettings.load()
        ai_settings.provider = 'gemini'
        ai_settings.set_api_key('test-key')
        ai_settings.save()
        self.client.force_login(self.member)
        with mock.patch('princeai.views.gemini', side_effect=ConnectionError('boom')), \
                self.assertLogs('princeai.views', 'ERROR'):
            response = self.client.post(reverse('princeai:api_chat'), json.dumps(
                {'messages': [{'role': 'user', 'text': 'Hi'}]}), content_type='application/json')
            self.assertIn('Something went wrong', answer_text(response))

    def test_rate_limit_window_is_not_extended_by_new_messages(self):
        from . import views
        clock = SimpleNamespace(now=1000.0)
        with mock.patch('princeai.views.RATE_LIMITS', ((60, 2, 'minute'),)), \
                mock.patch('mysite.ratelimit.time', SimpleNamespace(time=lambda: clock.now)):
            self.assertIsNone(views.rate_limited(self.member))
            clock.now = 1030.0
            self.assertIsNone(views.rate_limited(self.member))
            clock.now = 1059.0
            self.assertIn('2 messages this minute', views.rate_limited(self.member))
            clock.now = 1061.0  # прошла минута с первого сообщения
            self.assertIsNone(views.rate_limited(self.member))

    def test_ping_keeps_the_connection_alive_while_the_model_thinks(self):
        lines = [sse({'choices': [{'delta': {'reasoning_content': 'thinking...'}}]}),
                 sse({'choices': [{'delta': {'content': 'Hi'}}]}), 'data: [DONE]']
        with mock.patch('princeai.openai_compat.PING_SECONDS', 0), \
                mock.patch('princeai.openai_compat.requests.post', return_value=sse_response(lines)):
            events = list(openai_compat.stream_chat('nvidia', '', 'k', 'm', [{'role': 'user', 'content': 'hi'}]))
        self.assertIn(('ping', None), events)
        self.assertEqual([value for kind, value in events if kind == 'text'], ['Hi'])

    def test_chat_passes_pings_to_the_browser(self):
        s = PrinceAISettings.load()
        s.provider, s.model_name = 'groq', 'openai/gpt-oss-120b'
        s.set_api_key('gsk-test')
        s.save()
        self.client.force_login(self.member)
        with mock.patch('princeai.openai_compat.stream_chat', return_value=iter([('ping', None), ('text', 'Hello')])):
            response = self.client.post(reverse('princeai:api_chat'), json.dumps(
                {'messages': [{'role': 'user', 'text': 'Hi'}]}), content_type='application/json')
            events = read_events(response)
        self.assertEqual(events, [{'type': 'ping'}, {'type': 'text', 'text': 'Hello'}])

    def test_connection_broken_mid_answer_becomes_a_clear_error(self):
        response = sse_response([])
        response.iter_lines.side_effect = openai_compat.requests.exceptions.ChunkedEncodingError('cut')
        with mock.patch('princeai.openai_compat.requests.post', return_value=response):
            with self.assertRaises(openai_compat.ApiError) as error:
                list(openai_compat.stream_chat('groq', '', 'k', 'm', [{'role': 'user', 'content': 'hi'}]))
        self.assertEqual(error.exception.status, 0)
        self.assertIn('connection to the AI service broke', error.exception.message)
