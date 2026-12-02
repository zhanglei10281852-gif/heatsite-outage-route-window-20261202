from heatsite.model import DomainError
from support import StationTests


class TelemetryTests(StationTests):
    def test_duplicate_device_packet_different_operation_does_not_retrigger(self):
        first = self.meter("s",1,3,100,ref="meter-original")
        duplicate = self.meter("s",1,3,100,now=4,ref="meter-retry")
        self.assertTrue(first["new"])
        self.assertFalse(duplicate["new"])
        self.assertEqual(duplicate["packet"]["id"],"meter-original")
        self.assertEqual(self.station.query("device",{"device":"m-east-s"})["observation"]["seq"],1)
        with self.assertRaises(DomainError) as problem:
            self.meter("s",1,3,102,now=5,ref="meter-conflict")
        self.assertEqual(problem.exception.code,"packet-conflict")
        self.assertEqual(self.station.query("station",{})["now"],4)

    def test_sequence_conflict_is_distinct_from_late_lower_insertion(self):
        self.meter("s",1,3,100)
        self.meter("s",4,6,125)
        self.meter("s",2,4,112,now=6)
        with self.assertRaises(DomainError) as problem:
            self.meter("s",5,5,119,now=6)
        self.assertEqual(problem.exception.code,"sequence-order")
        data = self.station.query("signals",{"device":"m-east-s","window":[3,7]})
        self.assertEqual([p["seq"] for p in data["segments"][0]["records"]],[1,2,4])

    def test_new_mount_and_boot_validate_report_roles(self):
        with self.assertRaises(DomainError) as error:
            self.meter("s",1,3,100,generation=2)
        self.assertEqual(error.exception.code,"generation")
        self.meter("s",1,3,100)
        with self.assertRaises(DomainError) as error:
            self.boot("m-east-s",4,boot=2,captured=3)
        self.assertEqual(error.exception.code,"boot-overlap")
        self.boot("m-east-s",4,boot=2)
        self.meter("s",1,6,5,boot=2)
        with self.assertRaises(DomainError) as error:
            self.meter("s",2,5,110,now=7)
        self.assertEqual(error.exception.code,"boot")
        self.assertEqual(self.station.query("device",{"device":"m-east-s"})["observation"]["data"]["counter"],5)

