"""bingosync URL Configuration

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/1.8/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  url(r'^$', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  url(r'^$', Home.as_view(), name='home')
Including another URLconf
    1. Add an import:  from blog import urls as blog_urls
    2. Add a URL to urlpatterns:  url(r'^blog/', include(blog_urls))
"""
from django.urls import re_path as url
from django.contrib import admin
from django.views.generic import RedirectView
from django.contrib.auth import views as auth_views

from bingosync import views

urlpatterns = [
    url(r'^$', views.landing, name='landing'),
    url(r'^dashboard$', RedirectView.as_view(pattern_name='landing', permanent=True)),
    url(r'^join$', views.join_by_code, name='join_by_code'),
    url(r'^join-spectator$', views.join_as_spectator, name='join_as_spectator'),
    url(r'^join-room$', views.join_room_by_code, name='join_room_by_code'),
    url(r'^register/$', views.register, name='register'),
    url(r'^login/$', views.login, name='login'),
    url(r'^logout/$', views.logout, name='logout'),

    # Password reset URLs
    url(r'^password-reset/$',
        auth_views.PasswordResetView.as_view(
            template_name='bingosync/password_reset_form.html',
            email_template_name='bingosync/password_reset_email.html',
            subject_template_name='bingosync/password_reset_subject.txt',
            success_url='/password-reset/done/'
        ),
        name='password_reset'),
    url(r'^password-reset/done/$',
        auth_views.PasswordResetDoneView.as_view(
            template_name='bingosync/password_reset_done.html'
        ),
        name='password_reset_done'),
    url(
        r'^password-reset-confirm/'
        r'(?P<uidb64>[0-9A-Za-z_\-]+)/'
        r'(?P<token>[0-9A-Za-z]{1,13}-[0-9A-Za-z]{1,32})/$',
        auth_views.PasswordResetConfirmView.as_view(
            template_name='bingosync/password_reset_confirm.html',
            success_url='/password-reset-complete/'
        ),
        name='password_reset_confirm'),
    url(r'^password-reset-complete/$',
        auth_views.PasswordResetCompleteView.as_view(
            template_name='bingosync/password_reset_complete.html'
        ),
        name='password_reset_complete'),

    # Before the room/<uuid>/<thing> routes, whose .+ would match it too
    url(r'^room/(?P<encoded_room_uuid>[^/]+)/popout/(?P<panel>[a-z]+)$',
        views.room_popout, name='room_popout'),
    url(r'^room/(?P<encoded_room_uuid>.+)/board$',
        views.room_board, name='room_board'),
    url(r'^room/(?P<encoded_room_uuid>.+)/scores$',
        views.room_scores, name='room_scores'),
    url(r'^room/(?P<encoded_room_uuid>.+)/scores2$',
        views.room_scores2, name='room_scores2'),
    url(r'^room/(?P<encoded_room_uuid>.+)/feed$',
        views.room_feed, name='room_feed'),
    url(r'^room/(?P<encoded_room_uuid>.+)/disconnect$',
        views.room_disconnect, name='room_disconnect'),
    url(r'^room/(?P<encoded_room_uuid>.+)/room-settings$',
        views.room_settings, name='room_settings'),
    url(r'^room/(?P<encoded_room_uuid>.+)/players$',
        views.room_players, name='room_players'),
    url(r'^room/(?P<encoded_room_uuid>.+)/stream$',
        views.room_stream, name='room_stream'),
    url(r'^room/(?P<encoded_room_uuid>.+)$', views.room_view, name='room_view'),
    url(r'^history', views.history, name='history'),
    url(r'^convert', views.goal_converter, name='goal_converter'),
    url(r'^about', views.about, name='about'),
    url(r'^privacy$', views.privacy, name='privacy'),
    url(r'^account/export$', views.export_account, name='export_account'),
    url(r'^account/delete$', views.delete_account, name='delete_account'),
    url(r'^users/(?P<username>[\w.@+-]+)$', views.user_profile, name='user_profile'),
    url(r'^api/room/(?P<encoded_room_uuid>[^/]+)$',
        views.public_room, name='public_room'),
    url(r'^api/select$', views.goal_selected, name='goal_selected'),
    url(r'^api/chat$', views.chat_message, name='chat_message'),
    url(r'^api/color$', views.select_color, name='select_color'),
    url(r'^api/revealed$', views.board_revealed, name='board_revealed'),
    url(r'^api/assign-role$', views.assign_role, name='assign_role'),
    url(r'^api/card-revealed$', views.card_revealed, name='card_revealed'),
    url(r'^api/star$', views.star_square, name='star_square'),
    url(r'^api/obs/regenerate$', views.obs_regenerate, name='obs_regenerate'),
    url(r'^api/obs/room$', views.obs_select_room, name='obs_select_room'),
    url(r'^obs/(?P<obs_token>[A-Za-z0-9_-]+)/state$', views.obs_state, name='obs_state'),
    url(r'^obs/(?P<obs_token>[A-Za-z0-9_-]+)$', views.obs_stream, name='obs_stream'),
    url(r'^api/assign-counter$', views.assign_counter, name='assign_counter'),
    url(r'^api/review-claim$', views.review_claim, name='review_claim'),
    url(r'^api/counter-counts$', views.counter_counts, name='counter_counts'),
    url(r'^api/commentator-counts$', views.commentator_counts, name='commentator_counts'),
    url(r'^api/remove-player$', views.remove_player, name='remove_player'),
    url(r'^api/new-card$', views.new_card, name='new_card'),
    url(r'^api/join-room$', views.join_room_api, name='join_room_api'),
    url(r'^api/get-socket-key/(?P<encoded_room_uuid>.+)$',
        views.get_socket_key, name='get_socket_key'),
    url(r'^api/popout-socket-key/(?P<encoded_room_uuid>[^/]+)$',
        views.popout_socket_key, name='popout_socket_key'),
    url(r'^api/connected/(?P<encoded_player_uuid>.+)$',
        views.user_connected, name='user_connected'),
    url(r'^api/disconnected/(?P<encoded_player_uuid>.+)$',
        views.user_disconnected, name='user_disconnected'),
    url(r'^api/socket/(?P<socket_key>.+)$',
        views.check_socket_key, name='check_socket_key'),
    url(r'^api/reconcile$', views.reconcile_connections, name='reconcile'),
    url(r'^health$', views.health, name='health'),
    url(r'^admin/', admin.site.urls),
]
