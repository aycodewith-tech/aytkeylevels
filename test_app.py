import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from app import Bar, Bridge, Desk, FRAMES, RULES, closed_candles, detect


def bars(values):
    return [Bar(i*3600,*b) for i,b in enumerate(values)]


def patterns(data, daily=()):
    return {(hit['pattern'],hit['side']) for hit in detect(bars(data),daily)}


class ScannerTests(unittest.TestCase):
    def test_order_and_exclude_live_candles_in_all_frames(self):
        source = 'time,open,high,low,close\n1970-01-02 00:00:00+00:00,2,3,1,2\n1970-01-01 00:00:00+00:00,2,3,1,2\n'
        for tf in FRAMES:
            self.assertEqual([b.t for b in closed_candles(source,tf,86400)], [0])
            self.assertEqual([b.t for b in closed_candles(source,tf,172800)], [0,86400])

    def test_crt_candle_and_keylevel_sweeps(self):
        data = [(10,12,8,10)]*11+[(10,11,6,9)]
        p = patterns(data,[Bar(-86400,10,14,7,10),Bar(0,10,14,5,10)])
        self.assertTrue({(name,'bullish') for name in ('CRT','Candle high/low sweep','Keylevel sweep')} <= p)
        self.assertNotIn(('CRT','bullish'),patterns(data[:-1]+[(10,13,6,9)]))

    def test_fvg(self):
        data = [(10,12,8,10)]*10+[(12,18,11,17),(17,20,15,19),(18,19,14,18)]
        self.assertIn(('FVG retest','bullish'),patterns(data))

    def test_order_block_and_breaker(self):
        data = [(10,13,7,11)]*9+[(11,13,7,10),(10,17,9,16)]
        self.assertIn(('Order block retest','bullish'),patterns(data+[(16,17,12,15)]))
        self.assertIn(('Breaker block retest','bearish'),patterns(data+[(15,15,5,6),(6,8,5,6)]))

    def test_confirmed_swing_and_inducement(self):
        data = [(10,12,8,10)]*4+[(9,12,5,10),(9,12,7,10),(10,15,8,13),(12,13,8,11),(11,13,9,12),(13,17,10,16),(15,16,7,14),(14,15,9,13),(13,14,8,12),(12,13,6,10)]
        p = patterns(data)
        self.assertIn(('Swing point liquidity sweep','bullish'),p)
        self.assertIn(('Structure inducement sweep','bullish'),p)
        self.assertEqual(len(RULES),8)
        # The new candle cannot itself confirm a pivot that's only one bar old.
        self.assertNotIn(('Swing point liquidity sweep','bullish'),patterns([(10,12,8,10)]*10+[(10,12,7,10),(10,12,9,10),(10,12,6,10)]))


class AlertTests(unittest.TestCase):
    def test_baseline_dedupe_snooze_resume_ack_and_reload(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d)/'state.json'
            desk = Desk(path)
            def apply(t):
                return desk.apply([{'symbol':'Example','frame':'H1','candle':t,'hits':[{'pattern':'CRT','side':'bullish','level':2}]}],desk.settings,0)
            apply(100)
            self.assertFalse(desk.ring_due())
            apply(200); apply(200); apply(150)
            self.assertEqual(len(desk.alerts),1)
            self.assertTrue(desk.ring_due())
            Bridge(desk).snooze(5)
            self.assertFalse(desk.ring_due())
            again = Desk(path)
            self.assertFalse(again.ring_due())
            self.assertTrue(again.ring_due(again.snooze_until+1))
            Bridge(again).snooze(0)
            self.assertTrue(again.ring_due())
            Bridge(again).acknowledge()
            self.assertFalse(Desk(path).ring_due())

    def test_audio_repeat_and_snooze(self):
        with tempfile.TemporaryDirectory() as d:
            desk = Desk(Path(d)/'state.json')
            desk.alerts = [{'pending':True}]
            played = threading.Event()
            def native(*a,**k):
                played.set()
            with patch('app.sys.platform','darwin'), patch('app.subprocess.run',side_effect=native) as sound:
                thread = threading.Thread(target=desk.audio)
                thread.start()
                try:
                    self.assertTrue(played.wait(1))
                    time.sleep(.05); played.clear()
                    self.assertTrue(played.wait(5))
                    desk.snooze(5)
                    time.sleep(.1)
                    self.assertEqual(sound.call_count,2)
                finally:
                    desk.stop.set(); desk.audio_wake.set(); thread.join(1)


if __name__=='__main__':
    unittest.main()
