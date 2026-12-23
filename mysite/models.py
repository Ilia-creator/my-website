from django.db import models


class RateCounter(models.Model):
    """Счётчик «не больше N раз за период» (см. mysite/ratelimit.py)."""
    key = models.CharField(max_length=200, unique=True)
    count = models.PositiveIntegerField(default=0)
    expires_at = models.FloatField(db_index=True)  # unix-время, когда период закончится

    def __str__(self):
        return self.key
