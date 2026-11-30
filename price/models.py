from decimal import Decimal, InvalidOperation

from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

class PriceCard(models.Model):
    pc_value = models.CharField(max_length=20, null=True, blank=True, verbose_name='Цена')
    pc_discount = models.PositiveSmallIntegerField(
        null=True, blank=True,
        validators=[MinValueValidator(1), MaxValueValidator(99)],
        verbose_name='Скидка, %',
        help_text='Необязательно. Процент скидки от 1 до 99, оставьте пустым — без скидки.',
    )
    pc_title = models.CharField(max_length=200, null=True, blank=True, verbose_name='Название')
    pc_description = models.CharField(max_length=500, null=True, blank=True, verbose_name='Описание')
    pc_image = models.ImageField(upload_to='pricecards/', null=True, blank=True, verbose_name='Изображение')

    def __str__(self):
        return self.pc_title or f'Product #{self.pk}'

    @property
    def discounted_price(self):
        """Price after discount as a string, or None when there is no (valid) discount."""
        if not self.pc_discount or not self.pc_value:
            return None
        try:
            value = Decimal(self.pc_value.replace(',', '.').strip())
        except InvalidOperation:
            return None
        result = (value * (100 - self.pc_discount) / 100).quantize(Decimal('0.01'))
        text = f'{result:.2f}'
        return text[:-3] if text.endswith('.00') else text

    def get_first_image(self):
        gallery = self.images.all().first()
        if gallery:
            return gallery.image.url
        return self.pc_image.url if self.pc_image else None

    class Meta:
        verbose_name = 'Товар'
        verbose_name_plural = 'Товары'


class PriceCardImage(models.Model):
    card = models.ForeignKey(PriceCard, on_delete=models.CASCADE, related_name='images', verbose_name='Товар')
    image = models.ImageField(upload_to='pricecards/', null=True, blank=True, verbose_name='Изображение')
    order = models.PositiveIntegerField(default=0, verbose_name='Порядок')

    def __str__(self):
        return f'{self.card} — image {self.order}'

    class Meta:
        verbose_name = 'Изображение товара'
        verbose_name_plural = 'Изображения товаров'
        ordering = ['order']


class PriceTable(models.Model):
    pt_title = models.CharField(max_length=200, null=True, blank=True, verbose_name='Название')
    pt_old_price = models.CharField(max_length=20, null=True, blank=True, verbose_name='Старая цена')
    pt_new_price = models.CharField(max_length=20, null=True, blank=True, verbose_name='Новая цена')

    def __str__(self):
        return self.pt_title or f'Price #{self.pk}'

    class Meta:
        verbose_name = 'Цена'
        verbose_name_plural = 'Цены'
