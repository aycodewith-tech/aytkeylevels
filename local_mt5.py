"""Read-only adapter for the official MetaTrader 5 Windows terminal bindings."""
import csv
from datetime import datetime, timezone
import io
import os


def csv_text(records, fields):
    dest = io.StringIO(newline='')
    writer = csv.DictWriter(dest, fieldnames=fields, extrasaction='ignore')
    writer.writeheader()
    writer.writerows(records)
    return dest.getvalue()


def utc_time(epoch):
    return datetime.fromtimestamp(int(epoch), timezone.utc).isoformat()


class LocalMT5:
    def __init__(self, mt5):
        self.mt5 = mt5

    def __enter__(self):
        path = os.environ.get('AYTRADES_MT5_TERMINAL')
        args = [path] if path else []
        if not self.mt5.initialize(*args, timeout=12000):
            raise RuntimeError(f'Cannot connect to signed-in MT5 (local): {self.mt5.last_error()}')
        return self

    def __exit__(self, *unused):
        self.mt5.shutdown()

    def result(self, value, label):
        if value is None:
            raise RuntimeError(f'{label}: {self.mt5.last_error()}')
        return value

    # Keep all calls on the connection worker thread, including initialize/shutdown.
    async def read(self, method, args):
        mt = self.mt5
        if method == 'get_account_info':
            return self.result(mt.account_info(), 'Account')._asdict()
        if method == 'get_all_positions':
            result = self.result(mt.positions_get(), 'Positions')
            fields = ('symbol','ticket','type','volume','price_open','sl','tp','profit')
        elif method == 'get_all_pending_orders':
            result = self.result(mt.orders_get(), 'Pending orders')
            fields = ('symbol','ticket','type','volume_current','price_open','sl','tp')
        elif method == 'get_deals':
            start, end = (datetime.fromisoformat(args[key]).replace(tzinfo=timezone.utc)
                          for key in ('from_date', 'to_date'))
            options = {'group': args['symbol']} if args.get('symbol') else {}
            result = self.result(mt.history_deals_get(start, end, **options), 'Deals')
            fields = ('time','time_msc','symbol','ticket','type','volume','price','profit','commission','swap','fee')
            return csv_text(({**r._asdict(), 'time':utc_time(r.time)} for r in result), fields)
        elif method == 'get_symbols':
            return [s.name for s in self.result(mt.symbols_get(group=args['group']), 'Symbols')]
        elif method == 'get_candles_latest':
            symbol = args['symbol_name']
            info = self.result(mt.symbol_info(symbol), f'Symbol {symbol}')
            if not info.select and not mt.symbol_select(symbol, True):
                raise RuntimeError(f'Cannot subscribe to {symbol}: {mt.last_error()}')
            frame = getattr(mt, 'TIMEFRAME_' + args['timeframe'])
            result = self.result(mt.copy_rates_from_pos(symbol, frame, 0, args['count']), f'Candles {symbol}')
            fields = ('time','open','high','low','close')
            return csv_text(({**{k:float(r[k]) for k in fields[1:]}, 'time':utc_time(r['time'])} for r in result), fields)
        else:
            raise ValueError('Only read-only MT5 calls are permitted')
        return csv_text((r._asdict() for r in result), fields)
