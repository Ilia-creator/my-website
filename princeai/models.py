import base64
import hashlib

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
