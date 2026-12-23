"""Простые счётчики «не больше N раз за период» в базе данных.

Не в кэше: там прибавление не атомарно (параллельные запросы затирают друг друга),
а при переполнении кэш выбрасывает записи, в том числе действующие блокировки.
"""
import time

from django.db import transaction
from django.db.models import F

from .models import RateCounter


def hit(key, window):
    """Засчитывает ещё одну попытку и возвращает, сколько их было за текущий период.

    Период начинается с первой попытки и длится window секунд, повторные попытки его
    не продлевают. Строка счётчика блокируется, поэтому ни одна попытка не теряется.
    """
    now = time.time()
    with transaction.atomic():
        counter, created = RateCounter.objects.select_for_update().get_or_create(
            key=key, defaults={'expires_at': now + window},
        )
        if now >= counter.expires_at:  # период уже закончился
            counter.count, counter.expires_at = 0, now + window
        counter.count += 1
        counter.save(update_fields=['count', 'expires_at'])
    if created:  # заодно убираем закончившиеся счётчики, чтобы таблица не росла
        RateCounter.objects.filter(expires_at__lte=now).delete()
    return counter.count


def count(key, window):
    """Сколько попыток уже было за текущий период (ничего не засчитывает)."""
    now = time.time()
    counter = RateCounter.objects.filter(key=key, expires_at__gt=now).first()
    return counter.count if counter else 0


def release(key):
    """Отменяет одну засчитанную попытку (например, вход оказался удачным)."""
    RateCounter.objects.filter(key=key, count__gt=0, expires_at__gt=time.time()).update(count=F('count') - 1)
