"""
Pop-out windows: the commentator's counts, the players list and the room feed
can each open in a window of their own (room_popout) that follows the room
live. The window reads with the player's session but listens on an anonymous
socket, so opening one never counts as the player connecting.
"""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase

from bingosync.models.colors import Color
from bingosync.models.enums import Role
from bingosync.models.events import ConnectionEvent
from bingosync.models.game_type import GameType
from bingosync.models.rooms import CardReveal, Game, Player, Room

User = get_user_model()


class PopoutTest(TestCase):

    def setUp(self):
        self.room = Room.objects.create(
            name="Pop Room", room_code="POP001", passphrase="",
            hide_card=False, active=True)
        Game.from_board([{"name": f"G{i}", "tier": 0} for i in range(1, 26)],
                        room=self.room, seed=1,
                        game_type_value=GameType.hp_cos.value,
                        lockout_mode_value=1)
        self.gm = self._join("gm", Role.GAMEMASTER, Color.red)
        self.ann = self._join("ann", Role.PLAYER, Color.blue)
        self.commentator = self._join("cass", Role.COMMENTATOR, Color.blank)

    def _join(self, name, role, color):
        user = User.objects.create_user(
            username=name, email=f"{name}@test.com", password="pw12345678")
        return Player.objects.create(
            room=self.room, user=user, name=name, role=role,
            color_value=color.value)

    def _client_for(self, player):
        client = Client()
        client.force_login(player.user)
        session = client.session
        session["authorized_rooms"] = {self.room.encoded_uuid: player.encoded_uuid}
        session.save()
        return client

    def _url(self, panel):
        return f"/room/{self.room.encoded_uuid}/popout/{panel}"

    def test_players_and_feed_open_for_anyone_in_the_room(self):
        for player in (self.gm, self.ann, self.commentator):
            client = self._client_for(player)
            response = client.get(self._url("players"))
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, 'id="players-panel"')
            self.assertContains(response, "ann")
            response = client.get(self._url("feed"))
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, 'id="bingo-chat"')
            self.assertContains(response, 'id="chat-settings"')

    def test_counts_are_for_commentators_only(self):
        response = self._client_for(self.commentator).get(self._url("counts"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="commentator-counts"')
        for player in (self.gm, self.ann):
            response = self._client_for(player).get(self._url("counts"))
            self.assertEqual(response.status_code, 403)

    def test_unknown_panel_is_not_found(self):
        response = self._client_for(self.ann).get(self._url("board"))
        self.assertEqual(response.status_code, 404)

    def test_someone_not_in_the_room_is_sent_to_join_it(self):
        response = Client().get(self._url("players"))
        self.assertRedirects(response, f"/room/{self.room.encoded_uuid}",
                             fetch_redirect_response=False)

    def test_a_popout_has_no_popout_button_of_its_own(self):
        response = self._client_for(self.commentator).get(self._url("counts"))
        self.assertNotContains(response, "panel-popout-btn")

    def test_popout_socket_is_anonymous(self):
        connections = ConnectionEvent.objects.count()
        with patch("bingosync.views.cache") as cache:
            self._client_for(self.ann).get(self._url("feed"))
        cache.set.assert_called_once()
        self.assertEqual(cache.set.call_args[0][1],
                         ("room", self.room.encoded_uuid))
        self.assertEqual(ConnectionEvent.objects.count(), connections)

    def test_reconnect_key_is_anonymous_and_needs_the_room(self):
        url = f"/api/popout-socket-key/{self.room.encoded_uuid}"
        with patch("bingosync.views.cache") as cache:
            response = self._client_for(self.ann).get(url)
        self.assertEqual(response.status_code, 200)
        self.assertIn("socket_key", response.json())
        self.assertEqual(cache.set.call_args[0][1],
                         ("room", self.room.encoded_uuid))
        self.assertEqual(Client().get(url).status_code, 403)

    def test_counts_follow_the_players_own_card_cover(self):
        self.room.hide_card = True
        self.room.save()
        client = self._client_for(self.commentator)
        response = client.get(self._url("counts"))
        self.assertContains(response, "board-container hidden-card")
        CardReveal.objects.create(player=self.commentator,
                                  game=self.room.current_game)
        response = client.get(self._url("counts"))
        self.assertNotContains(response, "board-container hidden-card")

    def test_room_page_offers_each_players_popouts(self):
        response = self._client_for(self.ann).get(
            f"/room/{self.room.encoded_uuid}")
        self.assertContains(response, self._url("players"))
        self.assertContains(response, self._url("feed"))
        self.assertNotContains(response, self._url("counts"))

        response = self._client_for(self.commentator).get(
            f"/room/{self.room.encoded_uuid}")
        self.assertContains(response, self._url("counts"))
