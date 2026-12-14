import unittest
from crown_feed import parse
from pending_status import blocker
from rules_v1_frozen import evaluate_four_rules_v1

class TestPending(unittest.TestCase):
    def test_priority(self):
        for p,o,kind in [(None,.7,'P'),(.56,.7,'CROWN'),(.5,None,'O'),(.5,.49,'PIN'),(.5,.68,'CROWN'),(.5,.65,'CROWN')]:
            d=evaluate_four_rules_v1(p,o,'主队',None,None,None)
            self.assertEqual(d.status,'待核')
            self.assertEqual(blocker(d.reason)[0],kind)
    def test_initial(self):
        local=[dict(fixture_id=2,home_team='A',away_team='B',kickoff_ts=2000)]
        schedule=[dict(matchId=123,status=0,homeName='A',awayName='B',matchTime=2000)]
        h='123,3,0.75,0.93,0.89,1,0.84,1.00,false,true,980,false,1'
        t='123,3,2.75,0.92,0.91,3,0.82,1.04,980,false,1'
        def check(ah=h,ou=t,ts=1000,s=schedule):
            return list(parse(local,s,dict(handicap=[ah],overUnder=[ou]),ts,5))
        self.assertEqual(check()[0][4:6],(-.75,2.75))
        self.assertFalse(check(ts=1700))
        self.assertFalse(check(s=schedule*2))
        self.assertFalse(check(s=[dict(schedule[0],status=1)]))
        self.assertFalse(check(s=[dict(schedule[0],matchTime=2001)]))
        self.assertFalse(check(h.replace(',3,',',8,'),t.replace(',3,',',8,')))
        self.assertIsNone(check(ou=t.replace('0.92',''))[0][5])
        self.assertIsNone(check(ah=h.replace('980','1001'))[0][4])
if __name__=='__main__':
    unittest.main()
