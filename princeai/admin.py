from django import forms
from django.contrib import admin, messages
from django.shortcuts import redirect
from django.urls import reverse

from . import usage
from .models import PrinceAISettings, mask


class PrinceAISettingsForm(forms.ModelForm):
    # Ключ не показываем: поле всегда пустое, а пустое значение = оставить текущий ключ
    new_api_key = forms.CharField(
        label='New Gemini API key', required=False, strip=True, max_length=200,
        widget=forms.PasswordInput(render_value=False, attrs={'autocomplete': 'off', 'size': 60}),
        help_text='Paste a new key to replace the current one. Leave empty to keep it. '
                  'Get a key at https://aistudio.google.com/apikey',
    )
    remove_key = forms.BooleanField(
        label='Remove saved key', required=False,
        help_text='PrinceAI will stop answering until a new key is added.',
    )

    class Meta:
        model = PrinceAISettings
        fields = ['model_name', 'image_search_enabled', 'daily_limit']


def check_key(key, model_name):
    """Проверяет ключ и название модели бесплатным запросом. Возвращает текст ошибки или None."""
    from google import genai
    from google.genai import errors
    client = genai.Client(api_key=key)  # держим ссылку: иначе клиент закроется до запроса
    try:
        client.models.get(model=model_name)
    except errors.APIError as e:
        if e.code == 404:
            return f'model “{model_name}” was not found'
        return 'Google rejected the key' if e.code in (400, 401, 403) else f'Google error {e.code}'
    except Exception as e:  # нет интернета и т. п.
        return f'could not reach Google ({e.__class__.__name__})'
    return None


@admin.register(PrinceAISettings)
class PrinceAISettingsAdmin(admin.ModelAdmin):
    form = PrinceAISettingsForm
    fields = ('key_status', 'new_api_key', 'remove_key', 'model_name', 'image_search_enabled',
              'daily_limit', 'usage_today', 'updated_at')
    readonly_fields = ('key_status', 'usage_today', 'updated_at')

    @admin.display(description='Used today')
    def usage_today(self, obj):
        data = usage.summary(obj)
        text = f'{data["used"]} of {data["limit"]} requests — {data["remaining"]} left'
        if data['blocked_until']:
            text += ' (Google says the limit is reached)'
        return text + '. Counted by this site only.'

    @admin.display(description='Current key')
    def key_status(self, obj):
        if obj.key_unreadable():
            return 'Saved key can’t be read (the site SECRET_KEY changed) — please paste the key again'
        if key := obj.api_key():
            return f'{mask(key)} (stored encrypted)'
        return 'Not set — PrinceAI can’t answer until you add a key'

    # Запись всегда одна: список сразу открывает её, добавлять/удалять нельзя
    def changelist_view(self, request, extra_context=None):
        obj = PrinceAISettings.load()
        return redirect(reverse('admin:princeai_princeaisettings_change', args=[obj.pk]))

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        if form.cleaned_data.get('remove_key'):
            obj.set_api_key('')
        elif new_key := form.cleaned_data.get('new_api_key'):
            obj.set_api_key(new_key)
        super().save_model(request, obj, form, change)

        key = obj.api_key()
        if not key:
            self.message_user(request, 'No Gemini key is set, so PrinceAI can’t answer yet.', messages.WARNING)
        elif error := check_key(key, obj.model()):
            self.message_user(request, f'Saved, but the key check failed: {error}.', messages.WARNING)
        else:
            self.message_user(request, f'Key {mask(key)} works with {obj.model()}.', messages.SUCCESS)

    def construct_change_message(self, request, form, formsets, add=False):
        # В истории изменений пишем только "ключ заменён", без самого значения
        changed = [f for f in form.changed_data if f != 'new_api_key' or form.cleaned_data.get(f)]
        changed = ['Gemini API key' if f in ('new_api_key', 'remove_key') else f for f in changed]
        return [{'changed': {'fields': sorted(set(changed))}}] if changed else []
