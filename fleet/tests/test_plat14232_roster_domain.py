"""PLAT-14232: roster team lookup must not depend on the roster domain.

Seats rostered as ``{uname}@agents.shizuha.io`` missed the old
``{uname}@shizuha.com``-only lookup, resolved to no teams, and were minted
read-scoped Origin tokens despite a write grant. The lookup now matches the
local-part on both domains.
"""
from django.test import SimpleTestCase

from fleet.provisioner import _roster_teams_for_username


class RosterDomainLookupTests(SimpleTestCase):
    def test_agents_domain_roster_resolves(self):
        roster = {'mio@agents.shizuha.io': {'org:1:agents-writers'}}
        self.assertEqual(
            _roster_teams_for_username(roster, 'mio'),
            {'org:1:agents-writers'},
        )

    def test_platform_domain_roster_still_resolves(self):
        roster = {'jun@shizuha.com': {'org:1:engineering'}}
        self.assertEqual(
            _roster_teams_for_username(roster, 'jun'),
            {'org:1:engineering'},
        )

    def test_both_domains_union(self):
        roster = {
            'hiro@shizuha.com': {'org:1:engineering'},
            'hiro@agents.shizuha.io': {'org:1:agents-writers'},
        }
        self.assertEqual(
            _roster_teams_for_username(roster, 'hiro'),
            {'org:1:engineering', 'org:1:agents-writers'},
        )

    def test_unknown_seat_and_empty_username_match_nothing(self):
        roster = {'mio@agents.shizuha.io': {'org:1:agents-writers'}}
        self.assertEqual(_roster_teams_for_username(roster, 'nobody'), set())
        self.assertEqual(_roster_teams_for_username(roster, ''), set())
