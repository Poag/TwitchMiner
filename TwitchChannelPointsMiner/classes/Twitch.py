# For documentation on Twitch GraphQL API see:
# https://www.apollographql.com/docs/
# https://github.com/mauricew/twitch-graphql-api
# Full list of available methods: https://azr.ivr.fi/schema/query.doc.html (a bit outdated)


import calendar
import unicodedata
import copy
import re
import logging
import os
import random
import re
import string
import time
import uuid
from datetime import datetime
import requests  # noqa: F401
from TwitchChannelPointsMiner.net import http
import validators
# import json

from pathlib import Path
from secrets import choice, token_hex
from typing import Dict, Any
# from urllib.parse import quote
# from base64 import urlsafe_b64decode
# from datetime import datetime

from TwitchChannelPointsMiner.classes.entities.Campaign import Campaign, parse_datetime
from TwitchChannelPointsMiner.classes.entities.CommunityGoal import CommunityGoal
from TwitchChannelPointsMiner.classes.entities.Drop import Drop
from TwitchChannelPointsMiner.classes import DropsCatalog
from TwitchChannelPointsMiner.classes.DropsDB import DropsDB
from TwitchChannelPointsMiner.paths import subdir
from TwitchChannelPointsMiner.classes.Exceptions import (
    StreamerDoesNotExistException,
    StreamerIsOfflineException,
)
from TwitchChannelPointsMiner.classes.Settings import (
    Events,
    FollowersOrder,
    Priority,
    Settings,
)
from TwitchChannelPointsMiner.classes.TwitchLogin import TwitchLogin
from TwitchChannelPointsMiner.constants import (
    CLIENT_ID,
    WEB_CLIENT_ID,
    CLIENT_VERSION,
    URL,
    GQLOperations,
)
from TwitchChannelPointsMiner.utils import (
    _millify,
    create_chunks,
    internet_connection_available,
)

logger = logging.getLogger(__name__)
JsonType = Dict[str, Any]


class Twitch(object):
    __slots__ = [
        "cookies_file",
        "drops_db",
        "priority_games_cache",
        "reward_games_cache",
        "catalog_cache",
        "drop_probe_at",
        "drops_in_progress",
        "web_token",
        "web_device_id",
        "web_token_warned",
        "reward_campaigns",
        "user_agent",
        "twitch_login",
        "running",
        "device_id",
        # "integrity",
        # "integrity_expire",
        "client_session",
        "client_version",
        "twilight_build_id_pattern",
    ]

    def __init__(self, username, user_agent, password=None):
        cookie_name = f"{username}.pkl"
        self.cookies_file = os.path.join(subdir("cookies"), cookie_name)
        self.drops_db = DropsDB(
            os.path.join(subdir("database"), f"{username}_drops.db")
        )
        self.priority_games_cache = (0, set())
        self.reward_games_cache = (0, set())
        self.catalog_cache = (0, [])
        self.drop_probe_at = {}
        self.drops_in_progress = set()  # lower-case game names with a campaign under way
        # Optional browser login (the twitch.tv 'auth-token' cookie), used only to watch streams:
        # Twitch does not count drop progress for a watch session signed in as the TV client
        self.web_token = os.environ.get("TCPM_WEB_AUTH_TOKEN", "").strip() or None
        self.web_device_id = uuid.uuid4().hex
        self.web_token_warned = False
        if self.web_token:
            logger.info(
                "Watching streams with the web login from TCPM_WEB_AUTH_TOKEN "
                "(everything else still uses the TV login)"
            )
        self.reward_campaigns = []
        self.user_agent = user_agent
        self.device_id = "".join(
            choice(string.ascii_letters + string.digits) for _ in range(32)
        )
        self.twitch_login = TwitchLogin(
            CLIENT_ID, self.device_id, username, self.user_agent, password=password
        )
        self.running = True
        # self.integrity = None
        # self.integrity_expire = 0
        self.client_session = token_hex(16)
        self.client_version = CLIENT_VERSION
        self.twilight_build_id_pattern = re.compile(
            r'window\.__twilightBuildID\s*=\s*"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"'
        )

    def login(self):
        if not os.path.isfile(self.cookies_file):
            if self.twitch_login.login_flow():
                self.twitch_login.save_cookies(self.cookies_file)
        else:
            self.twitch_login.load_cookies(self.cookies_file)
            self.twitch_login.set_token(self.twitch_login.get_auth_token())

    # === STREAMER / STREAM / INFO === #
    def update_stream(self, streamer):
        if streamer.stream.update_required() is True:
            stream_info = self.get_stream_info(streamer)
            if stream_info is not None:
                streamer.stream.update(
                    broadcast_id=stream_info["stream"]["id"],
                    title=stream_info["broadcastSettings"]["title"],
                    game=stream_info["broadcastSettings"]["game"],
                    tags=stream_info["stream"]["tags"],
                    viewers_count=stream_info["stream"]["viewersCount"],
                )

                event_properties = {
                    "channel_id": streamer.channel_id,
                    "broadcast_id": streamer.stream.broadcast_id,
                    "player": "site",
                    "user_id": self.twitch_login.get_user_id(),
                    "live": True,
                    "channel": streamer.username,
                }

                if (
                    streamer.stream.game_name() is not None
                    and streamer.stream.game_id() is not None
                    and streamer.settings.claim_drops is True
                ):
                    event_properties["game"] = streamer.stream.game_name()
                    event_properties["game_id"] = streamer.stream.game_id()
                    # Update also the campaigns_ids so we are sure to tracking the correct campaign
                    streamer.stream.campaigns_ids = (
                        self.__get_campaign_ids_from_streamer(streamer)
                    )

                streamer.stream.payload = [
                    {"event": "minute-watched", "properties": event_properties}
                ]

    def get_spade_url(self, streamer):
        try:
            # fixes AttributeError: 'NoneType' object has no attribute 'group'
            # headers = {"User-Agent": self.user_agent}
            from TwitchChannelPointsMiner.constants import USER_AGENTS

            headers = {"User-Agent": USER_AGENTS["Linux"]["FIREFOX"]}

            main_page_request = http.get(
                streamer.streamer_url, headers=headers)
            response = main_page_request.text
            # logger.info(response)
            regex_settings = "(https://static.twitchcdn.net/config/settings.*?js|https://assets.twitch.tv/config/settings.*?.js)"
            settings_url = re.search(regex_settings, response).group(1)

            settings_request = http.get(settings_url, headers=headers)
            response = settings_request.text
            regex_spade = '"spade_url":"(.*?)"'
            streamer.stream.spade_url = re.search(
                regex_spade, response).group(1)
        except requests.exceptions.RequestException as e:
            logger.error(
                f"Something went wrong during extraction of 'spade_url': {e}")

    def get_broadcast_id(self, streamer):
        json_data = copy.deepcopy(GQLOperations.WithIsStreamLiveQuery)
        json_data["variables"] = {"id": streamer.channel_id}
        response = self.post_gql_request(json_data)
        if response != {}:
            stream = response["data"]["user"]["stream"]
            if stream is not None:
                return stream["id"]
            else:
                raise StreamerIsOfflineException

    def get_stream_info(self, streamer):
        json_data = copy.deepcopy(
            GQLOperations.VideoPlayerStreamInfoOverlayChannel)
        json_data["variables"] = {"channel": streamer.username}
        response = self.post_gql_request(json_data)
        if response != {}:
            if response["data"]["user"]["stream"] is None:
                raise StreamerIsOfflineException
            else:
                return response["data"]["user"]

    def check_streamer_online(self, streamer):
        if time.time() < streamer.offline_at + 60:
            return

        if streamer.is_online is False:
            try:
                self.get_spade_url(streamer)
                self.update_stream(streamer)
            except StreamerIsOfflineException:
                streamer.set_offline()
            else:
                streamer.set_online()
        else:
            try:
                self.update_stream(streamer)
            except StreamerIsOfflineException:
                streamer.set_offline()

    def get_channel_id(self, streamer_username):
        json_data = copy.deepcopy(GQLOperations.GetIDFromLogin)
        json_data["variables"]["login"] = streamer_username
        json_response = self.post_gql_request(json_data)
        if (
            "data" not in json_response
            or "user" not in json_response["data"]
            or json_response["data"]["user"] is None
        ):
            raise StreamerDoesNotExistException
        else:
            return json_response["data"]["user"]["id"]

    def get_followers(
        self, limit: int = 100, order: FollowersOrder = FollowersOrder.ASC
    ):
        json_data = copy.deepcopy(GQLOperations.ChannelFollows)
        json_data["variables"] = {"limit": limit, "order": str(order)}
        has_next = True
        last_cursor = ""
        follows = []
        while has_next is True:
            json_data["variables"]["cursor"] = last_cursor
            json_response = self.post_gql_request(json_data)
            try:
                follows_response = json_response["data"]["user"]["follows"]
                last_cursor = None
                for f in follows_response["edges"]:
                    follows.append(f["node"]["login"].lower())
                    last_cursor = f["cursor"]

                has_next = follows_response["pageInfo"]["hasNextPage"]
            except (KeyError, TypeError):
                logger.error(
                    f"Could not read your followed channels from Twitch, response: {str(json_response)[:500]}"
                )
                return []
        return follows

    def update_raid(self, streamer, raid):
        if streamer.raid != raid:
            streamer.raid = raid
            json_data = copy.deepcopy(GQLOperations.JoinRaid)
            json_data["variables"] = {"input": {"raidID": raid.raid_id}}
            self.post_gql_request(json_data)

            logger.info(
                f"Joining raid from {streamer} to {raid.target_login}!",
                extra={"emoji": ":performing_arts:",
                       "event": Events.JOIN_RAID},
            )

    def viewer_is_mod(self, streamer):
        json_data = copy.deepcopy(GQLOperations.ModViewChannelQuery)
        json_data["variables"] = {"channelLogin": streamer.username}
        response = self.post_gql_request(json_data)
        try:
            streamer.viewer_is_mod = response["data"]["user"]["self"]["isModerator"]
        except (ValueError, KeyError):
            streamer.viewer_is_mod = False

    # === 'GLOBALS' METHODS === #
    # Create chunk of sleep of speed-up the break loop after CTRL+C
    def __chuncked_sleep(self, seconds, chunk_size=3):
        sleep_time = max(seconds, 0) / chunk_size
        for i in range(0, chunk_size):
            time.sleep(sleep_time)
            if self.running is False:
                break

    def __check_connection_handler(self, chunk_size):
        # The success rate It's very hight usually. Why we have failed?
        # Check internet connection ...
        while internet_connection_available() is False:
            random_sleep = random.randint(1, 3)
            logger.warning(
                f"No internet connection available! Retry after {random_sleep}m"
            )
            self.__chuncked_sleep(random_sleep * 60, chunk_size=chunk_size)

    def post_playback_token_request(self, json_data):
        """The playback token for a stream. With TCPM_WEB_AUTH_TOKEN set it is requested as the
        web client, so the viewing counts towards drops; any failure falls back to the TV login."""
        if self.web_token:
            try:
                response = http.post(
                    GQLOperations.url,
                    json=json_data,
                    headers={
                        "Authorization": f"OAuth {self.web_token}",
                        "Client-Id": WEB_CLIENT_ID,
                        "Client-Session-Id": self.client_session,
                        "User-Agent": self.user_agent,
                        "X-Device-Id": self.web_device_id,
                    },
                )
                result = response.json()
                if isinstance(result, dict) and "streamPlaybackAccessToken" in (
                    result.get("data") or {}
                ) and result["data"]["streamPlaybackAccessToken"]:
                    return result
                if not self.web_token_warned:
                    self.web_token_warned = True
                    logger.warning(
                        "TCPM_WEB_AUTH_TOKEN was refused for the playback token (it may have "
                        f"expired), falling back to the TV login: {response.text[:200]}"
                    )
            except Exception as e:
                if not self.web_token_warned:
                    self.web_token_warned = True
                    logger.warning(
                        f"Playback token request with TCPM_WEB_AUTH_TOKEN failed, using the TV login: {e!r}"
                    )
        return self.post_gql_request(json_data)

    def post_gql_request(self, json_data):
        try:
            response = http.post(
                GQLOperations.url,
                json=json_data,
                headers={
                    "Authorization": f"OAuth {self.twitch_login.get_auth_token()}",
                    "Client-Id": CLIENT_ID,
                    # "Client-Integrity": self.post_integrity(),
                    "Client-Session-Id": self.client_session,
                    "Client-Version": self.update_client_version(),
                    "User-Agent": self.user_agent,
                    "X-Device-Id": self.device_id,
                },
            )
            logger.debug(
                f"Data: {json_data}, Status code: {response.status_code}, Content: {response.text}"
            )
            return response.json()
        except requests.exceptions.RequestException as e:
            logger.error(
                f"Error with GQLOperations ({json_data['operationName']}): {e}"
            )
            return {}

    # Request for Integrity Token
    # Twitch needs Authorization, Client-Id, X-Device-Id to generate JWT which is used for authorize gql requests
    # Regenerate Integrity Token 5 minutes before expire
    """def post_integrity(self):
        if (
            self.integrity_expire - datetime.now().timestamp() * 1000 > 5 * 60 * 1000
            and self.integrity is not None
        ):
            return self.integrity
        try:
            response = http.post(
                GQLOperations.integrity_url,
                json={},
                headers={
                    "Authorization": f"OAuth {self.twitch_login.get_auth_token()}",
                    "Client-Id": CLIENT_ID,
                    "Client-Session-Id": self.client_session,
                    "Client-Version": self.update_client_version(),
                    "User-Agent": self.user_agent,
                    "X-Device-Id": self.device_id,
                },
            )
            logger.debug(
                f"Data: [], Status code: {response.status_code}, Content: {response.text}"
            )
            self.integrity = response.json().get("token", None)
            # logger.info(f"integrity: {self.integrity}")

            if self.isBadBot(self.integrity) is True:
                logger.info(
                    "Uh-oh, Twitch has detected this miner as a \"Bad Bot\". Don't worry.")

            self.integrity_expire = response.json().get("expiration", 0)
            # logger.info(f"integrity_expire: {self.integrity_expire}")
            return self.integrity
        except requests.exceptions.RequestException as e:
            logger.error(f"Error with post_integrity: {e}")
            return self.integrity

    # verify the integrity token's contents for the "is_bad_bot" flag
    def isBadBot(self, integrity):
        stripped_token: str = self.integrity.split('.')[2] + "=="
        messy_json: str = urlsafe_b64decode(
            stripped_token.encode()).decode(errors="ignore")
        match = re.search(r'(.+)(?<="}).+$', messy_json)
        if match is None:
            # raise MinerException("Unable to parse the integrity token")
            logger.info("Unable to parse the integrity token. Don't worry.")
            return
        decoded_header = json.loads(match.group(1))
        # logger.info(f"decoded_header: {decoded_header}")
        if decoded_header.get("is_bad_bot", "false") != "false":
            return True
        else:
            return False"""

    def update_client_version(self):
        try:
            response = http.get(URL)
            if response.status_code != 200:
                logger.debug(
                    f"Error with update_client_version: {response.status_code}"
                )
                return self.client_version
            matcher = re.search(self.twilight_build_id_pattern, response.text)
            if not matcher:
                logger.debug("Error with update_client_version: no match")
                return self.client_version
            self.client_version = matcher.group(1)
            logger.debug(f"Client version: {self.client_version}")
            return self.client_version
        except requests.exceptions.RequestException as e:
            logger.error(f"Error with update_client_version: {e}")
            return self.client_version

    def send_minute_watched_events(self, streamers, priority, chunk_size=3):
        while self.running:
            try:
                streamers_index = [
                    i
                    for i in range(0, len(streamers))
                    if streamers[i].is_online is True
                    and (
                        streamers[i].online_at == 0
                        or (time.time() - streamers[i].online_at) > 30
                    )
                ]

                for index in streamers_index:
                    if (streamers[index].stream.update_elapsed() / 60) > 10:
                        # Why this user It's currently online but the last updated was more than 10minutes ago?
                        # Please perform a manually update and check if the user it's online
                        self.check_streamer_online(streamers[index])

                """
                Twitch has a limit - you can't watch more than 2 channels at one time.
                We'll take the first two streamers from the final list as they have the highest priority.
                """
                max_watch_amount = 2
                streamers_watching = set()

                def remaining_watch_amount():
                    return max_watch_amount - len(streamers_watching)

                for prior in priority:
                    if remaining_watch_amount() <= 0:
                        break

                    if prior == Priority.ORDER:
                        # Get the first 2 items, they are already in order
                        streamers_watching.update(streamers_index[:remaining_watch_amount()])

                    elif prior in [Priority.POINTS_ASCENDING, Priority.POINTS_DESCENDING]:
                        items = [
                            {
                                "points": streamers[index].channel_points,
                                "index": index
                            }
                            for index in streamers_index
                        ]
                        items = sorted(
                            items,
                            key=lambda x: x["points"],
                            reverse=(
                                True if prior == Priority.POINTS_DESCENDING else False
                            ),
                        )
                        streamers_watching.update([item["index"] for item in items][:remaining_watch_amount()])

                    elif prior == Priority.STREAK:
                        """
                        Check if we need need to change priority based on watch streak
                        Viewers receive points for returning for x consecutive streams.
                        Each stream must be at least 10 minutes long and it must have been at least 30 minutes since the last stream ended.
                        Watch at least 6m for get the +10
                        """
                        for index in streamers_index:
                            if (
                                streamers[index].settings.watch_streak is True
                                and streamers[index].stream.watch_streak_missing is True
                                and (
                                    streamers[index].offline_at == 0
                                    or (
                                        (time.time() -
                                         streamers[index].offline_at)
                                        // 60
                                    )
                                    > 30
                                )
                                # fix #425
                                and streamers[index].stream.minute_watched < 7
                            ):
                                streamers_watching.add(index)
                                if remaining_watch_amount() <= 0:
                                    break

                    elif prior == Priority.DROPS:
                        # Prioritised games (analytics page / TCPM_PRIORITY_GAMES) come first
                        # Twitch credits drops to ONE channel at a time, so a second drops channel
                        # would only steal the credit. Take a single one, preferring a game whose
                        # campaign is already under way; the other slot is left to the next priority.
                        candidates = [
                            index
                            for index in self.prioritise_games(streamers, streamers_index)
                            if streamers[index].drops_condition() is True
                            or self.is_watching_for_reward(streamers[index])
                        ]
                        candidates.sort(
                            key=lambda i: 0 if self.__game_in_progress(streamers[i]) else 1
                        )
                        if candidates:
                            streamers_watching.add(candidates[0])
                            # A second stream with drops on also fights for the credit, so while a
                            # campaign is under way nothing else is watched (the slot stays free).
                            if self.__game_in_progress(streamers[candidates[0]]):
                                max_watch_amount = 1

                    elif prior == Priority.SUBSCRIBED:
                        streamers_with_multiplier = [
                            index
                            for index in streamers_index
                            if streamers[index].viewer_has_points_multiplier()
                        ]
                        streamers_with_multiplier = sorted(
                            streamers_with_multiplier,
                            key=lambda x: streamers[x].total_points_multiplier(
                            ),
                            reverse=True,
                        )
                        streamers_watching.update(streamers_with_multiplier[:remaining_watch_amount()])

                streamers_watching = list(streamers_watching)[:max_watch_amount]
                # Shown on the analytics page
                Settings.watching = [streamers[i].username for i in streamers_watching]

                for index in streamers_watching:
                    # next_iteration = time.time() + 60 / len(streamers_watching)
                    next_iteration = time.time() + 20 / len(streamers_watching)

                    try:
                        ####################################
                        # Start of fix for 2024/5 API Change
                        # Create the JSON data for the GraphQL request
                        json_data = copy.deepcopy(
                            GQLOperations.PlaybackAccessToken)
                        json_data["variables"] = {
                            "login": streamers[index].username,
                            "isLive": True,
                            "isVod": False,
                            "vodID": "",
                            "playerType": "site",
                            # "playerType": "picture-by-picture",
                            "platform": "web"
                        }

                        # Get signature and value using the post_gql_request method
                        try:
                            responsePlaybackAccessToken = self.post_playback_token_request(
                                json_data)
                            logger.debug(
                                f"Sent PlaybackAccessToken request for {streamers[index]}")

                            if 'data' not in responsePlaybackAccessToken:
                                logger.error(
                                    f"Invalid response from Twitch: {responsePlaybackAccessToken}")
                                continue

                            streamPlaybackAccessToken = responsePlaybackAccessToken["data"].get(
                                'streamPlaybackAccessToken', {})
                            signature = streamPlaybackAccessToken.get(
                                "signature")
                            value = streamPlaybackAccessToken.get("value")

                            if not signature or not value:
                                logger.error(
                                    f"Missing signature or value in Twitch response: {responsePlaybackAccessToken}")
                                continue

                        except Exception as e:
                            logger.error(
                                f"Error fetching PlaybackAccessToken for {streamers[index]}: {str(e)}")
                            continue

                        # encoded_value = quote(json.dumps(value))

                        # Construct the URL for the broadcast qualities
                        RequestBroadcastQualitiesURL = f"https://usher.ttvnw.net/api/channel/hls/{streamers[index].username}.m3u8?sig={signature}&token={value}"

                        # Get list of video qualities
                        responseBroadcastQualities = http.get(
                            RequestBroadcastQualitiesURL,
                            headers={"User-Agent": self.user_agent},
                            timeout=20,
                        )  # timeout=60
                        logger.debug(
                            f"Send RequestBroadcastQualitiesURL request for {streamers[index]} - Status code: {responseBroadcastQualities.status_code}"
                        )
                        if responseBroadcastQualities.status_code != 200:
                            continue
                        BroadcastQualities = responseBroadcastQualities.text

                        # Just takes the last line, which should be the URL for the lowest quality
                        BroadcastLowestQualityURL = BroadcastQualities.split(
                            "\n")[-1]
                        if not validators.url(BroadcastLowestQualityURL):
                            continue

                        # Get list of video URLs
                        responseStreamURLList = http.get(
                            BroadcastLowestQualityURL,
                            headers={"User-Agent": self.user_agent},
                            timeout=20,
                        )  # timeout=60
                        logger.debug(
                            f"Send BroadcastLowestQualityURL request for {streamers[index]} - Status code: {responseStreamURLList.status_code}"
                        )
                        if responseStreamURLList.status_code != 200:
                            continue
                        StreamURLList = responseStreamURLList.text

                        # Just takes the last line, which should be the URL for the lowest quality
                        StreamLowestQualityURL = StreamURLList.split("\n")[-2]
                        if not validators.url(StreamLowestQualityURL):
                            continue

                        # Perform a HEAD request to simulate watching the stream
                        responseStreamLowestQualityURL = http.head(
                            StreamLowestQualityURL,
                            headers={"User-Agent": self.user_agent},
                            timeout=20,
                        )  # timeout=60
                        logger.debug(
                            f"Send StreamLowestQualityURL request for {streamers[index]} - Status code: {responseStreamLowestQualityURL.status_code}"
                        )
                        if responseStreamLowestQualityURL.status_code != 200:
                            continue
                        if self.web_token and streamers[index].drops_condition() is True:
                            # Twitch only counts a drops viewing session that fetches the whole
                            # playlist like a player does, not just the newest segment
                            for segment in StreamURLList.split("\n"):
                                if segment.startswith("http") and segment != StreamLowestQualityURL:
                                    try:
                                        http.head(
                                            segment,
                                            headers={"User-Agent": self.user_agent},
                                            timeout=20,
                                        )
                                    except requests.exceptions.RequestException:
                                        break
                        # End of fix for 2024/5 API Change
                        ##################################
                        response = http.post(
                            streamers[index].stream.spade_url,
                            data=streamers[index].stream.encode_payload(),
                            headers={"User-Agent": self.user_agent},
                            # timeout=60,
                            timeout=20,
                        )
                        logger.debug(
                            f"Send minute watched request for {streamers[index]} - Status code: {response.status_code}"
                        )
                        if response.status_code == 204:
                            streamers[index].stream.update_minute_watched()
                            self.__probe_drop_session(streamers[index])

                            """
                            Remember, you can only earn progress towards a time-based Drop on one participating channel at a time.  [ ! ! ! ]
                            You can also check your progress towards Drops within a campaign anytime by viewing the Drops Inventory.
                            For time-based Drops, if you are unable to claim the Drop in time, you will be able to claim it from the inventory page until the Drops campaign ends.
                            """

                            for campaign in streamers[index].stream.campaigns:
                                for drop in campaign.drops:
                                    # We could add .has_preconditions_met condition inside is_printable
                                    if (
                                        drop.has_preconditions_met is not False
                                        and drop.is_printable is True
                                    ):
                                        drop_messages = [
                                            f"{streamers[index]} is streaming {streamers[index].stream}",
                                            f"Campaign: {campaign}",
                                            f"Drop: {drop}",
                                            f"{drop.progress_bar()}",
                                        ]
                                        for single_line in drop_messages:
                                            logger.info(
                                                single_line,
                                                extra={
                                                    "event": Events.DROP_STATUS,
                                                    "skip_telegram": True,
                                                    "skip_discord": True,
                                                    "skip_webhook": True,
                                                    "skip_matrix": True,
                                                    "skip_gotify": True
                                                },
                                            )

                                        if Settings.logger.telegram is not None:
                                            Settings.logger.telegram.send(
                                                "\n".join(drop_messages),
                                                Events.DROP_STATUS,
                                            )

                                        if Settings.logger.discord is not None:
                                            Settings.logger.discord.send(
                                                "\n".join(drop_messages),
                                                Events.DROP_STATUS,
                                            )
                                        if Settings.logger.webhook is not None:
                                            Settings.logger.webhook.send(
                                                "\n".join(drop_messages),
                                                Events.DROP_STATUS,
                                            )
                                        if Settings.logger.gotify is not None:
                                            Settings.logger.gotify.send(
                                                "\n".join(drop_messages),
                                                Events.DROP_STATUS,
                                            )

                    except requests.exceptions.ConnectionError as e:
                        logger.error(
                            f"Error while trying to send minute watched: {e}")
                        self.__check_connection_handler(chunk_size)
                    except requests.exceptions.Timeout as e:
                        logger.error(
                            f"Error while trying to send minute watched: {e}")

                    self.__chuncked_sleep(
                        next_iteration - time.time(), chunk_size=chunk_size
                    )

                if streamers_watching == []:
                    # self.__chuncked_sleep(60, chunk_size=chunk_size)
                    self.__chuncked_sleep(20, chunk_size=chunk_size)
            except Exception:
                logger.error(
                    "Exception raised in send minute watched", exc_info=True)

    def __probe_drop_session(self, streamer, every=300):
        """Every few minutes, ask Twitch which channel the account is earning drops on and
        log it. The dashboard is hidden from this login, so this is the only way to see
        whether the watching is really being credited towards a drop."""
        if not streamer.drops_condition():
            return
        now = time.time()
        if now - self.drop_probe_at.get(streamer.username, 0) < every:
            return
        self.drop_probe_at[streamer.username] = now
        try:
            json_data = copy.deepcopy(GQLOperations.DropCurrentSessionContext)
            json_data["variables"] = {"channelID": str(streamer.channel_id), "channelLogin": ""}
            response = self.post_gql_request(json_data)
            session = (
                (response.get("data") or {}).get("currentUser") or {}
            ).get("dropCurrentSession")
        except Exception as e:
            logger.debug(f"Drop session check failed for {streamer}: {e!r}")
            return
        game = streamer.stream.game_name()
        if not session:
            logger.info(
                f"Drop check: Twitch shows no drop session for {streamer.username} ({game}), "
                f"so this watching is not earning a drop yet. If it stays like this, check the "
                f"game account is linked at twitch.tv/drops/campaigns"
            )
        elif str((session.get("channel") or {}).get("id")) != str(streamer.channel_id):
            other = (session.get("channel") or {}).get("displayName")
            logger.info(
                f"Drop check: Twitch is counting drops on {other} "
                f"({(session.get('game') or {}).get('displayName')}), not on "
                f"{streamer.username} ({game}). Only one channel earns a drop at a time, and a "
                f"browser, phone or TV on this account counts too"
            )
        else:
            logger.info(
                f"Drop check: {streamer.username} ({game}) is earning a drop: "
                f"{session.get('currentMinutesWatched')}/{session.get('requiredMinutesWatched')} minutes",
                extra={"emoji": ":gift:"},
            )

    # === CHANNEL POINTS === #
    # Load the amount of current points for a channel, check if a bonus is available
    def load_channel_points_context(self, streamer):
        json_data = copy.deepcopy(GQLOperations.ChannelPointsContext)
        json_data["variables"] = {"channelLogin": streamer.username}

        response = self.post_gql_request(json_data)
        if response != {}:
            if "data" not in response or response["data"] is None:
                logger.warning(f"Invalid response from load_channel_points_context for {streamer.username}: {response}")
                return
            if response["data"]["community"] is None:
                raise StreamerDoesNotExistException
            channel = response["data"]["community"]["channel"]
            community_points = channel["self"]["communityPoints"]
            streamer.channel_points = community_points["balance"]
            streamer.activeMultipliers = community_points["activeMultipliers"]

            if streamer.settings.community_goals is True:
                streamer.community_goals = {
                    goal["id"]: CommunityGoal.from_gql(goal)
                    for goal in channel["communityPointsSettings"]["goals"]
                }

            if community_points["availableClaim"] is not None:
                self.claim_bonus(
                    streamer, community_points["availableClaim"]["id"])

            if streamer.settings.community_goals is True:
                self.contribute_to_community_goals(streamer)

            if streamer.settings.community_goals is True:
                self.contribute_to_community_goals(streamer)

    def claim_bonus(self, streamer, claim_id):
        if Settings.logger.less is False:
            logger.info(
                f"Claiming the bonus for {streamer}!",
                extra={"emoji": ":gift:", "event": Events.BONUS_CLAIM},
            )

        json_data = copy.deepcopy(GQLOperations.ClaimCommunityPoints)
        json_data["variables"] = {
            "input": {"channelID": streamer.channel_id, "claimID": claim_id}
        }
        self.post_gql_request(json_data)

    # === MOMENTS === #
    def claim_moment(self, streamer, moment_id):
        if Settings.logger.less is False:
            logger.info(
                f"Claiming the moment for {streamer}!",
                extra={"emoji": ":video_camera:",
                       "event": Events.MOMENT_CLAIM},
            )

        json_data = copy.deepcopy(GQLOperations.CommunityMomentCallout_Claim)
        json_data["variables"] = {"input": {"momentID": moment_id}}
        self.post_gql_request(json_data)

    # === CAMPAIGNS / DROPS / INVENTORY === #
    def __get_campaign_ids_from_streamer(self, streamer):
        json_data = copy.deepcopy(
            GQLOperations.DropsHighlightService_AvailableDrops)
        json_data["variables"] = {"channelID": streamer.channel_id}
        response = self.post_gql_request(json_data)
        try:
            return (
                []
                if response["data"]["channel"]["viewerDropCampaigns"] is None
                else [
                    item["id"]
                    for item in response["data"]["channel"]["viewerDropCampaigns"]
                ]
            )
        except (ValueError, KeyError):
            return []

    def __get_inventory(self):
        response = self.post_gql_request(GQLOperations.Inventory)
        try:
            return (
                response["data"]["currentUser"]["inventory"] if response != {} else {}
            )
        except (ValueError, KeyError, TypeError):
            return {}

    def __get_drops_dashboard(self, status=None):
        response = self.post_gql_request(GQLOperations.ViewerDropsDashboard)
        # "data" can be null (for example when Twitch answers with only an "errors" list)
        data = (response.get("data") if isinstance(response, dict) else None) or {}
        campaigns = (data.get("currentUser") or {}).get("dropCampaigns") or []
        # Reward campaigns (badges, emotes: no watch-time drops) sit next to the drop campaigns
        rewards = data.get("rewardCampaignsAvailableToUser")
        if isinstance(rewards, list):
            self.reward_campaigns = rewards
        if not campaigns and isinstance(response, dict) and response.get("errors"):
            logger.warning(
                f"The drops dashboard request failed, Twitch said: {str(response['errors'])[:300]}"
            )

        if not campaigns and not (isinstance(response, dict) and response.get("errors")):
            # Twitch answers 200 with dropCampaigns = null and no error when it hides the list
            # from this login (checked against the web client, which gets the full list)
            logger.info(
                "Twitch returned no campaign list to this login (it is hidden from the TV client)"
                + (", so the games with drops are read from TwDrop.de instead"
                   if DropsCatalog.enabled() else "")
                + f". Response: {str(response)[:200]}"
            )

        if status is not None:
            campaigns = (
                list(filter(lambda x: x["status"] == status.upper(), campaigns)) or []
            )

        return campaigns

    def __get_campaigns_details(self, campaigns):
        result = []
        chunks = create_chunks(campaigns, 20)
        for chunk in chunks:
            json_data = []
            for campaign in chunk:
                json_data.append(copy.deepcopy(
                    GQLOperations.DropCampaignDetails))
                json_data[-1]["variables"] = {
                    "dropID": campaign["id"],
                    "channelLogin": f"{self.twitch_login.get_user_id()}",
                }

            response = self.post_gql_request(json_data)
            if not isinstance(response, list):
                logger.debug("Unexpected campaigns response format, skipping chunk")
                continue
            for r in response:
                drop_campaign = (
                    r.get("data", {}).get("user", {}).get("dropCampaign", None)
                )
                if drop_campaign is not None:
                    result.append(drop_campaign)
        return result

    def __sync_campaigns(self, campaigns):
        # We need the inventory only for get the real updated value/progress
        # Get data from inventory and sync current status with streamers.campaigns
        inventory = self.__get_inventory()
        if inventory not in [None, {}] and inventory["dropCampaignsInProgress"] not in [
            None,
            {},
        ]:
            # Iterate all campaigns from dashboard (only active, with working drops)
            # In this array we have also the campaigns never started from us (not in nventory)
            for i in range(len(campaigns)):
                campaigns[i].clear_drops()  # Remove all the claimed drops
                # Iterate all campaigns currently in progress from out inventory
                for progress in inventory["dropCampaignsInProgress"]:
                    if progress["id"] == campaigns[i].id:
                        campaigns[i].in_inventory = True
                        campaigns[i].sync_drops(
                            progress["timeBasedDrops"], self.claim_drop_once
                        )
                        # Remove all the claimed drops
                        campaigns[i].clear_drops()
                        break
        return campaigns

    def claim_drop(self, drop, game=None):
        json_data = copy.deepcopy(GQLOperations.DropsPage_ClaimDropRewards)
        json_data["variables"] = {
            "input": {"dropInstanceID": drop.drop_instance_id}}
        response = self.post_gql_request(json_data)
        claimed = False
        try:
            # response["data"]["claimDropRewards"] can be null and respose["data"]["errors"] != []
            # or response["data"]["claimDropRewards"]["status"] === DROP_INSTANCE_ALREADY_CLAIMED
            rewards = response["data"].get("claimDropRewards")
            if rewards is not None and not response["data"].get("errors"):
                claimed = rewards["status"] in [
                    "ELIGIBLE_FOR_ALL",
                    "DROP_INSTANCE_ALREADY_CLAIMED",
                ]
        except (ValueError, KeyError, AttributeError, TypeError):
            claimed = False
        item = drop.benefit or drop.name
        where = f" ({game})" if game else ""
        if claimed:
            logger.info(
                f"Drop collected: {item}{where}",
                extra={"emoji": ":package:", "event": Events.DROP_CLAIM},
            )
        else:
            logger.warning(
                f"Could not collect drop: {item}{where}",
                extra={"emoji": ":package:", "event": Events.DROP_CLAIM},
            )
        return claimed

    # === PRIORITISED GAMES === #
    def __priority_game_keys(self):
        """Lower-case ids and names of the games to watch first: the ones ticked on the
        analytics page plus TCPM_PRIORITY_GAMES. Re-read from the database every 30 seconds."""
        fetched_at, keys = self.priority_games_cache
        if time.time() - fetched_at > 30:
            keys = set(getattr(Settings, "priority_games", []) or [])
            try:
                for game_id, name in self.drops_db.prioritised_games():
                    keys.add(str(game_id).lower())
                    keys.add(name.lower())
            except Exception as e:
                logger.debug(f"Could not read the prioritised games: {e}")
            self.priority_games_cache = (time.time(), keys)
        return keys

    def __priority_reward_keys(self):
        """Lower-case ids and names of prioritised games that currently only have a reward
        campaign (badges earned by watching, no drops). Re-read every 30 seconds."""
        fetched_at, keys = self.reward_games_cache
        if time.time() - fetched_at > 30:
            keys = set()
            try:
                now_ms = time.time() * 1000
                for game in self.drops_db.games():
                    if (
                        game["reward"]
                        and game["active"]
                        and game["prioritised"]
                        and not (game["ends_at"] and game["ends_at"] < now_ms)
                    ):
                        keys.add(game["id"].lower())
                        keys.add(game["name"].lower())
            except Exception as e:
                logger.debug(f"Could not read the reward games: {e}")
            self.reward_games_cache = (time.time(), keys)
        return keys

    def __game_in_progress(self, streamer):
        game = streamer.stream.game or {}
        return any(
            str(game.get(k, "")).lower() in self.drops_in_progress
            for k in ("id", "name", "displayName")
        )

    def is_watching_for_reward(self, streamer):
        """True when the streamer is live and playing a prioritised reward-only game."""
        keys = self.__priority_reward_keys()
        if not keys or streamer.is_online is not True or streamer.settings.claim_drops is not True:
            return False
        game = streamer.stream.game or {}
        return any(str(game.get(k, "")).lower() in keys for k in ("id", "name", "displayName"))

    def prioritise_games(self, streamers, indexes):
        """Streamers playing a prioritised game first; everyone else keeps their order."""
        keys = self.__priority_game_keys()
        if not keys:
            return list(indexes)

        def is_priority(index):
            game = streamers[index].stream.game or {}
            return any(
                str(game.get(k, "")).lower() in keys for k in ("id", "name", "displayName")
            )

        return sorted(indexes, key=lambda i: 0 if is_priority(i) else 1)

    @staticmethod
    def game_slug(name):
        """The URL name of a game, as used by the Twitch directory (same rule as TwitchDropsMiner)."""
        # Twitch's URL names are plain ASCII (Pokémon -> pokemon)
        name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
        slug = re.sub(r"'", "", name.lower())
        slug = re.sub(r"\W+", "-", slug)
        return re.sub(r"-{2,}", "-", slug.strip("-"))

    @staticmethod
    def __stream_is_game(stream, game):
        stream_game = stream.game or {}
        return str(stream_game.get("id", "")) == str(game["id"]) or (
            (stream_game.get("displayName") or stream_game.get("name") or "").lower()
            == game["name"].lower()
        )

    def games_needing_streamers(self, streamers):
        """Prioritised games with drops on offer right now that none of our (online) streamers
        is playing, so there is nobody to watch for them."""
        keys = self.__priority_game_keys()
        if not keys:
            return []
        now_ms = time.time() * 1000
        needed = []
        for game in self.drops_db.games():
            if not game["active"] or (game["ends_at"] and game["ends_at"] < now_ms):
                continue
            if game["id"].lower() not in keys and game["name"].lower() not in keys:
                continue
            covered = any(
                s.is_online is True
                and (game["reward"] or s.drops_condition() is True)
                and self.__stream_is_game(s.stream, game)
                for s in streamers
            )
            if not covered:
                needed.append(game)
        return needed

    def find_drop_streamers(self, game, limit=30):
        """Live channels playing `game` with drops enabled, best first:
        [{"id", "login", "display_name", "viewers"}]. Empty on any failure."""
        json_data = copy.deepcopy(GQLOperations.GameDirectory)
        json_data["variables"]["slug"] = game.get("slug") or self.game_slug(game["name"])
        json_data["variables"]["limit"] = limit
        if game.get("reward"):
            # Reward campaigns (badges) need no drops on the channel, any live stream counts
            json_data["variables"]["options"]["systemFilters"] = []
        response = self.post_gql_request(json_data)
        try:
            edges = response["data"]["game"]["streams"]["edges"]
        except (KeyError, TypeError):
            logger.warning(
                f"Could not search live streams for {game['name']}: {str(response)[:300]}"
            )
            return []
        found = []
        for edge in edges:
            node = edge.get("node") or {}
            broadcaster = node.get("broadcaster")
            if broadcaster:
                found.append(
                    {
                        "id": broadcaster["id"],
                        "login": broadcaster["login"],
                        "display_name": broadcaster.get("displayName") or broadcaster["login"],
                        "viewers": node.get("viewersCount", 0),
                    }
                )
        return found

    def __record_games(self, campaign_dicts):
        """Store the games that currently offer drops so they can be picked on the analytics page.

        campaign_dicts: campaign objects from the inventory, the drops dashboard and the
        campaign details. The same campaign can appear in several of them; it is counted once.
        Returns the number of games found."""
        games = {}
        seen_campaigns = set()
        for details in campaign_dicts:
            if not isinstance(details, dict):
                continue
            game = details.get("game") or {}
            game_id = game.get("id")
            name = game.get("displayName") or game.get("name")
            if not game_id or not name:
                continue
            is_reward = details.get("_reward") is True
            ends_at = None
            try:
                ends_at = calendar.timegm(parse_datetime(details["endAt"]).timetuple())
            except (KeyError, ValueError, TypeError):
                pass
            if ends_at is not None and ends_at < time.time():
                continue  # an ended campaign (still listed by the inventory) is not on offer
            entry = games.setdefault(
                game_id,
                {
                    "id": game_id,
                    "name": name,
                    "slug": game.get("slug") or self.game_slug(name),
                    "campaigns": 0,
                    "ends_at": None,
                    "reward": is_reward,
                },
            )
            if not is_reward:
                entry["reward"] = False  # a real drops campaign wins over a reward one
            campaign_id = details.get("id")
            # A reward campaign can list several games, so count it once per game
            if campaign_id is None or (game_id, campaign_id) not in seen_campaigns:
                entry["campaigns"] += 1
                if campaign_id is not None:
                    seen_campaigns.add((game_id, campaign_id))
            if ends_at is not None and (entry["ends_at"] is None or ends_at > entry["ends_at"]):
                entry["ends_at"] = ends_at
        if games:
            self.drops_db.record_games(list(games.values()))
        return len(games)

    # Twitch sends reward campaigns with game = null (its own page hardcodes the game), so the
    # games are read from the campaign text. keyword -> the game as Twitch's directory has it.
    REWARD_GAME_ALIASES = {
        "gtavi": {
            "id": "1867279146",
            "displayName": "Grand Theft Auto VI",
            "slug": "grand-theft-auto-vi",
        },
    }

    def __reward_games_from_text(self, reward):
        """Games of a reward campaign that comes without one: the built-in aliases, and the
        "Participating categories include: A, B, C" list some campaigns carry in their summary."""
        summary = reward.get("summary") or ""
        text = f"{reward.get('name', '')} {summary}".lower().replace(" ", "")
        games = [g for keyword, g in self.REWARD_GAME_ALIASES.items() if keyword in text]
        match = re.search(r"participating categories include:\s*(.+)", summary, re.IGNORECASE)
        if match:
            for name in match.group(1).splitlines()[0].split(","):
                name = name.strip().rstrip(".")
                if name:
                    slug = self.game_slug(name)
                    games.append({"id": f"reward:{slug}", "displayName": name, "slug": slug})
        return games

    def __catalog_campaign_dicts(self):
        """Games with active campaigns according to TwDrop.de, shaped like campaign dicts for
        __record_games (one per active campaign). Only used when Twitch's own dashboard is
        empty. Read at most once an hour. A game the catalog has no Twitch id for gets a
        placeholder id; prioritising and hunting match by name as well, so they still work."""
        fetched_at, games = self.catalog_cache
        if time.time() - fetched_at > 3600:
            games = DropsCatalog.fetch_active_games()
            if games:
                self.catalog_cache = (time.time(), games)
            else:
                # keep the last good list; look again in 5 minutes
                self.catalog_cache = (time.time() - 3300, self.catalog_cache[1])
                games = self.catalog_cache[1]
        result = []
        for game in games:
            slug = self.game_slug(game["name"])
            game_id = game["id"] or f"twdrop:{slug}"
            for n in range(game["active"]):
                result.append(
                    {
                        "id": f"twdrop:{slug}:{n}",
                        "game": {"id": game_id, "displayName": game["name"], "slug": slug},
                    }
                )
        return result

    def __reward_campaign_dicts(self):
        """The reward campaigns running right now, shaped like campaign dicts for
        __record_games, one per game. Twitch gives them no game, so the games come from
        REWARD_GAME_ALIASES or the summary's category list; a campaign with none is
        mentioned once and skipped. The status Twitch sends ("UNKNOWN") is useless, so the
        start and end dates decide."""
        result = []
        now = datetime.utcnow()
        for reward in self.reward_campaigns:
            if not isinstance(reward, dict) or not reward.get("id"):
                continue
            try:
                if not parse_datetime(reward["startsAt"]) <= now <= parse_datetime(reward["endsAt"]):
                    continue
            except (KeyError, ValueError, TypeError):
                continue
            games = [reward["game"]] if reward.get("game") else self.__reward_games_from_text(reward)
            for game in games:
                result.append(
                    {
                        "id": reward["id"],
                        "game": game,
                        "endAt": reward.get("endsAt"),
                        "_reward": True,
                    }
                )
            if games:
                continue
            if self.drops_db.should_notify_campaign(reward["id"]):
                logger.info(
                    f"Reward campaign '{reward.get('name')}' has no game attached and none could "
                    "be guessed, so it can't be prioritised. Put a streamer playing it on your list."
                )
        return result

    def claim_drop_once(self, drop, campaign_id, game, is_account_connected, end_at):
        """Claim a drop at most one time, ever. Returns True when the drop is claimed.

        - Drops we already tried (successfully or not) are never retried.
        - Drops of a game whose account is not connected are skipped without being
          recorded, so they are claimed once the account gets connected. The user is
          warned about the game once a day.
        """
        if self.drops_db.was_attempted(drop.id):
            return self.drops_db.was_claimed(drop.id)
        if is_account_connected is False:
            self.__warn_account_not_connected(campaign_id, game, end_at)
            return False
        claimed = self.claim_drop(drop, game)
        # A failed claim is also stored: we don't try the same drop again
        self.drops_db.record_attempt(
            drop.id, drop.name, game, claimed, benefit=drop.benefit
        )
        return claimed

    def __warn_account_not_connected(self, campaign_id, game, end_at):
        """Warn once per campaign; campaigns that have already ended are not worth a message."""
        seconds = None
        if end_at is not None:
            seconds = int((end_at - datetime.utcnow()).total_seconds())
            if seconds <= 0:
                return
        if not self.drops_db.should_notify_campaign(campaign_id):
            return
        remaining = ""
        if seconds is not None:
            days, rest = divmod(seconds, 86400)
            hours, rest = divmod(rest, 3600)
            remaining = f" - campaign ends in {days}d {hours}h {rest // 60}m"
        logger.warning(
            f"Drops available for {game} but your account is not connected to the game, "
            f"not claiming{remaining}. Connect it at https://www.twitch.tv/drops/inventory",
            extra={"emoji": ":link:", "event": Events.DROP_CLAIM},
        )

    def claim_all_drops_from_inventory(self):
        """Claims what can be claimed. Returns the campaigns in progress (for the games list)."""
        in_progress = []
        inventory = self.__get_inventory()
        if inventory not in [None, {}]:
            if inventory["dropCampaignsInProgress"] not in [None, {}]:
                in_progress = inventory["dropCampaignsInProgress"]
                self.drops_in_progress = {
                    str((c.get("game") or {}).get(k) or "").lower()
                    for c in in_progress
                    for k in ("id", "name", "displayName")
                } - {""}
                for campaign in inventory["dropCampaignsInProgress"]:
                    game = (campaign.get("game") or {}).get("displayName") or campaign.get("name")
                    connected = (campaign.get("self") or {}).get("isAccountConnected")
                    end_at = (
                        parse_datetime(campaign["endAt"]) if campaign.get("endAt") else None
                    )
                    for drop_dict in campaign["timeBasedDrops"]:
                        drop = Drop(drop_dict)
                        drop.update(drop_dict["self"])
                        if drop.is_claimable is True and not self.drops_db.was_attempted(drop.id):
                            drop.is_claimed = self.claim_drop_once(
                                drop, campaign["id"], game, connected, end_at
                            )
                            if connected is not False:
                                time.sleep(random.uniform(5, 10))
        return in_progress

    def sync_campaigns(self, streamers, chunk_size=3):
        campaigns_update = 0
        campaigns = []
        while self.running:
            try:
                # Get update from dashboard each 60minutes
                if (
                    campaigns_update == 0
                    # or ((time.time() - campaigns_update) / 60) > 60
                    # TEMPORARY AUTO DROP CLAIMING FIX
                    # 30 minutes instead of 60 minutes
                    or ((time.time() - campaigns_update) / 30) > 30
                    #####################################
                ):
                    campaigns_update = time.time()

                    # TEMPORARY AUTO DROP CLAIMING FIX
                    in_progress = self.claim_all_drops_from_inventory()
                    #####################################

                    # Get full details from current ACTIVE campaigns
                    # Use dashboard so we can explore new drops not currently active in our Inventory
                    dashboard = self.__get_drops_dashboard(status="ACTIVE")
                    campaigns_details = self.__get_campaigns_details(dashboard)
                    # Twitch can hide the campaign list from this login; then ask TwDrop
                    catalog = (
                        self.__catalog_campaign_dicts()
                        if not dashboard and DropsCatalog.enabled()
                        else []
                    )
                    # Games come from three places so one failing request can't leave the list empty
                    games_recorded = self.__record_games(
                        in_progress + dashboard + campaigns_details
                        + self.__reward_campaign_dicts() + catalog
                    )
                    logger.info(
                        f"Drops sync: {len(dashboard)} active campaigns on the drops dashboard, "
                        f"{len(campaigns_details)} with details, {len(in_progress)} in your inventory, "
                        f"{games_recorded} games recorded"
                        + (f" ({len(catalog)} campaigns from TwDrop)" if catalog else "")
                    )
                    campaigns = []

                    # Going to clear array and structure. Remove all the timeBasedDrops expired or not started yet
                    for index in range(0, len(campaigns_details)):
                        if campaigns_details[index] is not None:
                            campaign = Campaign(campaigns_details[index])
                            if campaign.dt_match is True:
                                # Remove all the drops already claimed or with dt not matching
                                campaign.clear_drops()
                                if campaign.drops != []:
                                    campaigns.append(campaign)
                        else:
                            continue

                # Nothing to track unless a streamer is online with an active campaign:
                # skip the per-minute inventory request (claims still run every 15 minutes)
                if not any(s.drops_condition() for s in streamers):
                    self.__chuncked_sleep(60, chunk_size=chunk_size)
                    continue

                # Divide et impera :)
                campaigns = self.__sync_campaigns(campaigns)

                # Check if user It's currently streaming the same game present in campaigns_details
                for i in range(0, len(streamers)):
                    if streamers[i].drops_condition() is True:
                        # yes! The streamer[i] have the drops_tags enabled and we It's currently stream a game with campaign active!
                        # With 'campaigns_ids' we are also sure that this streamer have the campaign active.
                        # yes! The streamer[index] have the drops_tags enabled and we It's currently stream a game with campaign active!
                        streamers[i].stream.campaigns = list(
                            filter(
                                lambda x: x.drops != []
                                and x.game == streamers[i].stream.game
                                and x.id in streamers[i].stream.campaigns_ids,
                                campaigns,
                            )
                        )

            except (ValueError, KeyError, requests.exceptions.ConnectionError) as e:
                logger.error(f"Error while syncing inventory: {e}")
                campaigns = []
                self.__check_connection_handler(chunk_size)
            except Exception as e:
                # Never let an unexpected error end the sync thread: it would silently stop
                # all drop claiming and the games list until the next restart
                logger.error(
                    f"Unexpected error while syncing drops, will retry: {e!r}", exc_info=True
                )
                campaigns = []

            self.__chuncked_sleep(60, chunk_size=chunk_size)

    def contribute_to_community_goals(self, streamer):
        # Don't bother doing the request if no goal is currently started or in stock
        if any(
            goal.status == "STARTED" and goal.is_in_stock
            for goal in streamer.community_goals.values()
        ):
            json_data = copy.deepcopy(GQLOperations.UserPointsContribution)
            json_data["variables"] = {"channelLogin": streamer.username}
            response = self.post_gql_request(json_data)
            user_goal_contributions = response["data"]["user"]["channel"]["self"][
                "communityPoints"
            ]["goalContributions"]

            logger.debug(
                f"Found {len(user_goal_contributions)} community goals for the current stream"
            )

            for goal_contribution in user_goal_contributions:
                goal_id = goal_contribution["goal"]["id"]
                goal = streamer.community_goals[goal_id]
                if goal is None:
                    # TODO should this trigger a new load context request
                    logger.error(
                        f"Unable to find context data for community goal {goal_id}"
                    )
                else:
                    user_stream_contribution = goal_contribution[
                        "userPointsContributedThisStream"
                    ]
                    user_left_to_contribute = (
                        goal.per_stream_user_maximum_contribution
                        - user_stream_contribution
                    )
                    amount = min(
                        goal.amount_left(),
                        user_left_to_contribute,
                        streamer.channel_points,
                    )
                    if amount > 0:
                        self.contribute_to_community_goal(
                            streamer, goal_id, goal.title, amount
                        )
                    else:
                        logger.debug(
                            f"Not contributing to community goal {goal.title}, user channel points {streamer.channel_points}, user stream contribution {user_stream_contribution}, all users total contribution {goal.points_contributed}"
                        )

    def contribute_to_community_goal(self, streamer, goal_id, title, amount):
        json_data = copy.deepcopy(
            GQLOperations.ContributeCommunityPointsCommunityGoal)
        json_data["variables"] = {
            "input": {
                "amount": amount,
                "channelID": streamer.channel_id,
                "goalID": goal_id,
                "transactionID": token_hex(16),
            }
        }

        response = self.post_gql_request(json_data)

        error = response["data"]["contributeCommunityPointsCommunityGoal"]["error"]
        if error:
            logger.error(
                f"Unable to contribute channel points to community goal '{title}', reason '{error}'"
            )
        else:
            logger.info(
                f"Contributed {amount} channel points to community goal '{title}'"
            )
            streamer.channel_points -= amount
