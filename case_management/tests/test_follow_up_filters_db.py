from django.core.cache import cache
from django.test import RequestFactory, TestCase
from graphene.test import Client

from case_management.models import OPEN_FOLLOW_UP_STATUSES, FollowUpRemark
from case_management.tests.test_tmu_review_db import _user


class OpenFollowUpsFilterDbTest(TestCase):
    """The dashboard's Open follow-ups figure opens the list with openOnly."""

    def test_open_only_lists_exactly_the_open_follow_ups(self):
        from openIMIS.schema import schema
        cache.clear()
        self.addCleanup(cache.clear)
        user = _user('Admin')
        remarks = FollowUpRemark.objects.filter(is_deleted=False)
        if not user or remarks.count() < 2:
            self.skipTest('needs the Admin user and two follow-ups')
        remarks.filter(id=remarks.first().id).update(status='RESOLVED')
        request = RequestFactory().post('/api/graphql')
        request.user = user
        result = Client(schema).execute(
            '{ caseFollowUpRemark(openOnly: true) { totalCount edges { node { status } } } }', context_value=request)
        self.assertIsNone(result.get('errors'), result.get('errors'))
        data = result['data']['caseFollowUpRemark']
        self.assertEqual(data['totalCount'], FollowUpRemark.objects.filter(
            is_deleted=False, status__in=OPEN_FOLLOW_UP_STATUSES).count())
        self.assertTrue({e['node']['status'] for e in data['edges']} <= set(OPEN_FOLLOW_UP_STATUSES))
