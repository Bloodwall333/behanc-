from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]

def test_module_exists():
    path=ROOT/'bot/xp/me_snapshot_v6120.py'
    assert path.is_file()
    source=path.read_text('utf-8')
    assert 'build_me_snapshot' in source
    assert 'Playwright' in source

def test_controller_calls_builder():
    txt=(ROOT/'bot/xp/controller.py').read_text('utf-8')
    assert 'build_me_snapshot' in txt
    assert 'reply_photo' in txt
