import ptn_parser
from position_processor import PositionProcessor


class RecordingProcessor(PositionProcessor):
    def __init__(self):
        self.games = []
        self.positions = 0
        self.tps = []

    def add_game(self, size, playtak_id, white_name, black_name, result, komi,
                 rating_white, rating_black, date, tournament) -> int:
        self.games.append(playtak_id)
        return len(self.games)

    def add_position(self, game_id, move, result, tps, next_tps, tak):
        self.positions += 1
        self.tps.append(next_tps)


def make_game(playtak_id: int, notation: str, opening: str = 'swap'):
    return {
        'opening': opening,
        'id': playtak_id, 'size': 6, 'notation': notation, 'result': 'R-0', 'komi': 4,
        'player_white': 'a', 'player_black': 'b', 'rating_white': 1500, 'rating_black': 1500,
        'date': 0, 'tournament': 0,
    }


def test_game_that_cannot_be_replayed_is_skipped_without_touching_the_db():
    # Moves two stones off a square that holds one: legal only under a non-standard opening
    unplayable = make_game(1, 'P A6,P C6,P C4,P D4,P C5,M A6 C6 1 1')
    playable = make_game(2, 'P A6,P C6,P C4')
    processor = RecordingProcessor()

    ptn_parser.add_games_to_db([unplayable, playable], processor, max_plies=10)

    assert processor.games == [2]
    assert processor.positions == 4  # three moves and the final position


def test_double_black_stack_game_starts_with_two_black_flats():
    game = make_game(1, 'P A6,P C6,P C4,P D4,P C5,M A6 C6 1 1', opening='double black stack')
    processor = RecordingProcessor()

    ptn_parser.add_games_to_db([game], processor, max_plies=10)

    assert processor.games == [1]
    assert processor.tps[0] == '22,x5/x6/x6/x6/x6/x6 2 1'
    assert processor.tps[1] == '22,x,1,x3/x6/x6/x6/x6/x6 1 2'
    assert processor.tps[5] == 'x,2,12,x3/x2,1,x3/x2,1,2,x2/x6/x6/x6 1 6'
