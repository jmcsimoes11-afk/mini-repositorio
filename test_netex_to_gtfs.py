import datetime as dt
from pathlib import Path
import tempfile
import unittest
import zipfile

import gtfs_validator
import netex_to_gtfs

SAMPLE_NETEX_XML = """<?xml version="1.0" encoding="UTF-8"?>
<PublicationDelivery xmlns="http://www.netex.org.uk/netex">
  <dataObjects>
    <CompositeFrame>
      <frames>
        <ServiceCalendarFrame>
          <ServiceCalendar id="SC1">
            <dayTypes>
              <DayType id="DT1">
                <keyList><KeyValue><Key>gtfs:service_id</Key><Value>11</Value></KeyValue></keyList>
                <Name>11</Name>
              </DayType>
            </dayTypes>
            <operatingPeriods>
              <UicOperatingPeriod id="OP1">
                <FromDate>2026-11-18T00:00:00Z</FromDate>
                <ToDate>2026-11-22T23:59:59Z</ToDate>
                <ValidDayBits>11101</ValidDayBits>
              </UicOperatingPeriod>
            </operatingPeriods>
            <dayTypeAssignments>
              <DayTypeAssignment id="DTA1" order="1">
                <OperatingPeriodRef ref="OP1"/>
                <DayTypeRef ref="DT1"/>
                <isAvailable>true</isAvailable>
              </DayTypeAssignment>
            </dayTypeAssignments>
          </ServiceCalendar>
        </ServiceCalendarFrame>
        <ServiceFrame>
          <routes>
            <Route id="R1">
              <LineRef ref="L1"/>
              <DirectionType>inbound</DirectionType>
            </Route>
          </routes>
          <lines>
            <Line id="L1">
              <keyList><KeyValue><Key>gtfs:route_id</Key><Value>3624</Value></KeyValue></keyList>
              <Name>S1</Name>
              <ShortName>Azul</ShortName>
            </Line>
          </lines>
          <scheduledStopPoints>
            <ScheduledStopPoint id="SSP1">
              <keyList><KeyValue><Key>gtfs:stop_id</Key><Value>101</Value></KeyValue></keyList>
              <Name>Portagem</Name>
              <Location><Longitude>-8.429</Longitude><Latitude>40.207</Latitude></Location>
            </ScheduledStopPoint>
            <ScheduledStopPoint id="SSP2">
              <keyList><KeyValue><Key>gtfs:stop_id</Key><Value>102</Value></KeyValue></keyList>
              <Name>Lousã</Name>
              <Location><Longitude>-8.246</Longitude><Latitude>40.112</Latitude></Location>
            </ScheduledStopPoint>
          </scheduledStopPoints>
          <journeyPatterns>
            <ServiceJourneyPattern id="SJP1">
              <RouteRef ref="R1"/>
              <pointsInSequence>
                <StopPointInJourneyPattern id="SP1" order="1">
                  <ScheduledStopPointRef ref="SSP1"/>
                </StopPointInJourneyPattern>
                <StopPointInJourneyPattern id="SP2" order="2">
                  <ScheduledStopPointRef ref="SSP2"/>
                </StopPointInJourneyPattern>
              </pointsInSequence>
            </ServiceJourneyPattern>
          </journeyPatterns>
        </ServiceFrame>
        <TimetableFrame>
          <vehicleJourneys>
            <ServiceJourney id="SJ1">
              <keyList><KeyValue><Key>gtfs:trip_id</Key><Value>99</Value></KeyValue></keyList>
              <dayTypes><DayTypeRef ref="DT1"/></dayTypes>
              <ServiceJourneyPatternRef ref="SJP1"/>
              <passingTimes>
                <TimetabledPassingTime>
                  <StopPointInJourneyPatternRef ref="SP1"/>
                  <ArrivalTime>23:50:00</ArrivalTime>
                  <DepartureTime>23:50:00</DepartureTime>
                </TimetabledPassingTime>
                <TimetabledPassingTime>
                  <StopPointInJourneyPatternRef ref="SP2"/>
                  <ArrivalTime>00:25:00</ArrivalTime>
                  <ArrivalDayOffset>1</ArrivalDayOffset>
                  <DepartureTime>00:25:00</DepartureTime>
                  <DepartureDayOffset>1</DepartureDayOffset>
                </TimetabledPassingTime>
              </passingTimes>
            </ServiceJourney>
          </vehicleJourneys>
        </TimetableFrame>
      </frames>
    </CompositeFrame>
  </dataObjects>
</PublicationDelivery>
"""


class NetexToGtfsTest(unittest.TestCase):
    def test_converts_netex_zip_matching_android_converter(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            zip_path = root / "mm-netex.zip"
            with zipfile.ZipFile(zip_path, "w") as archive:
                archive.writestr("netex.xml", SAMPLE_NETEX_XML.encode("utf-8"))

            out_dir = root / "gtfs_out"
            netex_to_gtfs.convert_zip_to_gtfs(zip_path, out_dir)
            gtfs_validator.validate_structure("mm", out_dir)
            cov_start, cov_end, expired = gtfs_validator.evaluate_coverage(out_dir, dt.date(2026, 11, 20))
            self.assertEqual(cov_start, "20261118")
            self.assertEqual(cov_end, "20261122")
            self.assertFalse(expired)

            routes_lines = (out_dir / "routes.txt").read_text(encoding="utf-8").splitlines()
            self.assertEqual(routes_lines[1], "3624,S1,Azul,3")

            stop_times_lines = (out_dir / "stop_times.txt").read_text(encoding="utf-8").splitlines()
            self.assertEqual(stop_times_lines[1], "99,23:50:00,23:50:00,101,1")
            self.assertEqual(stop_times_lines[2], "99,24:25:00,24:25:00,102,2")

            cal_dates_lines = (out_dir / "calendar_dates.txt").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(cal_dates_lines), 5)
            self.assertIn("11,20261118,1", cal_dates_lines)
            self.assertIn("11,20261120,1", cal_dates_lines)
            self.assertIn("11,20261122,1", cal_dates_lines)
            self.assertNotIn("11,20261121,1", cal_dates_lines)


if __name__ == "__main__":
    unittest.main()
