"""Checks for the --connect phonebook lookup: python3 test_bbs_connect.py"""
from bbs_terminal import find_bbs

CONFIG = {
    'bbs_list': [
        {'name': 'RapidFire BBS', 'host': 'rapidfire.example.org', 'port': 64128,
         'username': ''},
        {'name': 'The Hidden', 'host': 'hidden.example.org', 'port': 23},
    ],
    'favorites': [
        {'name': 'RapidFire BBS', 'host': 'rapidfire.example.org', 'port': 64128,
         'username': 'favorite-user'},
    ],
}


def test_find_bbs():
    entry, certain = find_bbs('rapidfire', CONFIG)
    assert entry['host'] == 'rapidfire.example.org'
    assert entry['username'] == 'favorite-user'  # favorites win over duplicates
    assert certain

    entry, certain = find_bbs('rapdife', CONFIG)
    assert entry['host'] == 'rapidfire.example.org'
    assert not certain  # typo asks for confirmation

    assert find_bbs('hidden', CONFIG)[1] is False
    assert find_bbs('zzzzzz', CONFIG) == (None, False)


if __name__ == '__main__':
    test_find_bbs()
    print('ok')
