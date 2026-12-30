"""오픈조 공통 데이터·운임 검증 회귀 테스트. 응답은 합성 단위 테스트 자료다."""
import tempfile
import unittest
from datetime import date
from pathlib import Path

import sabre_core as c


class OpenJawCoreTest(unittest.TestCase):
    def route(self, **changes):
        return c.normalize_route(dict(origin="ICN", destination="MFM", airline="KE",
                                      depFlight="KE2015", retFlight="KE2002", days="3",
                                      returnOrigin="HKG", **changes))

    def test_identity_and_csv(self):
        route = self.route()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "routes.csv"
            c.export_routes_csv(path, [route])
            self.assertEqual(c.import_routes_csv(path), [route])
        self.assertEqual(c.route_group(route), "ICN-MFM@HKG")
        self.assertEqual(c.route_group({**route, "routeGroup": "ICN-MFM@HKG"}), "ICN-MFM@HKG")
        self.assertIn("MFM IN, HKG OUT", c.basis_text(route, 3))
        self.assertNotEqual(c.output_path(route, 3, date(2027, 1, 1)),
                            c.output_path({**route, "returnOrigin": ""}, 3, date(2027, 1, 1)))

    def test_invalid_return(self):
        for airport in ("HK", "HKG§I", "ICN", "123"):
            with self.assertRaises(ValueError):
                c.normalize_route(dict(origin="ICN", destination="MFM", airline="KE",
                                       depFlight="KE2015", retFlight="KE2002", days="3", returnOrigin=airport))

    def quote(self, text, **changes):
        kwargs = dict(return_origin="HKG", pax=1)
        kwargs.update(changes)
        return c.parse_wpncb(text, "KE", "ICN", "MFM", 2015, 2002, "02JAN", "05JAN", **kwargs)

    def test_segments(self):
        text = "FARE KRW 300000\nTOTAL KRW 500000\n1 KE 2015Y 02JAN ICNMFM SS1\n2 KE 2002Y 05JAN HKGICN SS1"
        self.assertEqual(self.quote(text), 300000)
        self.assertEqual(self.quote(text, fare_only=False), 500000)
        for bad in (text.replace("HKGICN", "MFMICN"), text.replace("2002Y", "2004Y"),
                    text.replace("05JAN", "06JAN"), text.replace("SS1", "SS2")):
            self.assertEqual(self.quote(bad), c.ERR)

    def test_sell_airport_pair(self):
        self.assertEqual(c.sell_state("2 KE 2002Y 05JAN MFMICN SS1", "KE", 2002, "05JAN",
                                      airport_pair="HKGICN"), "error")
        self.assertEqual(c.sell_state("2 KE 2002Y 05JAN HKGICN SS1", "KE", 2002, "05JAN",
                                      airport_pair="HKGICN"), "ok")

    def test_collapsed(self):
        text = "FARE KRW 300000\nMFM KE Y 02JAN FARE\nSEL KE Y 05JAN FARE\nSEL KE MFM100.00//HKG KE SEL100.00NUC200.00END"
        self.assertEqual(self.quote(text), 300000)
        self.assertEqual(self.quote(text.replace("//HKG", "//NRT")), c.ERR)
        self.assertEqual(self.quote(text.replace("//HKG KE", "KE")), c.ERR)

    def test_booking_plan(self):
        plan = c.build_lowest_booking_plan([dict(route=self.route(), fare=300000,
            dep=date(2027, 1, 2), arr=date(2027, 1, 5), detail=dict(
            total=500000, depClass="Y", retClass="M"))])
        self.assertEqual(plan["returnOrigin"], "HKG")
        self.assertEqual(plan["routeGroup"], "ICN-MFM@HKG")


if __name__ == "__main__":
    unittest.main()
