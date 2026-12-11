"""Tests that require no Telegram or MTProto network connection."""
import asyncio
from types import SimpleNamespace
from bot.voice import VoiceController, VoiceSettings, flood_seconds

class FakeDB:
    def __init__(self): self.mode = None
    async def execute(self, sql, params): self.mode = {'mode':params[1], 'updated_at':params[2]}
    async def query(self, sql, params, one=False): return self.mode

class FakeDriver:
    def __init__(self): self.joins=0; self.leaves=0
    async def join(self, chat_id): self.joins += 1
    async def leave(self, chat_id): self.leaves += 1
    async def close(self): pass


def test_auto_cooldown_and_manual_override():
    async def scenario():
        now=[1000]
        db=FakeDB()
        driver=FakeDriver()
        settings=VoiceSettings(api_id=12,api_hash='x',session_string='secret',chat_id=-100123,
                               on_seconds=300,rest_seconds=600)
        controller=VoiceController(SimpleNamespace(db=db),settings,driver,clock=lambda:now[0])
        await controller.set_mode(-100123,'auto')
        await controller.step()
        assert driver.joins == 1 and controller.connected
        now[0] += 301
        await controller.step()
        assert driver.leaves == 1 and controller.state == 'resting'
        now[0] += 300
        await controller.step()
        assert driver.joins == 1
        await controller.set_mode(-100123,'join')
        await controller.step()
        assert driver.joins == 2
        await controller.set_mode(-100123,'off')
        await controller.step()
        assert driver.leaves == 2 and not controller.connected
    asyncio.run(scenario())


def test_floodwait_enforces_server_limit():
    class FloodWait(Exception):
        def __init__(self): self.value = 70
    assert flood_seconds(FloodWait()) >= 70
    assert flood_seconds(RuntimeError('other')) is None
