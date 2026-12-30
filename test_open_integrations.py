"""오픈조 CLI·예약 편성·공유 데이터 오프라인 검증."""
import unittest
import sabre_core as c
import sabre_cli as cli
import sabre_schedule as schedule
import sabre_room as room


class OpenJawIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.roundtrip = c.normalize_route(dict(origin="ICN", destination="MFM", airline="KE",
            depFlight="KE2015", retFlight="KE2002", days="3"))
        self.openjaw = {**self.roundtrip, "returnOrigin": "HKG"}

    def test_cli_selection_separates_airports(self):
        routes = [self.roundtrip, self.openjaw]
        self.assertEqual(cli.select_jobs(routes, groups=["ICN-MFM@HKG"]), [(self.openjaw, 3)])
        self.assertEqual(cli.select_jobs(routes, groups=["ICN-MFM"]), [(self.roundtrip, 3)])

    def test_schedule_groups(self):
        grouped = schedule.scheduled_groups([self.roundtrip, self.openjaw], {})
        self.assertEqual(set(grouped), {"ICN-MFM", "ICN-MFM@HKG"})

    def test_shared_routes_keep_airport(self):
        self.assertEqual(room._canon_route(self.openjaw)["returnOrigin"], "HKG")
        self.assertNotEqual(room._route_base_pair_key(self.roundtrip), room._route_base_pair_key(self.openjaw))
        self.assertEqual(room._canon_route({**self.roundtrip, "returnOrigin": "MFM"}), self.roundtrip)
        self.assertIn(("returnOrigin", "귀국 출발지"), room.FIELD_LABELS_KO)


if __name__ == "__main__":
    unittest.main()
