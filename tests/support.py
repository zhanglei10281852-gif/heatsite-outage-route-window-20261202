from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from heatsite.model import DomainError
from heatsite.service import Station


CONFIGURATION = Path(__file__).resolve().parents[1] / "examples" / "site.json"


class StationTests(TestCase):
    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.path = Path(work.name) / "station.sqlite3"
        self.configuration = json.loads(CONFIGURATION.read_text(encoding="utf-8"))
        Station.install(self.path, self.configuration)
        self.station = Station(self.path)
        self.addCleanup(self.station.close)
        self.serial = 0
        self.bootstrap()

    def receive(self, kind, now, body, ref=None):
        self.serial += 1
        ref = ref or f"o-{self.serial}"
        return self.station.submit({"id": ref, "kind": kind, "now": now, "body": body})["result"]["value"]

    def failure(self, code, kind, now, body):
        with self.assertRaises(DomainError) as expected:
            self.receive(kind, now, body)
        self.assertEqual(expected.exception.code, code)

    def boot(self, device, now=0, boot=1, captured=None, generation=1, ref=None):
        return self.receive("boot",now,{"device":device,"generation":generation,"boot":boot,
                                       "captured":now if captured is None else captured},ref)

    def packet(self, device, seq, captured, values, *, now=None, boot=1, generation=1, kind="observation", ref=None):
        return self.receive("packet", captured if now is None else now,
                            {"device":device,"generation":generation,"boot":boot,"seq":seq,
                             "captured":captured,"kind":kind,"values":values},ref)

    def selector(self, district, seq, captured, position=None, settled=True, **options):
        values = {"position":position,"settled":settled}
        for key in ("command","result"):
            if key in options:
                values[key] = options.pop(key)
        return self.packet(f"sel-{district}", seq, captured, values, **options)

    def bootstrap(self):
        for device in self.configuration["devices"]:
            self.boot(device["id"], ref=f"boot-{device['id']}")
        self.plant("geo",1,1)
        self.plant("buffer",1,1)
        for district in ("east","west","north"):
            self.selector(district,1,1)

    def plant(self, source, seq, captured, capacity=None, temp=None, state="running", **options):
        probe = "probe-g" if source == "geo" else "probe-b"
        values = {"temperature": [750,760] if temp is None else temp,
                  "capacity": ([12,12] if source == "geo" else [9,9]) if capacity is None else capacity,
                  "state": state}
        return self.packet(probe,seq,captured,values,**options)

    @staticmethod
    def demand(zone, start, end, requested=6, minimum=2, temp=680):
        return {"district":zone,"window":[start,end],"requested":requested,"minimum":minimum,
                "temperature": temp}

    def reserve(self, key, zone="east", start=2, end=30, plant="geo", requested=6, minimum=2, now=2):
        return self.receive("reserve",now,{"booking":key,"plant":plant,
                            "demand":self.demand(zone,start,end,requested,minimum)})

    def begin(self, booking, key, now=2):
        return self.receive("transfer",now,{"booking":booking,"transfer":key})

    def meter(self, kind, seq, t, amount, district="east", **options):
        return self.packet(f"m-{district}-{kind}",seq,t,{"counter":amount},**options)

    def serve_east(self, end=30):
        self.reserve("east-a",end=end)
        transfer = self.begin("east-a","east-run")
        command = transfer["commands"][-1]["id"]
        self.selector("east",2,3,"geo",command=command,result="executed",ref="east-open")

    def meter_window(self, sent=45, received=40):
        self.selector("east",3,10,"geo",ref="east-t10")
        self.meter("s",1,10,100,ref="s10")
        self.meter("r",1,10,100,ref="r10")
        self.meter("s",4,20,100+sent,ref="s20")
        self.meter("r",4,20,100+received,ref="r20")
        self.receive("tick",22,{})
        self.span = {"booking":"east-a","window":[10,20]}

    def sign(self, key="first", tick=22, **options):
        return self.receive("sign",tick,{"receipt":key,**self.span,**options})

