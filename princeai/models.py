import base64
import hashlib
import uuid

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.db import models

DEFAULT_MODEL = 'gemini-3-flash-preview'
ENCRYPTED_PREFIX = 'enc:'


def _fernet():
    # Ключ шифрования выводится из SECRET_KEY сайта: без него ключ из базы не прочитать
    digest = hashlib.sha256(f'princeai-api-key:{settings.SECRET_KEY}'.encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt(value):
    if not value:
        return ''
    return ENCRYPTED_PREFIX + _fernet().encrypt(value.encode()).decode()


def decrypt(value):
    """Расшифровывает ключ. None — если прочитать нельзя (например, сменили SECRET_KEY)."""
    if not value:
        return ''
    if not value.startswith(ENCRYPTED_PREFIX):
        return value  # старое значение без шифрования
    try:
        return _fernet().decrypt(value[len(ENCRYPTED_PREFIX):].encode()).decode()
    except InvalidToken:
        return None


class PrinceAISettings(models.Model):
    """Настройки PrinceAI, которые меняются только в админке. Всегда одна запись (pk=1)."""

    # В базе хранится только зашифрованный ключ — читать и писать через api_key()/set_api_key()
    gemini_api_key = models.CharField(
        'Gemini API key (encrypted)', max_length=500, blank=True,
        help_text='Key from https://aistudio.google.com/apikey.',
    )
    model_name = models.CharField(
        'Gemini model', max_length=100, default=DEFAULT_MODEL,
        help_text='For example gemini-3-flash-preview.',
    )
    image_search_enabled = models.BooleanField(
        'Image search', default=True,
        help_text='PrinceAI can find free pictures on Wikimedia Commons for chats and presentations.',
    )
    daily_limit = models.PositiveIntegerField(
        'Requests per day', default=20,
        help_text='How many Gemini requests your key allows per day. Free tier for gemini-3-flash: 20. '
                  'Google resets it at midnight Pacific time. Used only to show what is left.',
    )
    updated_at = models.DateTimeField('Last changed', auto_now=True)

    class Meta:
        verbose_name = 'PrinceAI settings'
        verbose_name_plural = 'PrinceAI settings'

    def __str__(self):
        return 'PrinceAI settings'

    def save(self, *args, **kwargs):
        self.pk = 1  # одна запись на весь сайт
        super().save(*args, **kwargs)

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def api_key(self):
        return decrypt(self.gemini_api_key) or ''

    def set_api_key(self, value):
        self.gemini_api_key = encrypt(value)

    def key_unreadable(self):
        return bool(self.gemini_api_key) and decrypt(self.gemini_api_key) is None

    def model(self):
        return self.model_name or DEFAULT_MODEL


def mask(key):
    return '••••' + key[-4:] if key else ''


class Presentation(models.Model):
    """Презентация, которую PrinceAI сделал для пользователя. Скачать её может только автор."""

    KEEP_PER_USER = 50  # более старые удаляются, чтобы база не росла бесконечно

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='princeai_presentations')
    title = models.CharField(max_length=120)
    spec = models.JSONField(help_text='Slides as PrinceAI made them (title, theme, slides).')
    file = models.BinaryField(help_text='The .pptx file.')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return self.title

    @classmethod
    def remove_old(cls, user):
        old = cls.objects.filter(user=user).values_list('pk', flat=True)[cls.KEEP_PER_USER:]
        cls.objects.filter(pk__in=list(old)).delete()


class PresentationImage(models.Model):
    """Картинка слайда (JPEG) — для превью в чате; в файле .pptx она уже есть."""

    presentation = models.ForeignKey(Presentation, on_delete=models.CASCADE, related_name='images')
    slide = models.PositiveSmallIntegerField(help_text='Number of the content slide, starting from 1.')
    data = models.BinaryField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=['presentation', 'slide'], name='one_image_per_slide')]


class GeminiUsage(models.Model):
    """Сколько запросов к Gemini сайт сделал за день (день — по тихоокеанскому времени, как у Google)."""

    day = models.DateField(unique=True)
    requests = models.PositiveIntegerField(default=0)
    tokens = models.PositiveBigIntegerField(default=0)
    # Если Google ответил «лимит исчерпан»: сколько он разрешает и когда снова можно
    limit_reported = models.PositiveIntegerField(null=True, blank=True)
    blocked_until = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-day']

    def __str__(self):
        return f'{self.day}: {self.requests} requests'
