"""A second opinion on which games have drops campaigns right now.

Twitch hides the campaign list (the drops dashboard) from the login this miner uses: the
request succeeds and the list comes back empty. TwDrop.de is a public tracker that lists the
same active campaigns on plain HTML pages, so when the dashboard is empty the miner reads the
games from there. It only gives the games and how many campaigns each has; the drops
themselves are still tracked through your Twitch inventory.

Set TCPM_DROPS_CATALOG=false to never contact TwDrop.
"""
import html
import logging
import os
import re
import time

from TwitchChannelPointsMiner.net import http

logger = logging.getLogger(__name__)

URL = "https://twdrop.de/"
USER_AGENT = "TwitchMiner (+https://github.com/Poag/TwitchMiner)"
MAX_PAGES = 15  # about 40 games a page and 110 games today; stops earlier at an empty page
PAGE_DELAY = 1.0  # seconds between pages, to stay polite
# TwDrop is German: the few names it translates are put back to the names Twitch uses
NAME_ALIASES = {"Besondere Events": "Special Events"}

_CARD = re.compile(r'<div class="group bg-white')
_LINK = re.compile(r'href="https://twdrop\.de/games/([\w\-]+)"')
_NAME = re.compile(r'alt="([^"]+)"')
_BOXART = re.compile(r"ttv-boxart/(\d+)")
_ACTIVE = re.compile(r"(\d+)\s*aktiv")


def enabled():
    return os.environ.get("TCPM_DROPS_CATALOG", "true").strip().lower() not in (
        "0", "false", "no", "off",
    )


def parse_games(page_html):
    """Game cards of one TwDrop page: [{"id" (Twitch game id or None), "name", "active"}]."""
    games = []
    for card in _CARD.split(page_html)[1:]:
        if not _LINK.search(card):
            continue
        name = _NAME.search(card)
        active = _ACTIVE.search(card)
        if not name or not active or int(active.group(1)) < 1:
            continue
        name = html.unescape(name.group(1)).strip()
        boxart = _BOXART.search(card)
        games.append(
            {
                "id": boxart.group(1) if boxart else None,
                "name": NAME_ALIASES.get(name, name),
                "active": int(active.group(1)),
            }
        )
    return games


def fetch_active_games():
    """Every game with an active campaign on TwDrop, or [] when it can't be read."""
    games, seen = [], set()
    for page in range(1, MAX_PAGES + 1):
        try:
            response = http.get(
                URL, params={"page": page}, headers={"User-Agent": USER_AGENT}, timeout=20
            )
            response.raise_for_status()
        except Exception as e:
            logger.warning(f"Could not read the TwDrop catalog (page {page}): {e}")
            return games if page > 1 else []
        found = [g for g in parse_games(response.text) if g["name"] not in seen]
        if not found:
            break
        for g in found:
            seen.add(g["name"])
        games.extend(found)
        time.sleep(PAGE_DELAY)
    return games
