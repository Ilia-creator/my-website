from django.http import JsonResponse
from django.views.decorators.http import require_POST
import json
import math
from .models import PlayerProgress
from django.contrib.auth.decorators import login_required
from django.shortcuts import render
import os
from django.conf import settings

MAX_INT = 2_147_483_647  # предел поля IntegerField в PostgreSQL


def hamster_clicker_user(request):
    username = request.user.username if request.user.is_authenticated else None
    return render(request, 'clicker.html', {'username': username})


def _number(value, current):
    """Число из сохранения игры: только обычные числа, не меньше 0 и в пределах поля базы."""
    if value is None:
        return current
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError('not a number')
    return max(0, min(int(value), MAX_INT))


# Без csrf_exempt: игра и так отправляет CSRF-токен (заголовок X-CSRFToken в clicker-code.js),
# а без проверки любой чужой сайт мог бы переписать прогресс вошедшего игрока
@login_required
def save_progress(request):
    if request.method == 'POST':
        try:
            data = json.loads(request.body.decode('utf-8'))
            if not isinstance(data, dict):
                raise ValueError('not an object')
            progress, created = PlayerProgress.objects.get_or_create(user=request.user)

            progress.money = _number(data.get('money'), progress.money)
            progress.money_per_click = _number(data.get('money_per_click'), progress.money_per_click)
            progress.autoclicker_level = _number(data.get('autoclicker_level'), progress.autoclicker_level)

            progress.save()

            return JsonResponse({'status': 'success', 'message': 'Progress saved successfully'})
        except (ValueError, UnicodeDecodeError):
            # Текст ошибки наружу не отдаём — в нём могут быть подробности о базе данных
            return JsonResponse({'status': 'error', 'message': 'Invalid progress data'}, status=400)
    return JsonResponse({'status': 'error', 'message': 'Invalid request method'})



@login_required
def load_progress(request):
    progress, created = PlayerProgress.objects.get_or_create(user=request.user)
    return JsonResponse({
        'money': progress.money,
        'money_per_click': progress.money_per_click,
        'autoclicker_level': progress.autoclicker_level
    })


# Только POST (игра так и отправляет): иначе любая ссылка на /game/new/ стирала бы прогресс
@login_required
@require_POST
def new_game(request):
    progress, created = PlayerProgress.objects.get_or_create(user=request.user)
    progress.money = 0
    progress.money_per_click = 1
    progress.autoclicker_level = 0
    progress.save()
    return JsonResponse({'status': 'reset'})


def hamster_images(request):
    import re
    dirpath = os.path.join(settings.MEDIA_ROOT, 'hamsters')
    images = []
    
    if os.path.isdir(dirpath):
        # Get all image files
        files = []
        for fname in os.listdir(dirpath):
            if fname.lower().endswith(('.png', '.jpg', '.jpeg', '.gif', '.webp')):
                files.append(fname)
        
        # Sort by number in filename (hamster1, hamster2, etc.)
        def extract_number(filename):
            match = re.search(r'hamster(\d+)', filename.lower())
            if match:
                return int(match.group(1))
            # Files without 'hamsterN' pattern go to the end
            return 999999
        
        files.sort(key=extract_number)
        
        # Build absolute URLs
        for fname in files:
            rel = settings.MEDIA_URL.rstrip('/') + '/hamsters/' + fname
            images.append(request.build_absolute_uri(rel))
    
    return JsonResponse({'images': images})