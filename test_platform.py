import asyncio
from collections import namedtuple
from datetime import timezone
from pathlib import Path
import tempfile
import threading
import types
import unittest
from unittest.mock import AsyncMock, Mock, patch
import app
import runtime_info as platform_info
from local_mt5 import LocalMT5


class PlatformTests(unittest.TestCase):
    def test_windows_device_storage_and_webview(self):
        fake = types.SimpleNamespace(HKEY_LOCAL_MACHINE=1, OpenKey=Mock(), QueryValueEx=Mock(return_value=('Example PC', 1)))
        fake.OpenKey = lambda *_: patch.object(fake, 'test_key', 1, create=True)
        with patch('runtime_info.sys.platform', 'win32'), patch.dict('sys.modules', winreg=fake), patch.dict('os.environ', LOCALAPPDATA='test-appdata'), patch('runtime_info.platform.release',return_value='11'), patch('runtime_info.platform.machine',return_value='AMD64'):
            self.assertEqual(platform_info.device_info(), {'os':'Windows','version':'11','architecture':'AMD64','model':'Example PC'})
            self.assertEqual(platform_info.connection_order('auto'),('local','mcp'))
            self.assertEqual(platform_info.webview_gui(),'edgechromium')
            self.assertEqual(platform_info.state_path(),Path('test-appdata','AYTRADES KEYLEVELS','state.json'))

    def test_windows_falls_back_to_mcp_and_local_override_does_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            desk = app.Desk(Path(tmp)/'state.json')
            with patch('app.sys.platform','win32'), patch('app.connect_local',AsyncMock(side_effect=RuntimeError('not found'))), patch('app.connect_mcp',AsyncMock(return_value={'account':{'balance':1}})) as mcp:
                self.assertEqual(asyncio.run(app.connect(desk,once=True)),{'account':{'balance':1}})
                mcp.assert_awaited_once_with(desk,True)
                with self.assertRaisesRegex(RuntimeError, 'local: not found'):
                    asyncio.run(app.connect(desk,once=True,mode='local'))
                self.assertEqual(mcp.await_count,1)

    def test_windows_alert_uses_native_sound(self):
        with tempfile.TemporaryDirectory() as tmp:
            desk = app.Desk(Path(tmp)/'state.json')
            desk.check_audio.set()
            played = threading.Event()
            def play(_):
                desk.stop.set()
                desk.audio_wake.set()
                played.set()
            fake = types.SimpleNamespace(MessageBeep=Mock(side_effect=play), MB_ICONEXCLAMATION=48)
            with patch('app.sys.platform','win32'), patch.dict('sys.modules', winsound=fake):
                thread = threading.Thread(target=desk.audio, daemon=True)
                thread.start()
                self.assertTrue(played.wait(2))
                thread.join(2)
                fake.MessageBeep.assert_called_once_with(48)
                self.assertEqual(desk.sound,'Native sound played')


class LocalAdapterTests(unittest.TestCase):
    def test_local_scan_account_positions_orders_history_and_all_timeframes(self):
        mt5 = Mock()
        nt = lambda record, **kw: namedtuple(record,kw)(**kw)
        mt5.initialize.return_value = True
        mt5.account_info.return_value = nt('Account',balance=100,equity=107,currency='USD')
        mt5.positions_get.return_value = (nt('Position',symbol='Example',ticket=15,profit=7,price_open=10),)
        mt5.orders_get.return_value = (nt('Order',symbol='Example',ticket=16,price_open=8),)
        mt5.history_deals_get.return_value = (nt('Deal',time=86400,time_msc=86400000,profit=3),)
        mt5.symbols_get.return_value = (nt('Symbol',name='Example'),)
        mt5.symbol_info.return_value = nt('Info',select=False)
        mt5.symbol_select.return_value = True
        for tf, seconds in app.FRAMES.items():
            setattr(mt5,'TIMEFRAME_'+tf,seconds)
        def bars(symbol, tf, offset, count):
            return [dict(time=i*tf,open=10,high=12,low=8,close=10) for i in range(20)]
        mt5.copy_rates_from_pos.side_effect = bars
        with tempfile.TemporaryDirectory() as tmp:
            desk = app.Desk(Path(tmp)/'state.json')
            desk.settings = {'symbols':['Example'],'interval':60}
            with patch.dict('os.environ', AYTRADES_MT5_TERMINAL=''), LocalMT5(mt5) as session:
                data = asyncio.run(app.collect(session,desk,persist=False,transport='Local MT5'))
                with self.assertRaisesRegex(ValueError,'read-only'):
                    asyncio.run(app.call(session,'place_market_order'))
            self.assertEqual(data['status'],'Live')
            self.assertEqual(data['account']['balance'],100)
            self.assertEqual(data['positions'][0]['ticket'],'15')
            self.assertEqual(data['orders'][0]['ticket'],'16')
            self.assertEqual(data['deals'][0]['time'],'1970-01-02T00:00:00+00:00')
            self.assertEqual(data['available'],['Example'])
            self.assertEqual([(r['frame'],r['candle']) for r in data['signals']],[(tf,n*19) for tf,n in app.FRAMES.items()])
            self.assertTrue(all(d.tzinfo==timezone.utc for d in mt5.history_deals_get.call_args.args))
            self.assertFalse(desk.file.exists())
            mt5.initialize.assert_called_once_with(timeout=12000)
            mt5.shutdown.assert_called_once()
