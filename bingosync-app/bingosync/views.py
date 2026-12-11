from django.http import (
    HttpResponse, HttpResponseBadRequest, HttpResponseForbidden,
    HttpResponseNotAllowed,
    JsonResponse, Http404
)
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.core.cache import cache
from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
from django.core.exceptions import ValidationError
from django.views.decorators.csrf import csrf_exempt
from django.db import transaction
from django.db.models import F
from django.db.models.functions import Greatest
from django.template import loader
from django.views.decorators.clickjacking import xframe_options_exempt
from django.contrib.auth import authenticate, login as auth_login, logout as auth_logout
from django.utils import timezone

import datetime
import json
import requests
import logging
import urllib.parse

from bingosync.settings import SOCKETS_URL, SOCKETS_PUBLISH_URL
from bingosync.generators import InvalidBoardException, GeneratorException
from bingosync.forms import (
    RoomForm, JoinRoomForm, GoalListConverterForm,
    UserRegistrationForm, UserLoginForm
)
from bingosync.models.colors import Color
from bingosync.models.game_type import GameType, ALL_VARIANTS
from bingosync.models.events import (
    Event, ChatEvent, GoalEvent, RevealedEvent, ConnectionEvent,
    NewCardEvent, RoleChangeEvent, CounterAssignmentEvent, ClaimReviewEvent
)
from bingosync.models.enums import Role
from bingosync.models.rooms import (
    ANON_PLAYER, Room, Game, LockoutMode, Player, Square, CompletedLine,
    COUNTED_CLAIM_STATUSES, CounterTally, CardReveal, StarredSquare
)
from bingosync.models.user import User
from bingosync.publish import (
    publish_goal_event, publish_chat_event, publish_color_event,
    publish_revealed_event
)
from bingosync.publish import (
    publish_connection_event, publish_new_card_event,
    publish_role_change_event, publish_counter_assignment_event
)
from bingosync.util import generate_encoded_uuid
from bingosync.decorators import (
    ratelimit_login,
    ratelimit_registration,
    ratelimit_authenticated_action,
    ratelimit_counting,
    ratelimit_public_api,
    handle_ratelimit,
    require_internal_api_secret
)
from bingosync.permissions import check_permission, can_generate_board

from crispy_forms.layout import Layout, Field

logger = logging.getLogger(__name__)

# reconcile_connections leaves alone players who joined or (re)connected
# within this long, since their socket may not be registered yet.
RECONCILE_GRACE = datetime.timedelta(seconds=30)
# A live socket whose player is marked disconnected is put right sooner: the
# socket is proof they're there. Only a moment's grace, so someone who just
# left (their old socket closing) isn't brought back.
RECONCILE_REPAIR_GRACE = datetime.timedelta(seconds=10)


def redirect_params(url, params=None, **kwargs):
    response = redirect(url, **kwargs)
    if params:
        query_string = urllib.parse.urlencode(params)
        response['Location'] += '?' + query_string
    return response



def join_by_code(request):
    """Redirect to join room page (for direct URL access only)."""
    room_code = request.GET.get('room_code', '').strip().upper()
    
    if not room_code:
        return redirect('landing')
    
    try:
        room = Room.get_for_room_code(room_code)
        # Redirect to join room page
        return redirect('room_view', encoded_room_uuid=room.encoded_uuid)
    except Room.DoesNotExist:
        # Room not found - redirect back to landing with error
        return redirect_params('landing', params={'error': 'invalid_code'})


@handle_ratelimit
@ratelimit_login
def join_as_spectator(request):
    """Join a room as spectator directly from landing page."""
    if request.method != 'POST':
        return redirect('landing')
    
    room_code = request.POST.get('room_code', '').strip().upper()
    password = request.POST.get('password', '')
    display_name = request.POST.get('display_name', '').strip()
    
    if not room_code or not display_name:
        return redirect_params('landing', params={'error': 'missing_fields'})
    
    try:
        room = Room.get_for_room_code(room_code)
    except Room.DoesNotExist:
        return redirect_params('landing', params={'error': 'invalid_code'})
    
    # Create join form with spectator data
    form_data = {
        'encoded_room_uuid': room.encoded_uuid,
        'player_name': display_name,
        'passphrase': password,
        'role': Role.SPECTATOR,
    }
    
    join_form = JoinRoomForm(data=form_data, room=room, user=None)
    
    if join_form.is_valid():
        try:
            player = join_form.create_player(user=None)
            _save_session_player(request.session, player)
            return redirect('room_view', encoded_room_uuid=room.encoded_uuid)
        except ValidationError as e:
            return redirect_params('landing', params={'error': str(e)})
    else:
        # Form validation failed (likely wrong password)
        error_msg = 'Invalid password or room details'
        if 'passphrase' in join_form.errors:
            error_msg = 'Incorrect password'
        return redirect_params('landing', params={'error': error_msg})


@handle_ratelimit
@ratelimit_login
def join_room_by_code(request):
    """Join a room directly with code, password, and role.

    Works with or without an account; someone without one supplies a
    display name and isn't tracked.
    """
    if request.method != 'POST':
        return redirect('landing')

    user = request.user if request.user.is_authenticated else None

    room_code = request.POST.get('room_code', '').strip().upper()
    password = request.POST.get('password', '')
    role = request.POST.get('role', 'player')
    display_name = (user.username if user
                    else request.POST.get('display_name', '').strip())

    if not room_code:
        return redirect_params('landing', params={'error': 'missing_code'})
    if not display_name:
        return redirect_params('landing', params={'error': 'missing_fields'})

    try:
        room = Room.get_for_room_code(room_code)
    except Room.DoesNotExist:
        return redirect_params('landing', params={'error': 'invalid_code'})

    # Create join form with the data
    form_data = {
        'encoded_room_uuid': room.encoded_uuid,
        'player_name': display_name,
        'passphrase': password,
        'role': role,
    }

    join_form = JoinRoomForm(data=form_data, room=room, user=user)

    if join_form.is_valid():
        try:
            player = join_form.create_player(user=user)
            _save_session_player(request.session, player)
            return redirect('room_view', encoded_room_uuid=room.encoded_uuid)
        except ValidationError as e:
            return redirect_params('landing', params={'error': str(e)})
    else:
        # Form validation failed (likely wrong password)
        error_msg = 'Invalid password or room details'
        if 'passphrase' in join_form.errors:
            error_msg = 'Incorrect password'
        return redirect_params('landing', params={'error': error_msg})


@handle_ratelimit
@ratelimit_registration
def landing(request):
    """The home page: join or create a room. Open to everyone; accounts add tracking."""
    user = request.user if request.user.is_authenticated else None
    anonymous = user is None

    if request.method == "POST":
        form = RoomForm(request.POST, user=user, anonymous=anonymous)
        if form.is_valid():
            try:
                room = form.create_room(user=user)
                creator = room.creator
                _save_session_player(request.session, creator)
                # Show room code in success message
                return redirect_params(
                    "room_view", encoded_room_uuid=room.encoded_uuid, params={
                        'password': form.cleaned_data['passphrase'],
                        'created': 'true'
                    })
            except ValidationError as e:
                # Handle one-room-per-user validation error
                form.add_error(None, str(e))
            except GeneratorException as e:
                form.add_error(None, str(e))
        else:
            logger.warning(
                "RoomForm errors: %r, custom_json was: %r", form.errors, form.data.get(
                    "custom_json", "")[
                    :2000])
    else:
        form = RoomForm(user=user, anonymous=anonymous)

    params = {
        "form": form,
        "variants": ALL_VARIANTS,
    }
    return render(request, "bingosync/index.html", params)


@handle_ratelimit
@ratelimit_registration
def register(request):
    """User registration view."""
    if request.method == "POST":
        form = UserRegistrationForm(request.POST)
        if form.is_valid():
            try:
                user = form.create_user()
                logger.info("User registered successfully: %s", user.username)
                # Redirect to login page after successful registration
                return redirect_params("login", params={'registered': 'true'})
            except Exception as e:
                logger.error("Error creating user: %s", str(e), exc_info=True)
                form.add_error(
                    None, "An error occurred during registration. Please try again.")
    else:
        form = UserRegistrationForm()

    params = {
        "form": form,
    }
    return render(request, "bingosync/register.html", params)


@handle_ratelimit
@ratelimit_login
def login(request):
    """User login view."""
    if request.method == "POST":
        form = UserLoginForm(request.POST)
        if form.is_valid():
            username = form.cleaned_data['username']
            password = form.cleaned_data['password']
            remember_me = form.cleaned_data['remember_me']

            # Authenticate user
            user = authenticate(request, username=username, password=password)

            if user is not None:
                # Login successful
                auth_login(request, user)

                # Set session expiry AFTER logging in (auth_login resets it to
                # default)
                if remember_me:
                    # Remember for 2 weeks
                    request.session.set_expiry(1209600)  # 2 weeks in seconds
                else:
                    # Session expires when browser closes
                    request.session.set_expiry(0)

                # Explicitly save the session to ensure expiry is persisted
                request.session.save()

                # Log successful login
                logger.info(
                    "User logged in successfully: %s from IP: %s",
                    username,
                    request.META.get(
                        'REMOTE_ADDR',
                        'unknown'))

                # Check if there's a next parameter
                next_url = request.GET.get('next')
                if next_url:
                    return redirect(next_url)
                
                # Back to the home page after login
                return redirect("landing")
            else:
                # Login failed - create a new form with the error
                logger.warning(
                    "Failed login attempt for username: %s from IP: %s",
                    username,
                    request.META.get(
                        'REMOTE_ADDR',
                        'unknown'))
                # Re-create form with original data and add error
                form = UserLoginForm(request.POST)
                form.is_valid()  # Trigger validation to populate cleaned_data
                form.add_error(None, "Invalid username or password.")
    else:
        form = UserLoginForm()

    # Check if user was just registered
    registered = request.GET.get('registered') == 'true'

    params = {
        "form": form,
        "registered": registered,
    }
    return render(request, "bingosync/login.html", params)


def logout(request):
    """User logout view."""
    if request.user.is_authenticated:
        username = request.user.username
        auth_logout(request)
        logger.info("User logged out: %s", username)

    # Redirect to landing page after logout
    return redirect("landing")


@handle_ratelimit
@ratelimit_login
def room_view(request, encoded_room_uuid):
    room = Room.get_for_encoded_uuid_or_404(encoded_room_uuid)
    try:
        if request.method == "POST":
            join_form = JoinRoomForm(request.POST)
            if join_form.is_valid():
                try:
                    # Pass the authenticated user to create_player
                    user = request.user if request.user.is_authenticated else None
                    player = join_form.create_player(user=user)
                    _save_session_player(request.session, player)
                    return redirect_params(
                        "room_view", encoded_room_uuid=encoded_room_uuid, params={
                            'password': join_form.cleaned_data['passphrase']})
                except ValidationError as e:
                    # Handle one-room-per-user validation error
                    join_form.add_error(None, str(e))
                    room = Room.get_for_encoded_uuid_or_404(encoded_room_uuid)
                    return _join_room(request, join_form, room)
            else:
                room = Room.get_for_encoded_uuid_or_404(encoded_room_uuid)
                return _join_room(request, join_form, room)
        else:
            initial_values = {
                "game_type": room.current_game.game_type.group.value,
                "variant_type": room.current_game.game_type.value,
                "lockout_mode": room.current_game.lockout_mode.value,
                "fog_of_war": room.current_game.fog_of_war,
                "hide_card": room.hide_card,
            }
            new_card_form = RoomForm(initial=initial_values)
            new_card_form.helper.layout = Layout(
                "game_type",
                "variant_type",
                "custom_json",
                "lockout_mode",
                "seed",
                "hide_card",
                "fog_of_war",
            )
            new_card_form.helper['variant_type'].wrap(
                Field, wrapper_class='hidden')
            new_card_form.helper['custom_json'].wrap(
                Field, wrapper_class='hidden')
            player = _get_session_player(request.session, room)
            
            # Prevent spectators from accessing inactive rooms
            if player.is_observer and not room.active:
                # Clear their session and redirect to landing
                _clear_session_player(request.session, room)
                return redirect_params('landing', params={'error': 'room_inactive'})
            
            params = {
                "room": room,
                "game": room.current_game,
                "player": player,
                "room_settings": room.settings_for(player),
                "seed_visible": room.seed_visible_to(player),
                "can_change_own_role": _can_change_own_role(player),
                "can_generate_board": can_generate_board(player),
                "role_choices": [(Role.PLAYER, "Player"), (Role.COUNTER, "Counter"),
                                 (Role.SPECTATOR, "Spectator"),
                                 (Role.COMMENTATOR, "Commentator")],
                "sockets_url": SOCKETS_URL,
                "new_card_form": new_card_form,
                "temporary_socket_key": _create_temporary_socket_key(player)
            }
            # A hide-card room covers the board on every page load; the
            # player reveals it again (announced in chat each time). The OBS
            # source keeps its own reveal (board_hidden_for).
            from bingosync.obs import starred_slots
            params["board_hidden"] = room.hide_card
            params["starred_slots"] = starred_slots(player)
            # A user has one permanent OBS link for every room; someone
            # without an account gets one for this room
            if player.user_id and request.user.is_authenticated:
                token = request.user.ensure_obs_token()
                from bingosync.obs import obs_target
                source = obs_target(request.user)
                params["obs_selected"] = (
                    source is not None and source.room_id == room.id)
            else:
                token = player.ensure_obs_token()
            params["obs_url"] = reverse("obs_stream", args=[token])
            return render(request, "bingosync/bingosync.html", params)
    except NotAuthenticatedError:
        join_form = JoinRoomForm.for_room(room, user=request.user)
        if 'password' in request.GET:
            join_form.initial['passphrase'] = request.GET['password']
        return _join_room(request, join_form, room)


@xframe_options_exempt
def room_stream(request, encoded_room_uuid):
    room = Room.get_for_encoded_uuid_or_404(encoded_room_uuid)
    params = {
        "room": room,
        "game": room.current_game,
        # The overlay is public, so it gets what an anonymous viewer may see.
        "room_settings": room.settings_for(None),
        "sockets_url": SOCKETS_URL,
        "temporary_socket_key": _create_anon_socket_key(room)
    }
    return render(request, "bingosync/stream.html", params)


# The room page's panels that can be popped out into a window of their own
POPOUT_PANELS = {
    "counts": "Counters' Counts",
    "players": "Players",
    "feed": "Room Feed",
}


def room_popout(request, encoded_room_uuid, panel):
    """One panel of the room page, alone in its own window, kept live.

    The window belongs to someone already in the room (it uses their session
    to read the panel's data), but its socket is an anonymous one: opening or
    closing a pop-out never makes the player connect or disconnect.
    """
    if panel not in POPOUT_PANELS:
        raise Http404
    room = Room.get_for_encoded_uuid_or_404(encoded_room_uuid)
    try:
        player = _get_session_player(request.session, room)
    except NotAuthenticatedError:
        return redirect("room_view", encoded_room_uuid=encoded_room_uuid)
    if panel == "counts" and not check_permission(player, 'view_counts'):
        return HttpResponseForbidden("Only commentators can view the counts.")

    from bingosync.obs import board_hidden_for
    params = {
        "room": room,
        "game": room.current_game,
        "player": player,
        "panel": panel,
        "panel_title": POPOUT_PANELS[panel],
        "room_settings": room.settings_for(player),
        # The room page covers the card on every load; a pop-out has no cover
        # to click, so it follows whether this player has uncovered it.
        "board_hidden": board_hidden_for(player),
        "sockets_url": SOCKETS_URL,
        "temporary_socket_key": _create_anon_socket_key(room),
    }
    response = render(request, "bingosync/popout.html", params)
    response["Cache-Control"] = "no-store"
    return response


def popout_socket_key(request, encoded_room_uuid):
    """A fresh anonymous socket key for a pop-out's reconnect, for someone
    still in the room (see room_popout)."""
    room = Room.get_for_encoded_uuid_or_404(encoded_room_uuid)
    _get_session_player(request.session, room)
    return JsonResponse({"socket_key": _create_anon_socket_key(room)})


def _obs_subject_or_404(token):
    """(user, None) for an account's OBS token, (None, player) for an
    anonymous player's."""
    if token:
        user = User.objects.filter(obs_token=token).first()
        if user is not None:
            return user, None
        player = (Player.objects.select_related("room")
                  .filter(obs_token=token, user__isnull=True).first())
        if player is not None:
            return None, player
    raise Http404


@xframe_options_exempt
def obs_stream(request, obs_token):
    """A user's permanent OBS Browser Source: the board of the room they're in.

    The URL never changes; the page follows the user from room to room (see
    obs_state) and keeps their own board cover, so it only reveals a hidden
    card when that player does.
    """
    from bingosync.obs import (resolve_target, board_hidden_for, starred_slots,
                               fog_color_for)
    user, anon_player = _obs_subject_or_404(obs_token)
    player = resolve_target(user, anon_player)
    params = {"obs_token": obs_token, "player": None}
    if player is not None:
        room = player.room
        params.update({
            "room": room,
            "game": room.current_game,
            "player": player,
            "board_hidden": board_hidden_for(player),
            "starred_slots": starred_slots(player),
            "fog_color": fog_color_for(player),
            "room_settings": room.settings_for(None),
            "sockets_url": SOCKETS_URL,
            "temporary_socket_key": _create_anon_socket_key(room),
        })
    response = render(request, "bingosync/stream.html", params)
    response["Cache-Control"] = "no-store"
    return response


@xframe_options_exempt
def obs_state(request, obs_token):
    """What the OBS page should be showing; it reloads when this changes."""
    from bingosync.obs import obs_state as current_obs_state
    user, anon_player = _obs_subject_or_404(obs_token)
    response = JsonResponse(current_obs_state(user, anon_player))
    response["Cache-Control"] = "no-store"
    return response


@handle_ratelimit
@ratelimit_authenticated_action
def card_revealed(request):
    """The player uncovered the hidden card on their own screen.

    Any role may: it only tells that player's own OBS source to uncover, and
    exposes nothing (unlike board_revealed, which reveals the card to the room).
    """
    data = parse_body_json_or_400(request, required_keys=["room"])
    room = Room.get_for_encoded_uuid_or_404(data["room"])
    player = _get_session_player(request.session, room)
    if player is ANON_PLAYER or not player.pk:
        return HttpResponseForbidden("Join the room first.")
    CardReveal.objects.get_or_create(player=player, game=room.current_game)
    # Tell the room on every reveal, so everyone can see nobody peeks
    # unannounced. The client only calls this when the cover is actually
    # lifted, so each call is one reveal. The Gamemaster's reveal is announced
    # by board_revealed's own message.
    if room.hide_card and player.role != Role.GAMEMASTER:
        create_system_chat_message(
            player, room, f"{player.name} revealed the card")
    return HttpResponse("OK")


@handle_ratelimit
@ratelimit_authenticated_action
def star_square(request):
    """Star (or unstar) a square for the player, so their OBS shows it too.

    Any role may star: it's a private marker that tells nobody else anything.
    """
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    data = parse_body_json_or_400(request, required_keys=["room", "slot", "starred"])
    room = Room.get_for_encoded_uuid_or_404(data["room"])
    player = _get_session_player(request.session, room)
    if player is ANON_PLAYER or not player.pk:
        return HttpResponseForbidden("Join the room first.")
    game = room.current_game
    try:
        slot = int(data["slot"])
    except (TypeError, ValueError):
        return HttpResponseBadRequest("Bad slot.")
    if not 1 <= slot <= len(game.squares):
        return HttpResponseBadRequest("Bad slot.")
    if data["starred"]:
        from bingosync.obs import board_hidden_for
        if board_hidden_for(player):
            return HttpResponseForbidden("Reveal the card before starring.")
        StarredSquare.objects.get_or_create(player=player, game=game, slot=slot)
    else:
        StarredSquare.objects.filter(player=player, game=game, slot=slot).delete()
    return HttpResponse("OK")


@handle_ratelimit
@ratelimit_authenticated_action
def obs_regenerate(request):
    """Replace the user's OBS token, so a leaked link stops working."""
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    if request.user.is_authenticated:
        token = request.user.ensure_obs_token(regenerate=True)
    else:
        data = parse_body_json_or_400(request, required_keys=["room"])
        room = Room.get_for_encoded_uuid_or_404(data["room"])
        player = _get_session_player(request.session, room)
        if player is ANON_PLAYER or not player.pk or player.user_id:
            return HttpResponseForbidden("Join the room first.")
        token = player.ensure_obs_token(regenerate=True)
    return JsonResponse({"url": reverse("obs_stream", args=[token])})


@handle_ratelimit
@ratelimit_authenticated_action
def obs_select_room(request):
    """Make a room the one the user's OBS link shows (or stop doing so)."""
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    if not request.user.is_authenticated:
        return HttpResponseForbidden("Log in to use an OBS link.")
    data = parse_body_json_or_400(request, required_keys=["room", "selected"])
    room = Room.get_for_encoded_uuid_or_404(data["room"])
    user = request.user
    if not Player.objects.filter(room=room, user=user).exists():
        return HttpResponseForbidden("You are not in that room.")
    from bingosync.obs import obs_target
    if data["selected"]:
        user.obs_room = room
        user.save(update_fields=["obs_room"])
    elif user.obs_room_id == room.id:
        # Unticking hands the link to another live room, if there is one
        user.obs_room = None
        user.save(update_fields=["obs_room"])
    source = obs_target(user)
    return JsonResponse({
        "selected": source is not None and source.room_id == room.id})


def _join_room(request, join_form, room):
    params = {
        "form": join_form,
        "room": room,
        "encoded_room_uuid": room.encoded_uuid,
    }
    return render(request, "bingosync/join_room.html", params)


def room_board(request, encoded_room_uuid):
    room = Room.get_for_encoded_uuid_or_404(encoded_room_uuid)
    board = room.current_game.board
    return JsonResponse(board, safe=False)


@handle_ratelimit
@ratelimit_public_api
def public_room(request, encoded_room_uuid):
    """A room's non-sensitive state as JSON, readable by anyone with the room
    link (stream overlays, bots). See bingosync.public_api for what it omits."""
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])
    from bingosync.public_api import room_public_json
    room = Room.get_for_encoded_uuid_or_404(encoded_room_uuid)
    data = room_public_json(room)
    if data is None:
        raise Http404
    response = JsonResponse(data)
    response["Access-Control-Allow-Origin"] = "*"
    response["Cache-Control"] = "no-store"
    return response


def room_scores(request, encoded_room_uuid):
    room = Room.get_for_encoded_uuid_or_404(encoded_room_uuid)
    colors = [
        item.name for sublist in room.current_game.squares for item in sublist.color.colors]
    colors = [color for color in colors if color != "blank"]
    colorsDict = {}
    for color in colors:
        if color not in colorsDict:
            colorsDict[color] = 0
        colorsDict[color] += 1
    return JsonResponse(colorsDict, safe=False)


def room_scores2(request, encoded_room_uuid):
    # TODO: Unify this with
    colorNames = [
        "orange",
        "red",
        "blue",
        "green",
        "purple",
        "navy",
        "teal",
        "forest",
        "pink",
        "yellow",
    ]
    lines = [
        [1, 2, 3, 4, 5],  # r1
        [6, 7, 8, 9, 10],  # r2
        [11, 12, 13, 14, 15],  # r3
        [16, 17, 18, 19, 20],  # r4
        [21, 22, 23, 24, 25],  # r5
        [1, 6, 11, 16, 21],  # c1
        [2, 7, 12, 17, 22],  # c2
        [3, 8, 13, 18, 23],  # c3
        [4, 9, 14, 19, 24],  # c4
        [5, 10, 15, 20, 25],  # c5
        [1, 7, 13, 19, 25],  # rtlbr
        [5, 9, 13, 17, 21],  # rtlbr
    ]

    room = Room.get_for_encoded_uuid_or_404(encoded_room_uuid)
    squareColors = [
        (sublist.slot, item.name)
        for sublist in room.current_game.squares
        for item in sublist.color.colors
        if item.name != "blank"
    ]
    colorSquares = {}
    for color in colorNames:
        colorSquares[color] = []
    for (slot, color) in squareColors:
        print(slot, color)
        colorSquares[color].append(slot)

    res = {}
    for color in colorNames:
        squares = colorSquares[color]
        count = len(squares)
        linesCount = sum((all(slot in squares for slot in line))
                         for line in lines)
        res[color] = {"score": count, "lines": linesCount}

    return JsonResponse(res, safe=False)


# AJAX view to render the room settings panel
def room_settings(request, encoded_room_uuid):
    from bingosync.cache import get_room_settings
    
    room = Room.get_for_encoded_uuid(encoded_room_uuid)
    # Whoever is asking decides whether the seed is included; a viewer who
    # isn't in the room is treated as anonymous.
    try:
        viewer = _get_session_player(request.session, room)
    except NotAuthenticatedError:
        viewer = None
    panel = loader.get_template("bingosync/room_settings_panel.html").render(
        {"game": room.current_game, "room": room,
         "seed_visible": room.seed_visible_to(viewer),
         "can_generate_board": can_generate_board(viewer)}, request)

    # Use cached room settings
    settings = room.settings_for(viewer, get_room_settings(room))

    return JsonResponse({"panel": panel, "settings": settings})


def room_players(request, encoded_room_uuid):
    """The room's connected players, as the players panel lists them.

    The page renders the panel once and then follows socket events, so an
    event it misses (a reload, a dropped socket) would stay wrong. The panel
    re-syncs from this, which is the authority, on every (re)connect, after
    every player event and on a timer.
    """
    room = Room.get_for_encoded_uuid_or_404(encoded_room_uuid)
    try:
        _get_session_player(request.session, room)
    except NotAuthenticatedError:
        return HttpResponseForbidden("Join the room to see its players.")

    connected = room.connected_players
    # A color is labelled with its player's name when exactly one player uses
    # it (the same rule as Room.color_label, from one query's worth of data)
    users_of = {}
    for player in connected:
        if player.role == Role.PLAYER:
            users_of.setdefault(player.color, []).append(player.name)

    players = []
    for player in connected:
        data = player.to_json()
        color = player.monitoring_color
        if color:
            names = users_of.get(color, [])
            data["monitored_label"] = names[0] if len(names) == 1 else color.name
        else:
            data["monitored_label"] = None
        players.append(data)
    response = JsonResponse({"players": players})
    response["Cache-Control"] = "no-store"
    return response


@handle_ratelimit
@ratelimit_authenticated_action
def new_card(request):
    if request.method != 'PUT':
        return HttpResponseBadRequest("Method not allowed")

    if not request.body:
        return HttpResponseBadRequest("Empty request body")

    data = json.loads(request.body.decode("utf8"))

    room = Room.get_for_encoded_uuid(data["room"])
    player = _get_session_player(request.session, room)

    # Board generation is allowed for the Gamemaster, or any Player when the
    # room has no Gamemaster.
    if not can_generate_board(player):
        return HttpResponseForbidden(
            "You do not have permission to generate a new board.")

    lockout_mode = LockoutMode.for_value(int(data["lockout_mode"]))
    try:
        fog_of_war = True if data["fog_of_war"] == "on" else False
    except BaseException:
        fog_of_war = False
    hide_card = data["hide_card"]
    seed = data["seed"]
    custom_json = data.get("custom_json", "")

    # create new game
    game_type = GameType.for_value(int(data["game_type"]))
    try:
        # variant_type is not sent if the game only has 1 variant, so use it if
        # it's present but fall back to the regular game_type otherwise
        if "variant_type" in data:
            game_type = GameType.for_value(int(data["variant_type"]))
    except ValueError:
        pass

    generator = game_type.generator_instance()

    try:
        # Always use 5x5 board
        custom_board = generator.validate_custom_json(custom_json, size=5)
    except InvalidBoardException as e:
        return HttpResponseBadRequest("Invalid board: " + str(e))

    if not seed:
        seed = "" if game_type.uses_seed else "0"

    try:
        # Always use 5x5 board
        # Use caching for board generation by seed
        from bingosync.cache import get_board_by_seed
        
        # Only cache if we have a valid seed (not empty/random)
        if seed and seed != "":
            def generate_board(s):
                return game_type.generator_instance().get_card(s, custom_board, 5)
            
            seed, board_json = get_board_by_seed(seed, generate_board)
        else:
            # Don't cache random boards (empty seed)
            seed, board_json = game_type.generator_instance().get_card(seed, custom_board, 5)
    except GeneratorException as e:
        return HttpResponseBadRequest(str(e))

    with transaction.atomic():
        Game.from_board(
            board_json,
            room=room,
            game_type_value=game_type.value,
            lockout_mode_value=lockout_mode.value,
            seed=seed,
            fog_of_war=fog_of_war)

        if hide_card != room.hide_card:
            room.hide_card = hide_card
        room.update_active()  # This saves the room

        # The game just replaced counts as a completed game for its players.
        _record_game_played(room)

        new_card_event = NewCardEvent(
            player=player,
            player_color_value=player.color.value,
            game_type_value=game_type.value,
            seed=seed,
            hide_card=hide_card,
            fog_of_war=fog_of_war)
        new_card_event.save()
    publish_new_card_event(new_card_event)

    return HttpResponse("Recieved data: " + str(data))


def history(request):
    hide_solo = request.GET.get('hide_solo')

    if hide_solo:
        base_rooms = Room.get_with_multiple_players()
    else:
        base_rooms = Room.objects.all()

    room_list = base_rooms.order_by("-created_date")
    paginator = Paginator(room_list, 10)  # Show 25 contacts per page

    page = request.GET.get('page')
    try:
        rooms = paginator.page(page)
    except PageNotAnInteger:
        # If page is not an integer, deliver first page.
        rooms = paginator.page(1)
    except EmptyPage:
        # If page is out of range (e.g. 9999), deliver last page of results.
        rooms = paginator.page(paginator.num_pages)

    params = {
        'hide_solo': hide_solo,
        'rooms': rooms,
    }
    return render(request, "bingosync/history.html", params)


def about(request):
    return render(request, "bingosync/about.html")


def privacy(request):
    """Privacy notice (GDPR Articles 13/14): what's collected, why, for how
    long, and how to exercise your rights."""
    from django.conf import settings
    return render(request, "bingosync/privacy.html", {
        "controller_name": settings.PRIVACY_CONTROLLER_NAME,
        "contact_email": settings.PRIVACY_CONTACT_EMAIL,
        "server_location": settings.PRIVACY_SERVER_LOCATION,
        "uses_error_reporting": bool(settings.SENTRY_DSN),
    })


def export_account(request):
    """Everything stored about the logged-in user, as a JSON download (GDPR
    rights of access and portability)."""
    if not request.user.is_authenticated:
        return redirect("login")
    user = request.user
    players = Player.objects.filter(user=user).select_related("room")
    data = {
        "account": {
            "username": user.username,
            "email": user.email,
            "date_joined": user.date_joined.isoformat(),
            "last_login": user.last_login.isoformat() if user.last_login else None,
        },
        "stats": {
            "games_played": user.total_games_played,
            "squares_marked": user.total_squares_marked,
            "bingos_completed": user.total_bingos_completed,
            "wins": user.wins,
            "losses": user.losses,
        },
        "rooms": [{
            "room": player.room.name,
            "joined": player.created_date.isoformat(),
            "name_shown": player.name,
            "role": player.role,
            "color": player.color.name,
        } for player in players],
        "chat_messages": [{
            "room": event.player.room.name,
            "time": event.timestamp.isoformat(),
            "text": event.body,
        } for event in ChatEvent.objects.filter(
            player__user=user, is_system_message=False
        ).select_related("player__room").order_by("timestamp")],
    }
    response = JsonResponse(data, json_dumps_params={"indent": 2})
    response["Content-Disposition"] = (
        f'attachment; filename="bingosync-{user.username}.json"')
    return response


DELETED_PLAYER_NAME = "deleted player"


def delete_account(request):
    """Delete the logged-in user's account (GDPR right to erasure). Their
    chat messages go too, and their name is removed from past rooms; the
    marks on old boards stay, attributed to nobody."""
    if not request.user.is_authenticated:
        return redirect("login")
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    user = request.user
    if not user.check_password(request.POST.get("password", "")):
        return redirect_params("user_profile", username=user.username,
                               params={"delete_error": "1"})

    with transaction.atomic():
        players = Player.objects.filter(user=user)
        for player in players.filter(room__active=True):
            if player.connected:
                _disconnect_player(player)
        ChatEvent.objects.filter(
            player__in=players, is_system_message=False).delete()
        players.update(name=DELETED_PLAYER_NAME)
        username = user.username
        auth_logout(request)
        user.delete()
    logger.info("Account deleted at the user's request: %s", username)
    return redirect_params("landing", params={"account_deleted": "1"})


def user_profile(request, username):
    """Public player profile: lifetime stats and achievements for one user."""
    from bingosync.achievements import evaluate_achievements

    profile_user = get_object_or_404(User, username__iexact=username)
    is_own_profile = request.user == profile_user

    stats = [
        ("Wins", profile_user.wins),
        ("Losses", profile_user.losses),
        ("Win rate", f"{profile_user.win_rate:.0f}%"),
        ("Bingos", profile_user.total_bingos_completed),
        ("Squares marked", profile_user.total_squares_marked),
        ("Games played", profile_user.total_games_played),
    ]
    achievements = evaluate_achievements(profile_user)
    earned_count = sum(1 for a in achievements if a["earned"])
    return render(request, "bingosync/profile.html", {
        "profile_user": profile_user,
        "stats": stats,
        "achievements": achievements,
        "earned_count": earned_count,
        "is_own_profile": is_own_profile,
        "delete_error": request.GET.get("delete_error") == "1",
    })


def room_feed(request, encoded_room_uuid):
    room = Room.get_for_encoded_uuid_or_404(encoded_room_uuid)
    # lookup the player to force authentication
    viewer = _get_session_player(request.session, room)
    events_to_return = []
    all_included = True

    if request.GET.get('full') == 'true':
        events_to_return = Event.get_all_for_room(room)
    else:
        recent_events = Event.get_all_recent_for_room(room)
        events_to_return = recent_events["events"]
        all_included = recent_events["all_included"]

    all_jsons = [event.to_json() for event in events_to_return]
    if not room.seed_visible_to(viewer):
        for event_json in all_jsons:
            if event_json.get("type") == "new-card":
                event_json["seed"] = None
    return JsonResponse(
        {'events': all_jsons, 'allIncluded': all_included}, safe=False)


def room_disconnect(request, encoded_room_uuid):
    room = Room.get_for_encoded_uuid_or_404(encoded_room_uuid)

    # Leave the room now rather than when the websocket server notices the
    # page closed (which it can only report after its grace period)
    try:
        player = _get_session_player(request.session, room)
    except NotAuthenticatedError:
        player = None
    if player is not None and player is not ANON_PLAYER:
        _disconnect_player(player)

    # Clear current_room for authenticated users
    if request.user.is_authenticated and request.user.current_room == room:
        request.user.current_room = None
        request.user.save()

    _clear_session_player(request.session, room)
    
    return redirect("landing")


@handle_ratelimit
@ratelimit_authenticated_action
def goal_selected(request):
    data = parse_body_json_or_400(
        request, required_keys=[
            "room", "slot", "color", "remove_color"])

    room = Room.get_for_encoded_uuid_or_404(data["room"])
    player = _get_session_player(request.session, room)

    # Check permission to mark squares
    if not check_permission(player, 'mark_square'):
        return HttpResponseForbidden(
            "You do not have permission to mark squares.")

    game = room.current_game
    slot = int(data["slot"])
    color = Color.for_name(data["color"])
    remove_color = data["remove_color"]

    # A counter marks and unmarks for the color they count (fixing a
    # mistake either way); the mark is credited to that color's player.
    credited = player
    if player.role == Role.COUNTER:
        if player.monitoring_color is None:
            return HttpResponseBadRequest("Choose the color you're counting first.")
        if color != player.monitoring_color:
            return HttpResponseForbidden(
                "You can only mark goals of the color you're counting.")
        credited = _color_player(room, color)

    try:
        before = game.squares[slot - 1]
    except IndexError:
        return HttpResponseBadRequest(f"Invalid slot: {slot}")
    was_counted = (before.claim_status in COUNTED_CLAIM_STATUSES
                   and color in before.color.colors)
    marker = before.claimed_by

    # Marks are approved by default and count immediately. A counter can put
    # one in review afterwards (right-click on the board); see review_claim.
    goal_event = game.update_goal(player, slot, color, remove_color,
                                  claim_status='confirmed', claimed_by=credited)
    if not goal_event:
        return HttpResponseBadRequest("Blocked by Lockout")

    publish_goal_event(goal_event)

    if remove_color:
        # Marking it again later should alert its counters again
        CounterTally.forget_dismissal(game, color, slot)
        # Take back what the mark counted for
        if was_counted:
            _revoke_unmarked_goal(game, color, marker, slot)
    else:
        # A new mark may complete a lockout win and/or one or more bingos.
        _record_square_marked(credited)
        check_and_record_lockout_win(game, credited or player)
        check_and_record_bingos(game, credited)

    return HttpResponse("Recieved data: " + str(data))


def _color_player(room, color):
    """The player a color's marks are credited to: the first Player in the
    room with that color, or None when nobody plays it."""
    return Player.objects.filter(
        room=room, role=Role.PLAYER, color_value=color.value
    ).order_by('created_date', 'id').first()


@handle_ratelimit
@ratelimit_authenticated_action
def chat_message(request):
    data = parse_body_json_or_400(request, required_keys=["room", "text"])

    room = Room.get_for_encoded_uuid_or_404(data["room"])
    player = _get_session_player(request.session, room)
    text = data["text"]

    chat_event = ChatEvent(
        player=player,
        player_color_value=player.color.value,
        body=text)
    chat_event.save()
    publish_chat_event(chat_event)
    return HttpResponse("Recieved data: " + str(data))


@handle_ratelimit
@ratelimit_authenticated_action
def select_color(request):
    data = parse_body_json_or_400(request, required_keys=["room", "color"])

    room = Room.get_for_encoded_uuid_or_404(data["room"])
    player = _get_session_player(request.session, room)
    try:
        color = Color.for_name(data["color"])
    except IndexError:
        return HttpResponseBadRequest(f"Invalid color: {data['color']}")
    if color == Color.blank:
        return HttpResponseBadRequest("Invalid color: blank")

    # A Gamemaster may change another player's color by naming them
    target_uuid = data.get("target_player_uuid")
    if target_uuid and target_uuid != player.encoded_uuid:
        if not check_permission(player, 'assign_colors'):
            return HttpResponseForbidden(
                "You do not have permission to change other players' colors.")
        try:
            target_player = Player.get_for_encoded_uuid(target_uuid)
        except (Player.DoesNotExist, ValueError):
            return HttpResponseBadRequest("Target player not found.")
        if target_player.room != room:
            return HttpResponseForbidden("Target player is not in this room.")
        if target_player.role != Role.PLAYER:
            return HttpResponseBadRequest(
                "Only players' colors can be changed.")
        color_event = target_player.update_color(color, changed_by=player)
    else:
        color_event = player.update_color(color)
    publish_color_event(color_event)
    return HttpResponse("Received data: " + str(data))


@handle_ratelimit
@ratelimit_authenticated_action
def board_revealed(request):
    data = parse_body_json_or_400(request, required_keys=["room"])

    room = Room.get_for_encoded_uuid_or_404(data["room"])
    player = _get_session_player(request.session, room)

    # Check permission to reveal fog of war
    if not check_permission(player, 'reveal_fog'):
        return HttpResponseForbidden(
            "You do not have permission to reveal the board.")

    revealed_event = RevealedEvent(
        player=player,
        player_color_value=player.color.value)
    revealed_event.save()
    publish_revealed_event(revealed_event)
    return HttpResponse("Received data: " + str(data))


def create_system_chat_message(player, room, message_text, is_counter_message=False):
    """
    Create and broadcast a system chat message.
    
    Args:
        player: The player object to associate with the message (for event tracking)
        room: The room where the message should appear
        message_text: The text content of the system message
        is_counter_message: Whether this is a counter-related message (for chat filtering)
    """
    chat_event = ChatEvent(
        player=player,
        player_color_value=player.color.value,
        body=message_text,
        is_system_message=True
    )
    chat_event.save()
    # Add counter flag to the published JSON (not stored in DB)
    data = chat_event.to_json()
    if is_counter_message:
        data["is_counter_message"] = True
    data["room"] = room.encoded_uuid
    from bingosync.publish import _publish_json
    _publish_json(data, room)


def check_and_record_lockout_win(game, player):
    """Record a lockout win if `player`'s color has just reached the threshold.

    Colors claim squares; players are associated with a color, and players
    sharing one play as one. In lockout a square holds a single color, so the
    win condition is a color being first to a majority of counted squares (13
    on a 5x5); squares a counter has put in review still count
    (COUNTED_CLAIM_STATUSES). Safe to call after any square is marked: it
    no-ops outside lockout, once a game already has a winner, or before the
    threshold is met. On a win it records the winner (the player whose mark
    won it) once, updates win/loss stats for every player, and announces it.

    Returns the winning Player, or None.
    """
    if game.lockout_mode != LockoutMode.lockout or game.winner_id is not None:
        return None

    color = player.color
    threshold = _lockout_threshold(game)
    if _counted_square_count(game, color) < threshold:
        return None

    with transaction.atomic():
        game.winner = player
        game.save(update_fields=['winner'])
        _record_win_loss(game, color)

    label = game.room.color_label(color)
    create_system_chat_message(
        player, game.room,
        f"{label} reached {threshold} goals and won the game!")

    # Transient celebration signal for the winner pop-up (the chat message
    # above is the persistent record; this drives the confetti overlay).
    from bingosync.publish import _publish_json
    _publish_json({
        "type": "game_won",
        "winner": label,
        "goals": threshold,
    }, game.room)
    return player


def _lockout_threshold(game):
    """Majority of the board (13 on a 5x5); derived so it holds for any size."""
    return game.size * game.size // 2 + 1


def _counted_square_count(game, color):
    """How many squares `color` holds that count toward a lockout win."""
    return sum(
        1 for square in Square.objects.filter(
            game=game, claim_status__in=COUNTED_CLAIM_STATUSES)
        if color in square.color.colors)


def _record_win_loss(game, winning_color, delta=1):
    """Give every logged-in Player of the winning color a win and every other
    logged-in Player a loss.

    Only Player-role participants with a linked account are scored; spectators,
    counters, and the gamemaster are not. `delta=-1` takes them back again
    (used when unmarking a goal withdraws a win).
    """
    scored_players = Player.objects.filter(
        room=game.room, role=Role.PLAYER).exclude(user__isnull=True)
    for scored in scored_players:
        field = 'wins' if scored.color == winning_color else 'losses'
        User.objects.filter(pk=scored.user_id).update(**{field: F(field) + delta})


def _board_lines(size):
    """Every winning line on a size x size board as (key, [slot, ...]).

    Keys are stable ("row-0", "col-3", "diag-main", "diag-anti") so they can be
    stored and matched across calls. Slots are 1-indexed to match Square.slot.
    """
    lines = []
    for r in range(size):
        lines.append((f"row-{r}", [r * size + c + 1 for c in range(size)]))
    for c in range(size):
        lines.append((f"col-{c}", [r * size + c + 1 for r in range(size)]))
    lines.append(("diag-main", [i * size + i + 1 for i in range(size)]))
    lines.append(("diag-anti", [i * size + (size - 1 - i) + 1 for i in range(size)]))
    return lines


def check_and_record_bingos(game, player):
    """Credit any newly completed lines for `player` and count them as bingos.

    A line counts only when all of its squares are counted marks in the
    player's color (confirmed or in review; rejected/unmarked squares don't
    count). A line belongs to the color, so it's credited once per color, to
    the player whose mark completed it; teammates sharing the color (or the
    same person rejoining as a new player) aren't credited it again.
    Increments the player's total_bingos_completed. Applies in both lockout
    and non-lockout. Returns the number of newly completed lines.
    """
    if not player or player.is_observer:
        return 0

    player_color = player.color
    confirmed_slots = {
        square.slot
        for square in Square.objects.filter(
            game=game, claim_status__in=COUNTED_CLAIM_STATUSES)
        if player_color in square.color.colors
    }

    already = set(
        CompletedLine.objects.filter(
            game=game, player__room=game.room,
            player__color_value=player_color.value)
        .values_list('line', flat=True))

    new_lines = [
        CompletedLine(game=game, player=player, line=key)
        for key, slots in _board_lines(game.size)
        if key not in already and all(slot in confirmed_slots for slot in slots)
    ]
    if not new_lines:
        return 0

    CompletedLine.objects.bulk_create(new_lines, ignore_conflicts=True)
    if player.user_id:
        User.objects.filter(pk=player.user_id).update(
            total_bingos_completed=F('total_bingos_completed') + len(new_lines))
    return len(new_lines)


def _record_square_marked(player):
    """Count one confirmed square mark toward the player's lifetime total."""
    if player and player.user_id:
        User.objects.filter(pk=player.user_id).update(
            total_squares_marked=F('total_squares_marked') + 1)


def _revoke_unmarked_goal(game, color, marker, slot):
    """Take back what a counted mark earned, once it's unmarked (by a
    player, or by a counter fixing a mistake).

    `color` has already been removed from the square. Takes the square off
    its marker's lifetime total, drops the color's bingo lines through it
    (and those bingos from the totals of whoever was credited), and
    withdraws a lockout win that no longer holds.
    """
    if marker and marker.user_id and marker.color == color:
        User.objects.filter(
            pk=marker.user_id, total_squares_marked__gt=0).update(
            total_squares_marked=F('total_squares_marked') - 1)

    lines_through_slot = [
        key for key, slots in _board_lines(game.size) if slot in slots]
    broken_lines = CompletedLine.objects.filter(
        game=game, player__room=game.room, player__color_value=color.value,
        line__in=lines_through_slot)
    removed_per_user = {}
    for user_id in broken_lines.values_list('player__user_id', flat=True):
        if user_id:
            removed_per_user[user_id] = removed_per_user.get(user_id, 0) + 1
    broken_lines.delete()
    for user_id, removed in removed_per_user.items():
        User.objects.filter(pk=user_id).update(
            total_bingos_completed=Greatest(
                F('total_bingos_completed') - removed, 0))

    winner = game.winner
    if winner is not None and winner.color == color:
        remaining = _counted_square_count(game, color)
        if remaining < _lockout_threshold(game):
            with transaction.atomic():
                game.winner = None
                game.save(update_fields=['winner'])
                # Reverses the win/loss given to the room's current Players.
                _record_win_loss(game, color, delta=-1)
            create_system_chat_message(
                winner, game.room,
                f"{game.room.color_label(color)}'s win was withdrawn after a "
                f"goal was unmarked ({remaining} goals).")
            # Transient: takes down any winner pop-up still showing.
            from bingosync.publish import _publish_json
            _publish_json({"type": "win_withdrawn"}, game.room)


def _record_game_played(room):
    """Credit a completed game to each logged-in Player in the room.

    Called when a new card replaces the current game, so the game that just
    ended counts once for every Player who was in the room. Spectators,
    counters, and the gamemaster are not credited.
    """
    user_ids = (
        Player.objects.filter(room=room, role=Role.PLAYER)
        .exclude(user__isnull=True)
        .values_list('user_id', flat=True))
    User.objects.filter(pk__in=list(user_ids)).update(
        total_games_played=F('total_games_played') + 1)


@handle_ratelimit
@ratelimit_authenticated_action
def assign_role(request):
    """Assign a role to a player in the room. Only Gamemaster can change roles."""
    data = parse_body_json_or_400(
        request,
        required_keys=[
            "room",
            "target_player_uuid",
            "new_role"])

    room = Room.get_for_encoded_uuid_or_404(data["room"])
    player = _get_session_player(request.session, room)

    # Check permission to assign roles (anyone may change their own when
    # there's no Gamemaster to do it)
    changing_own_role = data["target_player_uuid"] == player.encoded_uuid
    if not (check_permission(player, 'assign_roles')
            or (changing_own_role and _can_change_own_role(player))):
        return HttpResponseForbidden(
            "You do not have permission to assign roles.")

    # Get the target player
    try:
        target_player = Player.get_for_encoded_uuid(data["target_player_uuid"])
    except Player.DoesNotExist:
        return HttpResponseBadRequest("Target player not found.")

    # Verify target player is in the same room
    if target_player.room != room:
        return HttpResponseForbidden("Target player is not in this room.")

    # Validate the new role
    from bingosync.models.enums import Role
    new_role = data["new_role"]
    valid_roles = [role[0] for role in Role.choices]
    if new_role not in valid_roles:
        return HttpResponseBadRequest(f"Invalid role: {new_role}")

    # Store old role for event
    old_role = target_player.role
    
    # RULE 1: Gamemaster role cannot be transferred after room creation
    # Prevent changing anyone TO Gamemaster
    if new_role == Role.GAMEMASTER:
        return HttpResponseBadRequest(
            "Gamemaster role can only be assigned at room creation. "
            "It cannot be transferred to another user."
        )
    
    # RULE 2: Gamemaster cannot change their own role
    # (Gamemaster role is permanent once assigned)
    if player.role == Role.GAMEMASTER and target_player.uuid == player.uuid:
        return HttpResponseBadRequest(
            "Gamemaster cannot change their own role. "
            "The Gamemaster role is permanent and cannot be transferred."
        )
    
    # RULE 3: Gamemaster cannot be changed to another role by anyone
    # (This prevents GM from being demoted by themselves or others)
    if old_role == Role.GAMEMASTER:
        return HttpResponseBadRequest(
            "Gamemaster role cannot be changed. "
            "The Gamemaster role is permanent and cannot be transferred."
        )

    # Normal role change (Player <-> Counter <-> Spectator)
    with transaction.atomic():
        target_player.role = new_role

        # Only counters count a color
        if new_role != Role.COUNTER:
            target_player.monitoring_color_value = None

        target_player.save()

        # Create role change event
        role_change_event = RoleChangeEvent(
            player=player,
            player_color_value=player.color.value,
            target_player=target_player,
            old_role=old_role,
            new_role=new_role
        )
        role_change_event.save()
        
        # Create system chat message
        role_display_names = {
            Role.GAMEMASTER: "Gamemaster",
            Role.PLAYER: "Player",
            Role.COUNTER: "Counter",
            Role.SPECTATOR: "Spectator",
            Role.COMMENTATOR: "Commentator",
        }
        role_name = role_display_names.get(new_role, new_role)
        if changing_own_role:
            message = f"{target_player.name} switched to the {role_name} role"
        else:
            message = f"{target_player.name} has been assigned the {role_name} role"
        create_system_chat_message(player, room, message)

    # Broadcast the role change
    publish_role_change_event(role_change_event)

    return HttpResponse("Role changed successfully")


def _can_change_own_role(player):
    """Everyone but the Gamemaster picks their own role, with or without a
    Gamemaster in the room, so the Gamemaster doesn't have to do it for them."""
    return player.role != Role.GAMEMASTER




@handle_ratelimit
@ratelimit_authenticated_action
def remove_player(request):
    """Remove a player from the room. Only Gamemaster can remove players."""
    data = parse_body_json_or_400(
        request,
        required_keys=[
            "room",
            "target_player_uuid"])

    room = Room.get_for_encoded_uuid_or_404(data["room"])
    player = _get_session_player(request.session, room)

    # Check permission to remove players
    if not check_permission(player, 'remove_players'):
        return HttpResponseForbidden(
            "You do not have permission to remove players.")

    # Get the target player
    try:
        target_player = Player.get_for_encoded_uuid(data["target_player_uuid"])
    except Player.DoesNotExist:
        return HttpResponseBadRequest("Target player not found.")

    # Verify target player is in the same room
    if target_player.room != room:
        return HttpResponseForbidden("Target player is not in this room.")

    # Prevent removing yourself
    if target_player.uuid == player.uuid:
        return HttpResponseBadRequest("You cannot remove yourself from the room.")

    # Create disconnection event before removing
    from bingosync.models.events import ConnectionEvent
    disconnected_event = ConnectionEvent.make_disconnected_event(target_player)
    disconnected_event.save()

    # Broadcast the disconnection
    from bingosync.publish import publish_connection_event
    publish_connection_event(disconnected_event)

    # Remove the player
    target_player.delete()

    # Update room active status
    # Note: Room can continue without Gamemaster until all players/counters disconnect
    room.update_active()

    return HttpResponse("Player removed successfully")


@handle_ratelimit
@ratelimit_authenticated_action
def assign_counter(request):
    """Set which color a counter is counting.

    Colors claim squares; a counter reviews a color's goals, whoever marked
    them, and takes on that color itself. `monitored_color` is a color name,
    or null to stop counting.

    Can be called by:
    - Gamemaster: to assign any counter
    - Counter: to assign themselves
    """
    data = parse_body_json_or_400(
        request,
        required_keys=[
            "room",
            "counter_player_uuid",
            "monitored_color"])

    room = Room.get_for_encoded_uuid_or_404(data["room"])
    player = _get_session_player(request.session, room)

    # Get the counter player
    try:
        counter_player = Player.get_for_encoded_uuid(data["counter_player_uuid"])
    except Player.DoesNotExist:
        return HttpResponseBadRequest("Counter player not found.")

    # Verify counter player is in the same room
    if counter_player.room != room:
        return HttpResponseForbidden("Counter player is not in this room.")

    # Verify counter player has Counter role
    if counter_player.role != Role.COUNTER:
        return HttpResponseBadRequest("Player must have Counter role to be assigned as a counter.")

    # The color to count (null to stop counting)
    monitored_color = None
    color_name = data.get("monitored_color")
    if color_name and color_name != "null":
        try:
            monitored_color = Color.for_name(color_name)
        except IndexError:
            return HttpResponseBadRequest(f"Unknown color: {color_name}")
        if monitored_color == Color.blank:
            return HttpResponseBadRequest("Choose a color to count.")

    # Check permissions
    # Gamemaster can assign any counter
    # Counter can assign themselves
    is_gamemaster = check_permission(player, 'assign_roles')
    is_self_assignment = (counter_player.uuid == player.uuid and player.role == Role.COUNTER)
    
    if not (is_gamemaster or is_self_assignment):
        return HttpResponseForbidden(
            "You do not have permission to assign counters. "
            "Only Gamemaster can assign counters, or Counters can assign themselves.")

    # Perform the assignment
    color_event = None
    with transaction.atomic():
        counter_player.monitoring_color_value = (
            monitored_color.value if monitored_color else None)
        counter_player.save(update_fields=['monitoring_color_value'])
        # The counter shows in the color they're counting
        if monitored_color and counter_player.color != monitored_color:
            color_event = counter_player.update_color(monitored_color)

        # Create counter assignment event
        counter_assignment_event = CounterAssignmentEvent(
            player=player,
            player_color_value=player.color.value,
            counter_player=counter_player,
            monitored_color_value=monitored_color.value if monitored_color else None
        )
        counter_assignment_event.save()

        # Create system chat message
        if monitored_color:
            message = f"{counter_player.name} is now counting {room.color_label(monitored_color)}"
        else:
            message = f"{counter_player.name} is no longer counting"
        create_system_chat_message(player, room, message, is_counter_message=True)

    # Broadcast the color change, then the assignment
    if color_event:
        publish_color_event(color_event)
    publish_counter_assignment_event(counter_assignment_event)

    return HttpResponse("Counter assigned successfully")


@handle_ratelimit
@ratelimit_authenticated_action
def review_claim(request):
    """
    Counter reviews a goal marked by the player they're counting for.

    Marks are approved by default. Actions:
    - under_review: put an approved goal in review (right-click on the board).
      It keeps counting while in review.
    - confirm: approve a goal that's in review, taking it out of review
      (right-click it again).
    To remove a mark that shouldn't be there, a counter unmarks it with a
    left-click (goal_selected), which takes back what it counted for.
    """
    data = parse_body_json_or_400(
        request,
        required_keys=[
            "room",
            "slot",
            "action"])

    room = Room.get_for_encoded_uuid_or_404(data["room"])
    counter = _get_session_player(request.session, room)

    # Verify the player is a counter
    if counter.role != Role.COUNTER:
        return HttpResponseForbidden("Only counters can review claims.")

    # Get the square
    game = room.current_game
    slot = int(data["slot"])
    
    try:
        square = game.squares[slot - 1]
    except IndexError:
        return HttpResponseBadRequest(f"Invalid slot: {slot}")

    # Colors claim squares: a counter reviews the squares holding the color
    # they're counting, whoever marked them.
    color = counter.monitoring_color
    if color is None:
        return HttpResponseForbidden("Choose the color you're counting first.")
    square_colors = square.color.colors
    if not square_colors or square_colors == [Color.blank]:
        return HttpResponseBadRequest("This square has no claim to review.")
    if color not in square_colors:
        return HttpResponseForbidden(
            "You can only review goals of the color you're counting.")

    # Validate action
    action = data["action"]
    valid_actions = ['under_review', 'confirm']
    if action not in valid_actions:
        return HttpResponseBadRequest(
            f"Invalid action: {action}. Must be one of: {', '.join(valid_actions)}")

    previous_status = square.claim_status
    if action == 'under_review' and previous_status != 'confirmed':
        return HttpResponseBadRequest(
            "Only an approved goal can be put in review.")
    # 'pending_decision' is the review state of the old flow, where marks
    # waited for a decision; accept it so such squares can still be settled.
    if action == 'confirm' and previous_status not in (
            'under_review', 'pending_decision'):
        return HttpResponseBadRequest("This goal isn't in review.")
    was_counted = previous_status in COUNTED_CLAIM_STATUSES

    # Perform the review action
    label = room.color_label(color)
    with transaction.atomic():
        # Whoever last marked the square (kept for lifetime stats)
        reviewed_player = square.claimed_by

        if action == 'under_review':
            square.claim_status = 'under_review'
            square.reviewed_by = counter
            square.save()
            message = f"{counter.name} put {label}'s {square.goal} in review"

        elif action == 'confirm':
            square.claim_status = 'confirmed'
            square.reviewed_by = counter
            square.save()
            message = f"{counter.name} approved {label}'s claim on {square.goal}"
            # Approving settles it: no "marked before counted" alert for
            # this counter once it's out of review
            if square.is_counted:
                tally = CounterTally.for_update(game, counter, color)
                tally.dismiss([square], slot)
                tally.save()

        # Create claim review event
        claim_review_event = ClaimReviewEvent(
            player=counter,
            player_color_value=counter.color.value,
            square=square,
            action=action,
            reviewed_player=reviewed_player
        )
        claim_review_event.save()
        
        # Create system chat message
        create_system_chat_message(counter, room, message, is_counter_message=True)

    # Broadcast the claim review
    from bingosync.publish import publish_claim_review_event
    publish_claim_review_event(claim_review_event)

    if action == 'confirm' and not was_counted and reviewed_player:
        # An old-flow claim that hadn't counted yet: count it now.
        _record_square_marked(reviewed_player)
        check_and_record_lockout_win(game, reviewed_player)
        check_and_record_bingos(game, reviewed_player)

    return HttpResponse("Claim reviewed successfully")


COUNTER_TALLY_ACTIONS = ("change", "save", "load", "clear", "reset", "dismiss",
                         "complete")


@handle_ratelimit
@ratelimit_counting
def counter_counts(request):
    """A counter's goal counts for the color they're counting (GET), or a
    change to them (POST). Private to that counter; nothing is broadcast.

    POST actions:
    - change (slot, delta 1 or -1): count a goal up or down; goals it
      triggers move with it
    - save / load / clear: the saved state Load goes back to after the
      runner loses in-game progress
    - reset: every count back to zero, saved state cleared
    - complete (slot): mark a goal with no count complete, or unmark it
    - dismiss (slot): hide the alert on a goal marked before it was counted
    """
    if request.method == "GET":
        data = request.GET
        if "room" not in data:
            return HttpResponseBadRequest("Missing room")
    elif request.method == "POST":
        data = parse_body_json_or_400(request, required_keys=["room", "action"])
    else:
        return HttpResponseNotAllowed(["GET", "POST"])

    room = Room.get_for_encoded_uuid_or_404(data["room"])
    counter = _get_session_player(request.session, room)
    if counter.role != Role.COUNTER:
        return HttpResponseForbidden("Only counters count goals.")
    color = counter.monitoring_color
    if color is None:
        return HttpResponseBadRequest("Choose the color you're counting first.")

    game = room.current_game
    squares = list(game.squares)
    if request.method == "GET":
        tally = CounterTally.objects.filter(
            game=game, counter=counter, color_value=color.value).first()
        if tally is None:
            tally = CounterTally(game=game, counter=counter,
                                 color_value=color.value)
        return JsonResponse(tally.to_json(squares))

    action = data["action"]
    if action not in COUNTER_TALLY_ACTIONS:
        return HttpResponseBadRequest(
            f"Invalid action: {action}. Must be one of: "
            f"{', '.join(COUNTER_TALLY_ACTIONS)}")
    try:
        slot = int(data["slot"]) if action in ("change", "dismiss", "complete") else None
        delta = int(data["delta"]) if action == "change" else None
    except (KeyError, TypeError, ValueError):
        return HttpResponseBadRequest("Missing or invalid slot or delta")

    try:
        with transaction.atomic():
            tally = CounterTally.for_update(game, counter, color)
            if action == "change":
                tally.change(squares, slot, delta)
            elif action == "save":
                tally.save_state()
            elif action == "load":
                tally.load_state()
            elif action == "clear":
                tally.clear_saved()
            elif action == "reset":
                tally.reset()
            elif action == "dismiss":
                tally.dismiss(squares, slot)
            elif action == "complete":
                tally.toggle_completed(squares, slot)
            tally.save()
    except CounterTally.Invalid as e:
        return HttpResponseBadRequest(str(e))
    return JsonResponse(tally.to_json(squares))


@handle_ratelimit
def commentator_counts(request):
    """Every counter's goal counts, for a commentator (GET).

    One entry per counter tally of the current game, each labelled with the
    player whose color it counts, so the commentator sees per player how far
    along each counted goal is. Read-only; counters' saved snapshots and
    dismissed alerts stay private. Counts aren't broadcast (they'd reach
    players too), so the page polls this.
    """
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])
    if "room" not in request.GET:
        return HttpResponseBadRequest("Missing room")

    room = Room.get_for_encoded_uuid_or_404(request.GET["room"])
    commentator = _get_session_player(request.session, room)
    if not check_permission(commentator, 'view_counts'):
        return HttpResponseForbidden("Only commentators can view the counts.")

    game = room.current_game
    squares = list(game.squares)
    tallies = []
    for tally in (CounterTally.objects.filter(
            game=game, counter__room=room, counter__role=Role.COUNTER)
            .select_related('counter').order_by('color_value', 'counter__name')):
        # A counter who moved on to another color leaves an empty tally behind
        if not (tally.counts or tally.completed
                or tally.color_value == tally.counter.monitoring_color_value):
            continue
        color = Color.for_value(tally.color_value)
        tallies.append({
            "color": color.name,
            "label": room.color_label(color),
            "counter": tally.counter.name,
            "counts": tally.counts,
            "completed": tally.completed,
        })
    return JsonResponse({
        "goals": {
            str(square.slot): {"amount": square.amount}
            for square in squares if square.is_counted
        },
        "tallies": tallies,
    })


@handle_ratelimit
@ratelimit_login
def join_room_api(request):
    # grab data from input json
    try:
        raw_data = parse_body_json_or_400(
            request, required_keys=[
                "room", "nickname", "password"])
    except InvalidRequestJsonError as e:
        return JsonResponse({"error": str(e)})

    room = Room.get_for_encoded_uuid_or_404(raw_data["room"])

    # use a JoinRoomForm to share validation with the regular path
    form_data = {
        "encoded_room_uuid": room.encoded_uuid,
        "player_name": raw_data["nickname"],
        "passphrase": raw_data["password"],
        "role": raw_data.get("role", Role.PLAYER),
    }
    join_form = JoinRoomForm(data=form_data, room=room, user=request.user)
    if join_form.is_valid():
        try:
            # Pass the authenticated user to create_player
            user = request.user if request.user.is_authenticated else None
            player = join_form.create_player(user=user)
            _save_session_player(request.session, player)
            # Return socket_key directly in JSON response
            socket_key = _create_temporary_socket_key(player)
            return JsonResponse({"socket_key": socket_key})
        except ValidationError as e:
            return JsonResponse({"error": str(e)}, status=400)
    else:
        return HttpResponse(
            join_form.errors.as_json(),
            content_type="application/json",
            status=400)


def get_socket_key(request, encoded_room_uuid):
    room = Room.get_for_encoded_uuid_or_404(encoded_room_uuid)
    player = _get_session_player(request.session, room)
    data = {
        "socket_key": _create_temporary_socket_key(player),
    }
    return JsonResponse(data)


@csrf_exempt
@require_internal_api_secret
def user_connected(request, encoded_player_uuid):
    player = Player.get_for_encoded_uuid(encoded_player_uuid)
    if player is not ANON_PLAYER:
        connection_event = ConnectionEvent.atomically_connect(player)
        publish_connection_event(connection_event)
    return HttpResponse()

# TODO: add authentication to limit this route to tornado


@csrf_exempt
@require_internal_api_secret
def user_disconnected(request, encoded_player_uuid):
    player = Player.get_for_encoded_uuid(encoded_player_uuid)
    if player is not ANON_PLAYER:
        # The websocket server's connect and disconnect reports are separate
        # requests (and a failed one is retried), so a stale disconnect can
        # arrive after the player's page has already reconnected
        _disconnect_player(player, unless_live=True)
        # Note: Room can continue without Gamemaster until all players/counters disconnect

    return HttpResponse()


def _live_player_uuids():
    """room uuid -> encoded uuids of players with an open socket (or inside
    the websocket server's disconnect grace period), or None when the
    websocket server can't be asked."""
    from bingosync.util import get_internal_api_headers
    try:
        response = requests.get(
            SOCKETS_PUBLISH_URL + "/connected",
            headers=get_internal_api_headers(), timeout=3)
        response.raise_for_status()
        return response.json()
    except (requests.exceptions.RequestException, ValueError):
        return None


def _disconnect_player(player, unless_live=False):
    """Record that `player` left, tell the room, and free their account to
    join other rooms. Does nothing if they're already disconnected: the
    websocket server's report and a reconcile can arrive together. With
    `unless_live`, also does nothing if the websocket server says they have
    a socket open right now."""
    if unless_live:
        live = _live_player_uuids()
        if live is not None and player.encoded_uuid in live.get(
                player.room.encoded_uuid, []):
            return
    with transaction.atomic():
        # Serialise concurrent disconnects of the same player
        Player.objects.select_for_update().filter(pk=player.pk).first()
        if not player.connected:
            return
        connection_event = ConnectionEvent.atomically_disconnect(player)
    publish_connection_event(connection_event)

    # Clear current_room for authenticated users to allow joining other rooms
    if player.user and player.user.current_room == player.room:
        player.user.current_room = None
        player.user.save()


@require_internal_api_secret
def check_socket_key(request, socket_key):
    try:
        kind, encoded_player_uuid = _get_temporary_socket_player_uuid(
            socket_key)
        if kind == "room":
            player = ANON_PLAYER
            room = Room.get_for_encoded_uuid(encoded_player_uuid)
        else:
            player = Player.get_for_encoded_uuid(encoded_player_uuid)
            room = player.room
        json_response = {
            "room": room.encoded_uuid,
            "player": player.encoded_uuid
        }
        return JsonResponse(json_response)
    except NotAuthenticatedError:
        raise Http404("Invalid socket key")


@require_internal_api_secret
def reconcile_connections(request):
    """Disconnect players the websocket server has no live socket for.

    The websocket server keeps connections in memory, so a restart (every
    deploy) forgets them without reporting anyone's disconnect, and a player
    who never opened a socket counts as connected. Left alone, those players
    stay "in the room" forever. The websocket server calls this at startup
    and every minute.
    """
    from bingosync.util import get_internal_api_headers
    checked_at = timezone.now()
    response = requests.get(
        SOCKETS_PUBLISH_URL + "/connected",
        headers=get_internal_api_headers(), timeout=5)
    response.raise_for_status()
    connected_rooms = response.json()

    # Leave alone anyone who joined or (re)connected moments ago: their page
    # may still be loading, or their socket only just opened.
    cutoff = checked_at - RECONCILE_GRACE
    repair_cutoff = checked_at - RECONCILE_REPAIR_GRACE

    def last_change(player):
        last_event = (ConnectionEvent.objects.filter(player=player)
                      .order_by("timestamp").last())
        return last_event.timestamp if last_event else player.created_date

    # Rooms with anyone in them, active or not (an inactive room can still
    # have spectators watching)
    rooms = list(Room.objects.filter(active=True))
    known = {room.pk for room in rooms}
    for encoded in connected_rooms:
        try:
            room = Room.get_for_encoded_uuid(encoded)
        except (Room.DoesNotExist, ValueError):
            continue
        if room.pk not in known:
            rooms.append(room)
            known.add(room.pk)

    disconnected = 0
    reconnected = 0
    for room in rooms:
        live_players = set(connected_rooms.get(room.encoded_uuid, []))
        for player in room.connected_players:
            if player.encoded_uuid in live_players:
                continue
            if last_change(player) > cutoff:
                continue
            _disconnect_player(player)
            disconnected += 1
        # The other way round: a live socket whose player is marked
        # disconnected (a connect report that was lost, or came before a late
        # disconnect). Without this they stay missing from every player list
        # until they reload.
        for player in room.players:
            if player.encoded_uuid not in live_players or player.connected:
                continue
            if last_change(player) > repair_cutoff:
                continue
            connection_event = ConnectionEvent.atomically_connect(player)
            publish_connection_event(connection_event)
            reconnected += 1
        room.update_active()

    return JsonResponse({"disconnected": disconnected,
                         "reconnected": reconnected})


def health(request):
    """Liveness check used by the container healthcheck."""
    return HttpResponse("ok", content_type="text/plain")


def goal_converter(request):
    if request.method == "POST":
        form = GoalListConverterForm(request.POST)
        if form.is_valid():
            goal_list_str = form.get_goal_list()
            response = HttpResponse(
                goal_list_str, content_type="application/json")
            response['Content-Disposition'] = 'attachment; filename="goal-list.js"'
            return response
        return render(request, "bingosync/convert.html", {"form": form})
    else:
        form = GoalListConverterForm.get()

    return render(request, "bingosync/convert.html", {"form": form})


# Helpers for interacting with sessions

AUTHORIZED_ROOMS = 'authorized_rooms'


class NotAuthenticatedError(Exception):
    pass


def _get_session_player(session, room):
    try:
        encoded_player_uuid = session[AUTHORIZED_ROOMS][room.encoded_uuid]
        return Player.get_for_encoded_uuid(encoded_player_uuid)
    except (KeyError, Player.DoesNotExist):
        # No player in this session, or one that has been removed (kicked):
        # either way it isn't someone in the room
        raise NotAuthenticatedError()


def _clear_session_player(session, room):
    # have to set the session this way so that it saves properly
    authorized_rooms = session.get(AUTHORIZED_ROOMS, {})
    try:
        del authorized_rooms[room.encoded_uuid]
    except KeyError:
        logger.warn("Attempted to double-disconnect from room: %r", room)
    session[AUTHORIZED_ROOMS] = authorized_rooms


def _save_session_player(session, player):
    # have to set the session this way so that it saves properly
    authorized_rooms = session.get(AUTHORIZED_ROOMS, {})
    authorized_rooms[player.room.encoded_uuid] = player.encoded_uuid
    session[AUTHORIZED_ROOMS] = authorized_rooms


def _create_temporary_socket_key(player):
    temporary_socket_key = generate_encoded_uuid()
    uuid = player.encoded_uuid
    cache.set(temporary_socket_key, ("player", uuid))
    return temporary_socket_key


def _create_anon_socket_key(room):
    temporary_socket_key = generate_encoded_uuid()
    uuid = room.encoded_uuid
    cache.set(temporary_socket_key, ("room", uuid))
    return temporary_socket_key


def _get_temporary_socket_player_uuid(temporary_socket_key):
    encoded_player_uuid = cache.get(temporary_socket_key)
    if encoded_player_uuid:
        return encoded_player_uuid
    else:
        raise NotAuthenticatedError()


# Helpers for parsing request input

class InvalidRequestJsonError(Exception):
    pass


def parse_body_json_or_400(request, *, required_keys=[]):
    try:
        data = json.loads(request.body.decode("utf8"))
    except json.JSONDecodeError:
        raise InvalidRequestJsonError("Request body was not valid JSON.")

    for key in required_keys:
        if key not in data:
            raise InvalidRequestJsonError(
                "Request body \""
                + str(data)
                + "\" missing key: '"
                + str(key)
                + "'"
            )

    return data
