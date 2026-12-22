from datetime import datetime, timedelta, timezone
import unittest

from scripts import policy

LEGACY = '7a4e8f142a06b9796cf9f5180f28ba83dec7abbd'
NEXT = '0123456789abcdef0123456789abcdef01234567'
NOW = datetime(2026, 12, 21, 12, tzinfo=timezone.utc)


def config(target=LEGACY, version='legacy', accepted=()):
    return {'target': {'sha': target, 'version': version}, 'accepted': list(accepted)}


class Policy(unittest.TestCase):
    def test_initial_legacy(self):
        pins = policy.load(config())
        self.assertEqual(pins.target, policy.Pin(LEGACY, 'legacy'))
        self.assertEqual(pins.accepted, ())
        self.assertEqual(policy.classify(pins, LEGACY, NOW).status, 'target')
        self.assertEqual(policy.load({'target': {'sha': LEGACY, 'version': 'legacy'}}), pins)

    def test_invalid(self):
        until = '2027-01-31T00:00:00Z'
        cases = [None, [], {}, {'target': None}, {'accepted': []},
                 config(LEGACY.upper()), config(LEGACY[:12]), config(version=''), config(version='a b'),
                 {'target': {'sha': LEGACY, 'version': 'legacy', 'until': until}},
                 {**config(), 'extra': 1}, {**config(), 'accepted': {}},
                 config(accepted=[{'sha': NEXT, 'version': '1.0.0'}]),
                 config(accepted=[{'sha': LEGACY, 'version': '1.0.0', 'until': until}]),
                 config(accepted=[{'sha': NEXT, 'version': 'legacy', 'until': until}])]
        cases += [config(accepted=[{'sha': NEXT, 'version': '1.0.0', 'until': bad}])
                  for bad in ['2027-01-31', '2027-01-31T00:00:00', '2027-01-31T00:00:00-03:00', 20270131,
                              '2027-02-30T00:00:00Z']]
        for raw in cases:
            with self.subTest(raw=raw), self.assertRaises(policy.PolicyError):
                policy.load(raw)
        with self.assertRaisesRegex(policy.PolicyError, 'fleet.workflow ausente'):
            policy.from_fleet({'projects': {}})

    def test_transition(self):
        until = (NOW + timedelta(days=30)).isoformat().replace('+00:00', 'Z')
        pins = policy.load(config(NEXT, '1.0.0', [{'sha': LEGACY, 'version': 'legacy', 'until': until}]))
        self.assertEqual(policy.classify(pins, NEXT, NOW).status, 'target')
        accepted = policy.classify(pins, LEGACY, NOW)
        self.assertEqual((accepted.status, accepted.code, accepted.severity), ('accepted', 'PIN_ACCEPTED', 'warning'))
        expired = policy.classify(pins, LEGACY, NOW + timedelta(days=30))
        self.assertEqual((expired.status, expired.code, expired.severity), ('expired', 'PIN_EXPIRED', 'failure'))
        tampered = LEGACY[:-1] + 'e'
        self.assertEqual(policy.classify(pins, tampered, NOW).code, 'PIN_UNKNOWN')
        self.assertEqual(policy.classify(pins, 'main', NOW).code, 'PIN_UNKNOWN')
        summary = pins.summary(NOW)
        self.assertEqual(summary['accepted'][0], {'sha': LEGACY, 'version': 'legacy', 'until': until,
                                                  'expired': False})
        with self.assertRaises(ValueError):
            policy.classify(pins, LEGACY, datetime(2026, 12, 21))

    def test_check_refs(self):
        until = '2027-01-31T00:00:00Z'
        pins = policy.load(config(NEXT, '1.0.0', [{'sha': LEGACY, 'version': 'legacy', 'until': until}]))
        self.assertEqual(policy.check_refs(pins, {'validate': NEXT, 'cli': NEXT}, NOW), [])
        found = policy.check_refs(pins, {'validate': LEGACY, 'cli': LEGACY}, NOW)
        self.assertEqual([f['code'] for f in found], ['PIN_ACCEPTED', 'PIN_ACCEPTED'])
        self.assertIn('atualização disponível para 1.0.0', found[0]['reason'])
        found = policy.check_refs(pins, {'validate': NEXT, 'cli': LEGACY}, NOW)
        self.assertEqual([f['code'] for f in found], ['PIN_ACCEPTED', 'PIN_DIVERGENT'])
        found = policy.check_refs(pins, {'validate': 'a' * 40}, NOW)
        self.assertEqual(found[0]['reason'], 'validate usa referência divergente ' + 'a' * 40)
        self.assertEqual(found[0]['severity'], 'failure')
