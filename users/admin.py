from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin

from .models import User


@admin.register(User)
class UserAdmin(BaseUserAdmin):
    # Стандартная админка пользователей Django: пароль хранится только в виде хеша и меняется
    # через отдельную форму. Обычная ModelAdmin показывала хеш как текстовое поле
    # и сохраняла введённый туда пароль без шифрования.
    fieldsets = BaseUserAdmin.fieldsets + (('Contacts', {'fields': ('phone',)}),)
    add_fieldsets = BaseUserAdmin.add_fieldsets + ((None, {'fields': ('email', 'phone')}),)
    list_display = ('username', 'email', 'phone', 'is_staff', 'is_superuser', 'date_joined')
    search_fields = ('username', 'email', 'phone')
