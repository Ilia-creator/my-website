"""Сколько запросов к Gemini осталось на сегодня.

Google не сообщает остаток лимита ни в ответах, ни отдельным запросом, поэтому сайт
считает свои запросы сам. Дневной лимит Google сбрасывает в полночь по тихоокеанскому
времени. Если тот же ключ используется где-то ещё, настоящий остаток может быть меньше.
"""
import datetime
import re
from zoneinfo import ZoneInfo

from django.db.models import F
from django.utils import timezone

from .models import GeminiUsage

PACIFIC = ZoneInfo('America/Los_Angeles')
HISTORY_DAYS = 7


def today():
    return timezone.now().astimezone(PACIFIC).date()


def next_reset():
    """Когда Google снова обнулит дневной лимит (полночь по тихоокеанскому времени)."""
    tomorrow = today() + datetime.timedelta(days=1)
    return datetime.datetime.combine(tomorrow, datetime.time(), tzinfo=PACIFIC)


def _today_row():
    return GeminiUsage.objects.get_or_create(day=today())[0]


def count_request():
    row = _today_row()
    GeminiUsage.objects.filter(pk=row.pk).update(requests=F('requests') + 1)


def add_tokens(count):
    if count:
        row = _today_row()
        GeminiUsage.objects.filter(pk=row.pk).update(tokens=F('tokens') + int(count))


def parse_limit_error(error):
    """Из ответа Google 429 достаёт: дневной ли это лимит, его размер и через сколько секунд снова можно."""
    info = {'daily': False, 'limit': None, 'retry_seconds': None}
    details = getattr(error, 'details', None) or {}
    items = (details.get('error') or {}).get('details') or [] if isinstance(details, dict) else []
    for item in items:
        if not isinstance(item, dict):
            continue
        kind = item.get('@type', '')
        if kind.endswith('QuotaFailure'):
            for violation in item.get('violations') or []:
                if 'PerDay' in str(violation.get('quotaId', '')):
                    info['daily'] = True
                if str(violation.get('quotaValue', '')).isdigit():
                    info['limit'] = int(violation['quotaValue'])
        elif kind.endswith('RetryInfo'):
            match = re.match(r'(\d+(?:\.\d+)?)s', str(item.get('retryDelay', '')))
            if match:
                info['retry_seconds'] = int(float(match.group(1)))
    return info


def record_limit_error(error):
    """Запоминает, что Google отказал из-за лимита. Возвращает разобранные данные."""
    info = parse_limit_error(error)
    row = _today_row()
    if info['retry_seconds']:
        row.blocked_until = timezone.now() + datetime.timedelta(seconds=info['retry_seconds'])
    elif info['daily']:
        row.blocked_until = next_reset()
    if info['daily'] and info['limit']:
        row.limit_reported = info['limit']
    row.save(update_fields=['blocked_until', 'limit_reported'])
    return info


def summary(ai_settings):
    """Данные для вкладки Usage (только для админов)."""
    row = _today_row()
    limit = ai_settings.daily_limit
    now = timezone.now()
    blocked_until = row.blocked_until if row.blocked_until and row.blocked_until > now else None
    remaining = max(limit - row.requests, 0)
    if blocked_until and row.limit_reported:
        remaining = 0  # Google уже сказал «хватит» — значит, на сегодня всё
    start = today() - datetime.timedelta(days=HISTORY_DAYS - 1)
    by_day = {r.day: r for r in GeminiUsage.objects.filter(day__gte=start)}
    history = []
    for offset in range(HISTORY_DAYS):
        day = start + datetime.timedelta(days=offset)
        r = by_day.get(day)
        history.append({'day': day.isoformat(), 'requests': r.requests if r else 0})
    return {
        'model': ai_settings.model(),
        'limit': limit,
        'used': row.requests,
        'remaining': remaining,
        'tokens': row.tokens,
        'resets_at': next_reset().isoformat(),
        'blocked_until': blocked_until.isoformat() if blocked_until else None,
        'limit_reported': row.limit_reported,
        'history': history,
    }
