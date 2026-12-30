import threading
import unittest
from datetime import date
from unittest.mock import Mock, patch

import sabre_core as c
import sabre_terminal as t


DEP, RET = date(2027, 3, 2), date(2027, 3, 6)
ROUTE = dict(origin='ICN', destination='MFM', returnOrigin='HKG', airline='TW',
             depFlight='TW055', retFlight='TW056', days=[4], pax=1, fareOnly=True)
PAIR = '0TW55Y02MARICNMFMNN1§0TW56Y06MARHKGICNNN1'
OUT = ' 1 TW 55Y 02MAR 2 ICNMFM SS1 1900 2305'
BACK = ' 2 TW 56Y 06MAR 6 HKGICN SS1 0005 0720'
SEGS = OUT + '\n' + BACK
PRICE = SEGS + '\nFARE KRW 223600\nTOTAL KRW 521600\n'


class FakeTerminal:
    def __init__(self, *responses):
        self.cmd = Mock(side_effect=responses)
        self.close = Mock()

    @property
    def commands(self):
        return [call.args[0] for call in self.cmd.call_args_list]


class OpenTerminalTests(unittest.TestCase):
    def test_period_uses_rebooking_price_for_open_jaw(self):
        import tempfile
        from pathlib import Path
        for inbound, expected in [('HKG', 'WPNCB'), ('MFM', 'WPNC')]:
            term = FakeTerminal('IGD')
            def quote(*args, **kwargs):
                self.assertEqual(term._price_cmd, expected)
                return 470000
            with tempfile.TemporaryDirectory() as folder, \
                 patch.object(t, '_connect_or_relogin', return_value=term), \
                 patch.object(t, 'query_date', side_effect=quote):
                t.run_job(dict(ROUTE, returnOrigin=inbound), 4, DEP, DEP, DEP, Mock(),
                          threading.Event(), out_path=Path(folder) / 'test.xlsx')

    def test_fast_and_replace(self):
        term = FakeTerminal('IGD', SEGS, PRICE, SEGS, PRICE)
        for _ in range(2):
            self.assertEqual(t._query_long_sell(term, ROUTE, 4, DEP, 0), 223600)
        self.assertEqual(term.commands, ['I', PAIR, 'WPNCB', 'XI§' + PAIR, 'WPNCB'])
        wrong = FakeTerminal('IGD', SEGS, PRICE.replace('HKG', 'MFM'))
        self.assertEqual(t._query_long_sell(wrong, ROUTE, 4, DEP, 0), c.ERR)

    def test_availability_and_reserve_fallback(self):
        plan = dict(ROUTE, depDate=DEP, retDate=RET, depClass='Y', retClass='Y')
        term = FakeTerminal('IGD', SEGS)
        self.assertEqual(t._sell_exact_segments(term, plan), SEGS)
        self.assertEqual(term.commands, ['I', PAIR])
        for reserve in (False, True):
            with self.subTest(reserve=reserve), patch.object(t, 'find_flight', return_value={'classes': {'Y': 9}, 'line': 1}) as find:
                if reserve:
                    term = FakeTerminal('IGD', 'FORMAT', 'IGD', OUT, BACK)
                    self.assertEqual(t._sell_exact_segments(term, plan), SEGS)
                else:
                    term = FakeTerminal('IGD', OUT, BACK, 'NO LOWER FARE', PRICE)
                    self.assertEqual(t._query_via_avail(term, ROUTE, 4, DEP, 0), 223600)
                self.assertEqual([x.args[1] for x in find.call_args_list], ['102MARICNMFM¥TW', '106MARHKGICN¥TW'])

    def test_default_return_and_parser_keyword_compatibility(self):
        for value in (None, '', 'MFM'):
            with self.subTest(value=value):
                route = dict(ROUTE)
                if value is None:
                    route.pop('returnOrigin')
                else:
                    route['returnOrigin'] = value
                term = FakeTerminal('IGD', SEGS, 'fare')
                with patch.object(c, 'parse_wpncb', return_value=223600) as parse:
                    self.assertEqual(t._query_long_sell(term, route, 4, DEP, 0), 223600)
                    self.assertNotIn('return_origin', parse.call_args.kwargs)
                self.assertEqual(term.commands[1], PAIR.replace('HKG', 'MFM'))

    def test_single_overnight(self):
        term = FakeTerminal()
        with patch.object(t, '_query_roundtrip_detail', side_effect=[(c.SOLD, None), (521600, {})]) as query, \
             patch.object(t, 'find_flight', return_value={'nextDay': True}) as find:
            self.assertEqual(t.query_by_korea_dates(term, ROUTE, DEP, RET), (521600, {}))
            self.assertEqual(find.call_args.args[1], '105MARHKGICN¥TW')
            self.assertEqual(query.call_args.args[3], date(2027, 3, 5))

    def test_baggage_reprice_and_cache(self):
        term = FakeTerminal()
        term._price_cmd = 'WPNC'
        for airport in ('HKG', 'MFM'):
            price = PRICE.replace('HKG', airport).replace('56Y', '56B')
            term.cmd.side_effect = [price, price, 'OK', price.replace('223600', '240000')]
            with patch.object(t, '_check_baggage', side_effect=[[True, False], [True, True]]), \
                 patch.object(t, 'find_flight', return_value={'classes': {'Y': 9, 'B': 9}}) as find:
                result = t._price_itinerary(term, 'TW', 'ICN', 'MFM', 55, 56, '02MAR', '06MAR', 1, True, 0,
                                            route=dict(ROUTE, returnOrigin=airport), dep=DEP, ret=RET, include_baggage=True)
                self.assertEqual(result, 240000)
                self.assertEqual(find.call_args.args[1], f'106MAR{airport}ICN¥TW')
        self.assertEqual(len(term._bag_cache), 2)

    def test_last_dates_do_not_mix_seasons_or_return_airports(self):
        routes = [dict(ROUTE, endDate='2027-03-08'), dict(ROUTE, returnOrigin='', endDate='2027-03-10')]
        term = FakeTerminal()

        def availability(cmd, **kwargs):
            if cmd == 'I':
                return 'IGD'
            day, pair = cmd[1:6], cmd[6:12]
            no = 55 if pair == 'ICNMFM' else 56
            if pair == 'HKGICN' and int(day[:2]) > 12:
                return ''
            return f' {day} TUE {pair[:3]}/Z¥9 {pair[3:]}/-2\n 1TW {no} Y9 {pair} 2010 2355 738 0 DC /E\n'

        term.cmd.side_effect = availability
        with patch.object(t, '_connect_or_relogin', return_value=term):
            result = t.discover_last_end_dates(list(enumerate(routes)), routes, DEP, Mock(), threading.Event(), horizon_days=12)
        self.assertEqual([r['lastRet'] for r in result], ['2027-03-12', '2027-03-14'])
        self.assertFalse(result[0]['isEarlierSeasonSplit'])
