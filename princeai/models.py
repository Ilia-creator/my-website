import base64
import hashlib
import uuid

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.db import models

PROVIDER_GEMINI, PROVIDER_OPENROUTER, PROVIDER_GROQ, PROVIDER_NVIDIA, PROVIDER_LOCAL = \
    'gemini', 'openrouter', 'groq', 'nvidia', 'local'
PROVIDER_CHOICES = [
    (PROVIDER_GEMINI, 'Google Gemini'),
    (PROVIDER_OPENROUTER, 'OpenRouter'),
    (PROVIDER_GROQ, 'Groq'),
    (PROVIDER_NVIDIA, 'NVIDIA (build.nvidia.com)'),
    (PROVIDER_LOCAL, 'Local AI on this computer (LM Studio, Ollama…)'),
]
OPENAI_COMPATIBLE = {PROVIDER_OPENROUTER, PROVIDER_GROQ, PROVIDER_NVIDIA, PROVIDER_LOCAL}  # сервисы с API как у OpenAI
KEYLESS = {PROVIDER_LOCAL}  # локальной модели ключ не нужен
# Модель по умолчанию для каждого провайдера (если поле «Model» пустое)
DEFAULT_MODELS = {
    PROVIDER_GEMINI: 'gemini-3-flash-preview',
    PROVIDER_OPENROUTER: 'nvidia/nemotron-3.5-super-vl:free',
    PROVIDER_GROQ: 'openai/gpt-oss-120b',
    PROVIDER_NVIDIA: 'nvidia/nemotron-3.5-super-vl-120b-a12b',
    PROVIDER_LOCAL: 'qwen2.5-coder-7b-instruct',
}
DEFAULT_PROVIDER = PROVIDER_NVIDIA  # стандартный провайдер PrinceAI
DEFAULT_MODEL = DEFAULT_MODELS[DEFAULT_PROVIDER]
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

    provider = models.CharField(
        'AI provider', max_length=20, choices=PROVIDER_CHOICES, default=DEFAULT_PROVIDER,
        help_text='Who answers in the chat: Google Gemini, a model through OpenRouter, Groq or NVIDIA, or a local AI.',
    )
    base_url = models.CharField(
        'API base URL', max_length=200, blank=True,
        help_text='Leave empty to use the standard address of the provider '
                  '(OpenRouter: https://openrouter.ai/api/v1 · Groq: https://api.groq.com/openai/v1 · '
                  'NVIDIA: https://integrate.api.nvidia.com/v1 · '
                  'Local: http://127.0.0.1:1234/v1 for LM Studio, http://127.0.0.1:11434/v1 for Ollama).',
    )
    # В базе хранится только зашифрованный ключ — читать и писать через api_key()/set_api_key().
    # (Название поля осталось от времён, когда был только Gemini; теперь это ключ выбранного провайдера.)
    gemini_api_key = models.CharField(
        'API key (encrypted)', max_length=500, blank=True,
        help_text='Gemini: https://aistudio.google.com/apikey · OpenRouter: https://openrouter.ai/keys · '
                  'Groq: https://console.groq.com/keys · NVIDIA: https://build.nvidia.com (nvapi-…) · Local AI: not needed',
    )
    model_name = models.CharField(
        'Model', max_length=100, default=DEFAULT_MODEL, blank=True,
        help_text='Empty = the standard model of the provider. '
                  'Gemini: gemini-3-flash-preview · OpenRouter: nvidia/nemotron-3.5-super-vl:free · '
                  'Groq: openai/gpt-oss-120b · NVIDIA: nvidia/nemotron-3.5-super-vl-120b-a12b · '
                  'Local: qwen2.5-coder-7b-instruct',
    )
    image_search_enabled = models.BooleanField(
        'Image search', default=True,
        help_text='PrinceAI can find free pictures on Wikimedia Commons for chats and presentations.',
    )
    daily_limit = models.PositiveIntegerField(
        'Requests per day', default=20,
        help_text='Only for Gemini: how many requests your key allows per day (free gemini-3-flash: 20; '
                  'Google resets it at midnight Pacific time). OpenRouter reports its own numbers.',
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
        return self.model_name or DEFAULT_MODELS.get(self.provider, DEFAULT_MODEL)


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
    remaining_reported = models.PositiveIntegerField(null=True, blank=True)  # остаток, который сообщил сервис (Groq)
    blocked_until = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-day']

    def __str__(self):
        return f'{self.day}: {self.requests} requests'
