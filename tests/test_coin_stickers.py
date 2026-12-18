from bot.coin_flip_v618 import STICKERS, MAX_ASSET, choose_side, validate_stickers


def test_coin_stickers_fit_telegram_limits():
    hashes = validate_stickers()
    assert set(hashes) == {'cara', 'coroa'}
    assert hashes['cara'] != hashes['coroa']
    for path in STICKERS.values():
        data = path.read_bytes()
        assert data[:4] == b'\x1a\x45\xdf\xa3'  # WebM/Matroska
        assert len(data) <= MAX_ASSET


def test_choose_side_is_valid():
    assert {choose_side() for _ in range(64)} <= {'cara', 'coroa'}
