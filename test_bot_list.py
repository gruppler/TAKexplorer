import pytest

import bot_list


def pages(*pages_of_players):
    def get_page(page: int):
        items = pages_of_players[page] if page < len(pages_of_players) else []
        return {'items': [{'name': name, 'isbot': isbot} for name, isbot in items]}
    return get_page


def test_fetches_the_flagged_accounts_of_every_page():
    get_page = pages(
        [('NoviceBot5', True), ('human', False)],
        [('other', False)],
        [('GravelBot', True)],
    )
    assert bot_list.fetch_playtak_bots(get_page) == ['NoviceBot5', 'GravelBot']


def test_a_list_without_bots_is_an_error():
    with pytest.raises(ValueError):
        bot_list.fetch_playtak_bots(pages([('human', False)]))


def test_merged_list_keeps_the_known_bots():
    merged = bot_list.merge_bots(['NoviceBot5', 'TopazBot'])
    assert 'NoviceBot5' in merged
    assert set(bot_list.KNOWN_BOTS) <= set(merged)
    assert merged.count('TopazBot') == 1


def test_saved_list_is_loaded_with_the_known_bots(tmp_path):
    path = str(tmp_path / 'bots.json')
    bot_list.save_bots(path, ['NoviceBot5'])
    assert 'NoviceBot5' in bot_list.load_bots(path)
    assert 'TopazBot' in bot_list.load_bots(path)


def test_missing_or_broken_file_gives_the_known_bots(tmp_path):
    path = tmp_path / 'bots.json'
    assert set(bot_list.load_bots(str(path))) == set(bot_list.KNOWN_BOTS)
    path.write_text('{"not": "a list"')
    assert set(bot_list.load_bots(str(path))) == set(bot_list.KNOWN_BOTS)
