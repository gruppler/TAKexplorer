"""Which playtak accounts are bots.

Playtak flags its bot accounts, and the daily import fetches that list
(`fetch_playtak_bots`). It is merged with `KNOWN_BOTS`, because playtak only
lists accounts that still have a rating: older bots have dropped off it.
"""
import json
from typing import Callable, Iterable

import requests

PLAYTAK_RATINGS_URL = 'https://api.playtak.com/v1/ratings'
PAGE_SIZE = 5000
MAX_PAGES = 100

# Bots that playtak may no longer list
KNOWN_BOTS = [
    'AaaarghBot',
    'alphabot',
    'alphatak_bot',
    'AlphaTakBot_5x5',
    'antakonistbot',
    'BeginnerBot',
    'BerryBot',
    'BloodlessBot',
    'CairnBot',
    'CataklysmBot',
    'CobbleBot',
    'CrumBot',
    'cutak_bot',
    'DoubleStackBot',
    'FlashBot',
    'FPABot',
    'FriendlyBot',
    'Geust93',
    'IntuitionBot',
    'kriTakBot',
    'robot',
    'ShlktBot',
    'SlateBot',
    'sTAKbot1',
    'sTAKbot2',
    'SyntaksBot',
    'Taik',
    'TakkenBot',
    'TakkerBot',
    'TakkerusBot',
    'takkybot',
    'TakticianBot',
    'TakticianBotDev',
    'Tiltak_Bot',
    'TopazBot',
    'VerekaiBot1',
    'WilemBot',
]


def get_ratings_page(page: int) -> dict:
    """One page of playtak's rating list. Pages are counted from 0."""
    response = requests.get(PLAYTAK_RATINGS_URL, params={'limit': PAGE_SIZE, 'page': page}, timeout=60)
    response.raise_for_status()
    return response.json()


def fetch_playtak_bots(get_page: Callable[[int], dict] = get_ratings_page) -> list[str]:
    """The names of all accounts that playtak flags as bots."""
    bots = []
    for page in range(MAX_PAGES):
        items = get_page(page)['items']
        if not items:
            break
        bots.extend(player['name'] for player in items if player.get('isbot'))
    if not bots:
        # Every list so far had bots in it: an empty one means the API changed
        raise ValueError("playtak did not list any bots")
    return bots


def merge_bots(*bot_lists: Iterable[str]) -> list[str]:
    """All names of the given lists and of `KNOWN_BOTS`, each once, sorted."""
    names = set(KNOWN_BOTS)
    for bot_list in bot_lists:
        names.update(bot_list)
    return sorted(names, key=str.lower)


def save_bots(path: str, bots: Iterable[str]):
    with open(path, 'w', encoding='utf-8') as bots_file:
        json.dump(list(bots), bots_file)


def load_bots(path: str) -> list[str]:
    """The saved bot list, or `KNOWN_BOTS` when there is none that can be read."""
    try:
        with open(path, encoding='utf-8') as bots_file:
            bots = json.load(bots_file)
        if isinstance(bots, list) and all(isinstance(name, str) for name in bots):
            return merge_bots(bots)
    except (OSError, ValueError):
        pass
    return merge_bots()
