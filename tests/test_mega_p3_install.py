"""Built-in unittest smoke checks without pytest dependency."""
from __future__ import annotations
import asyncio
import hashlib
from pathlib import Path
import tempfile
import unittest
from bot.call_ownership import CallOwnership, CallBusy
from bot.party import Party
from bot.progressive import has_faststart_mp4
from bot.link_media import LinkMedia


class UltraInstallTests(unittest.TestCase):
    def test_single_call_owner(self):
        async def check():
            owner=CallOwnership()
            generation=await owner.claim('screen')
            with self.assertRaises(CallBusy): await owner.claim('music')
            self.assertTrue(await owner.release('screen',generation))
            self.assertEqual(owner.owner,None)
        asyncio.run(check())

    def test_r2_gallery_is_retained(self):
        folder=Path(__file__).resolve().parents[1]
        digest=hashlib.sha256((folder/'bot/link_gallery.py').read_bytes()).hexdigest()
        self.assertEqual(digest,'6e8958eb6064c67bb3b6fc59e371a1447fffef72b741b341f5775a274c6b798f')

    def test_mp4_header_identification(self):
        def atom(t,data): return (len(data)+8).to_bytes(4,'big')+t+data
        with tempfile.TemporaryDirectory() as tmp:
            fast=Path(tmp)/'fast.mp4'; slow=Path(tmp)/'slow.mp4'
            ftyp=atom(b'ftyp',b'isom0000'); moov=atom(b'moov',b'X'*20); mdat=atom(b'mdat',b'Y'*20)
            fast.write_bytes(ftyp+moov+mdat);slow.write_bytes(ftyp+mdat+moov)
            self.assertTrue(has_faststart_mp4(fast));self.assertFalse(has_faststart_mp4(slow))

    def test_party_chooser(self):
        party=Party(object())
        self.assertIn(party.pick('Blue | Black'),('PARTY | RANDOM PICK\nBlue','PARTY | RANDOM PICK\nBlack'))

    def test_max_four_hours(self):
        from unittest.mock import patch
        with patch.dict('os.environ', {'SCREEN_MAX_MINUTES':'240','SCREEN_MAX_MB':'2048'}):
            value=LinkMedia(None,mode='screen')
            self.assertEqual(value.max_seconds,14400)
            self.assertEqual(value.max_bytes,2048*1024*1024)


if __name__=='__main__': unittest.main()
