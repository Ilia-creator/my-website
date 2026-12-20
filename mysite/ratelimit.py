"""Простые счётчики «не больше N раз за период» в общем кэше (см. CACHES в settings.py)."""
import time

from django.core.cache import cache


def hit(key, window):
    """Засчитывает ещё одну попытку и возвращает, сколько их было за текущий период.

    Период начинается с первой попытки и длится window секунд. Начало периода хранится
    вместе со счётчиком, поэтому повторные попытки не продлевают его.
    """
    now = time.time()
    start, count = cache.get(key) or (now, 0)
    if now >= start + window:  # период уже закончился, просто запись ещё не удалена
        start, count = now, 0
    count += 1
    cache.set(key, (start, count), timeout=int(start + window - now) + 1)
    return count


def count(key, window):
    """Сколько попыток уже было за текущий период (ничего не засчитывает)."""
    entry = cache.get(key)
    if not entry or time.time() >= entry[0] + window:
        return 0
    return entry[1]
