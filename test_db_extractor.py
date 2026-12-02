import sqlite3
from contextlib import closing

from base_types import BoardSize
from db_extractor import get_games_from_db, get_ptn

NOTATION = ','.join(['P A1'] * 16)


def make_games_db(path, with_opening_column: bool, rows):
    opening_column = ", opening TEXT" if with_opening_column else ""
    with closing(sqlite3.connect(path)) as db:
        db.execute(f"""
            CREATE TABLE games (
                id INTEGER PRIMARY KEY, size INT, notation TEXT,
                player_white TEXT, player_black TEXT,
                rating_white INT, rating_black INT{opening_column}
            )
        """)
        for row in rows:
            placeholders = ','.join('?' * len(row))
            db.execute(f"INSERT INTO games VALUES ({placeholders})", row)
        db.commit()


def get_ids(path, **kwargs):
    games = get_games_from_db(
        db_file=str(path), board_size=BoardSize(6), num_plies=12, num_games=100, min_rating=1200,
        **kwargs,
    )
    return [game['id'] for game in games]


def test_extracts_one_opening_at_a_time(tmp_path):
    path = tmp_path / 'games.db'
    make_games_db(path, True, [
        (1, 6, NOTATION, 'a', 'b', 1500, 1500, 'swap'),
        (2, 6, NOTATION, 'a', 'b', 1500, 1500, 'double black stack'),
        (3, 6, NOTATION, 'a', 'b', 1500, 1500, None),
    ])
    assert get_ids(path) == [1, 3]
    assert get_ids(path, opening='double black stack') == [2]


def test_works_without_an_opening_column(tmp_path):
    path = tmp_path / 'games.db'
    make_games_db(path, False, [(1, 6, NOTATION, 'a', 'b', 1500, 1500)])
    assert get_ids(path) == [1]
    assert get_ids(path, opening='double black stack') == []


def test_ptn_names_a_non_standard_opening():
    game = {
        'date': 1789071171349, 'player_white': 'a', 'player_black': 'b', 'result': '0-1', 'size': 6,
        'rating_white': 1500, 'rating_black': 1500, 'timertime': 600, 'timerinc': 1, 'komi': 4,
        'notation': 'P A6,P C6',
    }
    assert '[Opening' not in get_ptn({**game, 'opening': 'swap'})
    assert '[Opening' not in get_ptn(game)
    assert '[Opening "double black stack"]' in get_ptn({**game, 'opening': 'double black stack'})


def test_leaves_out_the_games_of_the_given_bots(tmp_path):
    path = tmp_path / 'games.db'
    make_games_db(path, True, [
        (1, 6, NOTATION, 'human', 'NewBot', 1500, 1500, 'swap'),
        (2, 6, NOTATION, 'NewBot', 'human', 1500, 1500, 'swap'),
        (3, 6, NOTATION, 'human', 'other', 1500, 1500, 'swap'),
    ])
    assert get_ids(path, exclude_bots=True, bot_names=['NewBot']) == [3]
    assert get_ids(path, exclude_bots=False, bot_names=['NewBot']) == [1, 2, 3]
