#!/bin/sh
set -e

echo "Running collectstatic..."
python manage.py collectstatic --no-input

echo "Running migrations..."
python manage.py migrate --no-input

echo "Starting gunicorn..."
# Без --max-requests: перезапуск процесса по счётчику запросов обрывал бы долгие ответы PrinceAI.
# gthread: ответ PrinceAI идёт потоком и может длиться минуты. Обычный (sync) воркер gunicorn
# обрывает запрос через 30 секунд и целиком занят одним ответом, а у gthread каждый запрос
# идёт в своём потоке: 4 процесса x 8 потоков = до 32 запросов одновременно.
exec gunicorn mysite.wsgi:application --bind 0.0.0.0:8000 \
    --worker-class gthread --workers 4 --threads 8 \
    --timeout 120 --graceful-timeout 30 --keep-alive 5 \
    --access-logfile - --error-logfile -
