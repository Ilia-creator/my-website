from django.urls import path
from . import views

app_name = 'princeai'

urlpatterns = [
    path('', views.chat_page, name='chat'),
    path('api/me/', views.api_me, name='api_me'),
    path('api/chat/', views.api_chat, name='api_chat'),
    path('api/users/', views.api_users, name='api_users'),
    path('api/usage/', views.api_usage, name='api_usage'),
    path('api/users/<int:user_id>/password/', views.api_user_password, name='api_user_password'),
    path('api/users/<int:user_id>/revoke/', views.api_user_revoke, name='api_user_revoke'),
    path('api/presentations/<uuid:deck_id>/download/', views.presentation_download, name='presentation_download'),
    path('api/presentations/<uuid:deck_id>/images/<int:slide>/', views.presentation_image, name='presentation_image'),
]
