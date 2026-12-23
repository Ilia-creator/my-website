import hmac
import json
import logging

from django.http import JsonResponse, HttpResponseForbidden
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .bot_api import get_token
from .handlers import process_update

logger = logging.getLogger(__name__)

@csrf_exempt
@require_POST
def telegram_webhook(request, token):
    # Only accept updates that include the bot's own token in the URL,
    # so random POSTs from the internet can't trigger anything.
    # While no token is set in the admin, the webhook is closed completely;
    # compare_digest doesn't reveal through timing how much of the token matched.
    expected = get_token()
    if not expected or not hmac.compare_digest(token.encode(), expected.encode()):
        return HttpResponseForbidden('invalid token')

    try:
        update = json.loads(request.body.decode('utf-8'))
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({'ok': False}, status=400)

    try:
        process_update(update)
    except Exception:
        # Answer 200 anyway: otherwise Telegram re-sends the same update again and again
        logger.exception('Telegram update could not be processed')

    # Telegram just needs a 200 OK, content doesn't matter
    return JsonResponse({'ok': True})
