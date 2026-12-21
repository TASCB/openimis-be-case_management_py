from django.core.cache import cache
from django.test import TestCase

from case_management import services
from case_management.models import PendingDataUpdate, PendingStatus, Severity, UpdateType
from case_management.tests.test_tmu_review_db import _give_rights, _user


class PendingVisibilityDbTest(TestCase):
    """Finding 4: field staff who cannot decide must not read the TMO's queue."""

    def setUp(self):
        from individual.models import Group
        from location.models import UserDistrict
        cache.clear()
        self.addCleanup(cache.clear)
        self.paaf, self.council, self.tmo = _user('tz_paaf'), _user('tz_council'), _user('tz_tmo')
        self.group = (Group.objects.filter(is_deleted=False, location__parent__parent__name='Monduli')
                      .select_related('location').first())
        if not all((self.paaf, self.council, self.tmo, self.group)):
            self.skipTest('needs tz_paaf, tz_council, tz_tmo and a Monduli household')
        _give_rights(self.council, 'PSSN Coordinator', [290501, 290203])
        _give_rights(self.tmo, 'TMO', [290501, 290502, 290504])
        UserDistrict.objects.get_or_create(user=self.council.i_user, location=self.group.location.parent.parent,
                                           validity_to=None, defaults={'audit_user_id': 1})
        PendingDataUpdate.objects.filter(group=self.group, status=PendingStatus.PENDING).update(
            status=PendingStatus.CANCELLED)
        cache.clear()
        result = services.MobileProposalService(self.paaf).propose(
            action='update_representative', target=self.group, group=self.group,
            payload={'group_individual_id': 'x'}, update_type=UpdateType.REPRESENTATIVE_CHANGE,
            severity=Severity.INFO, summary={'fields': ['role']})
        self.record = PendingDataUpdate.objects.get(id=result['data']['pending_id'])

    def visible_to(self, user):
        return PendingDataUpdate.get_queryset(PendingDataUpdate.objects.filter(pk=self.record.pk), user).exists()

    def test_a_coordinator_does_not_see_someone_elses_update(self):
        self.assertFalse(self.visible_to(self.council))

    def test_a_coordinator_sees_their_own_update(self):
        PendingDataUpdate.objects.filter(pk=self.record.pk).update(submitted_by=self.council)
        self.assertTrue(self.visible_to(self.council))

    def test_the_tmo_still_sees_the_queue(self):
        self.assertTrue(self.visible_to(self.tmo))
