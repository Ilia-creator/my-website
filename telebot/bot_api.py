import json
import requests
from .models import TeleSettings

# Без таймаута зависший Telegram подвесил бы и страницу оформления заказа
TIMEOUT = 15


def _get_settings():
    return TeleSettings.objects.filter(pk=1).first()


def get_token():
    # Пустая строка, если настроек или токена нет (раньше пустой токен превращался в строку 'None')
    settings = _get_settings()
    return (settings.tg_token or '') if settings else ''


def get_manager_chat_id():
    settings = _get_settings()
    return (settings.tg_chat or '') if settings else ''


def _api_url(method):
    return f'https://api.telegram.org/bot{get_token()}/{method}'


def send_message(chat_id, text, reply_markup=None):
    payload = {'chat_id': chat_id, 'text': text, 'parse_mode': 'HTML'}
    if reply_markup:
        payload['reply_markup'] = json.dumps(reply_markup)
    return requests.post(_api_url('sendMessage'), data=payload, timeout=TIMEOUT)


def edit_message_text(chat_id, message_id, text, reply_markup=None):
    payload = {'chat_id': chat_id, 'message_id': message_id, 'text': text, 'parse_mode': 'HTML'}
    if reply_markup:
        payload['reply_markup'] = json.dumps(reply_markup)
    return requests.post(_api_url('editMessageText'), data=payload, timeout=TIMEOUT)


def answer_callback_query(callback_query_id, text=None):
    payload = {'callback_query_id': callback_query_id}
    if text:
        payload['text'] = text
    return requests.post(_api_url('answerCallbackQuery'), data=payload, timeout=TIMEOUT)
