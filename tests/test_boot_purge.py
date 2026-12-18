from bot.temp_cleanup import purge


def test_boot_purge_wipes_leftovers_and_keeps_state(tmp_path):
    data, logs, tmp = tmp_path / 'data', tmp_path / 'logs', tmp_path / 'tmp'
    for folder in (data / 'music_next_ab12', data / 'screen_xy99', data / 'screen_dashboard',
                   data / 'voice_runtime', logs / 'diagnostics_v62772', tmp / 'behanc_find_1'):
        folder.mkdir(parents=True)
    (data / 'music_next_ab12' / 'voice.m4a').write_bytes(b'x' * 10)
    (data / 'music_pin.json').write_text('{}')
    (data / 'bot.db').write_text('db')
    (data / 'voice_runtime' / 'restarts_x.json').write_text('{}')
    (data / 'voice_runtime' / 'peer.json').write_text('[]')
    (logs / 'diagnostics_v62772' / 'a.jsonl').write_text('{}')
    (logs / 'launcher.log').write_bytes(b'line\n' * 300_000)

    result = purge(data, logs, tmp)

    assert not (data / 'music_next_ab12').exists() and not (data / 'screen_xy99').exists()
    assert not (data / 'voice_runtime' / 'restarts_x.json').exists()
    assert not (tmp / 'behanc_find_1').exists()
    assert (logs / 'diagnostics_v62772').is_dir() and not any((logs / 'diagnostics_v62772').iterdir())
    for kept in ('music_pin.json', 'bot.db', 'screen_dashboard', 'voice_runtime/peer.json'):
        assert (data / kept).exists(), kept
    assert (logs / 'launcher.log').stat().st_size <= 512 * 1024
    assert result['deleted'] >= 5 and result['bytes_freed'] > 0
