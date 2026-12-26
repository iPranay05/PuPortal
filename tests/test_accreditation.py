import asyncio
import unittest
from datetime import date
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from fastapi import HTTPException
from fastapi.testclient import TestClient

from api.index import app
from backend.access import MEMBER, REVIEWER, grants_for
from backend.auth import Staff, digest_token, hash_password, verify_password
from backend.db import TYPES
from backend.fields import LinkRecord, count_resource_persons, public_details, safe_proof, validate_details
from backend.records import link_record, list_resource_persons, read_record
from backend.reports import analyze_internships, csv_cell


def grant(name='Department Coordinator', level='Department', **claims):
    return {'name': name, 'level': level, 'school_id': 1, 'department_id': 2,
            'valid_to': date.today(), 'permissions': {'3': {'can_view': True, 'can_edit_any': True,
                                                          'can_export': True, 'can_verify': True,
                                                          'can_see_restricted': True}},
            'role_verify': True, 'role_export': True, 'role_restricted': False, **claims}


class ScopeTests(unittest.TestCase):
    def setUp(self):
        self.record = {'type_id': 3, 'school_id': 1, 'department_id': 2, 'added_by': 9, 'status': 'Draft'}

    def allows(self, grant_, permission, record=None, assigned=False):
        return bool(list(grants_for([grant_], record or self.record, 9, permission, assigned)))

    def test_department_scope_requires_school_and_department(self):
        self.assertTrue(self.allows(grant(), 'edit'))
        self.assertFalse(self.allows(grant(department_id=5), 'edit'))
        self.assertFalse(self.allows(grant(school_id=2), 'edit'))
        self.assertFalse(self.allows(grant(permissions={}), 'can_view'))

    def test_owned_records_require_creator_and_scope(self):
        role = grant('Faculty','Own Records')
        self.assertTrue(self.allows(role,'can_view'))
        self.assertFalse(self.allows(role,'can_view',self.record | {'added_by': 20}))
        self.assertFalse(self.allows(role,'can_view',self.record | {'department_id': 20}))

    def test_iqac_member_must_be_assigned_and_cannot_export(self):
        role = grant(MEMBER,'Institute')
        self.assertFalse(self.allows(role,'can_verify'))
        self.assertTrue(self.allows(role,'can_verify',assigned=True))
        self.assertFalse(self.allows(role,'can_export',assigned=True))

    def test_temporary_reviewer_sees_only_verified_records(self):
        role = grant(REVIEWER,'Institute')
        self.assertFalse(self.allows(role,'can_view'))
        verified = self.record | {'status':'Verified'}
        self.assertTrue(self.allows(role,'can_export',verified))
        self.assertFalse(self.allows(role,'edit',verified))
        self.assertFalse(self.allows(grant(REVIEWER,'Institute',valid_to=None),'can_view',verified))

    def test_restricted_requires_role_and_type_flags(self):
        self.assertFalse(self.allows(grant(),'can_see_restricted'))
        self.assertTrue(self.allows(grant(role_restricted=True),'can_see_restricted'))
        self.assertFalse(self.allows(grant(role_restricted=True,permissions={'3':{'can_view':True}}),'can_see_restricted'))


class ValidationTests(unittest.TestCase):
    def assert_rejected(self, status, operation, *args, **kwargs):
        with self.assertRaises(HTTPException) as result:
            operation(*args, **kwargs)
        self.assertEqual(result.exception.status_code,status)

    def test_catalog_has_25_types_and_all_fields_map_to_columns(self):
        self.assertEqual(sorted(TYPES),list(range(1,26)))
        self.assertTrue(all(len(t['columns'])==len(t['fields']) for t in TYPES.values()))
        self.assertEqual(len({t['table'] for t in TYPES.values()}),25)

    def test_pdf_specific_validation(self):
        self.assert_rejected(422,validate_details,4,{},creating=True)
        self.assert_rejected(422,validate_details,14,{'grant_year':2026})
        self.assert_rejected(422,validate_details,21,{'description':'word '*101})
        self.assert_rejected(422,validate_details,17,{'average_rating':'4.25'})
        self.assert_rejected(422,validate_details,17,{'linked_club':'GDSC'})
        self.assert_rejected(422,validate_details,17,{'scheme_or_programme_name':'NSS'})
        self.assert_rejected(422,validate_details,17,{'number_of_resource_persons':3})
        self.assert_rejected(422,validate_details,17,{'themes':['Research Methodology']})
        self.assertEqual(validate_details(17,{'themes':['IPR','Cultural']}),{'themes':['IPR','Cultural']})
        self.assertEqual(validate_details(17,{'feedback_collected':False}),{'feedback_collected':False})
        self.assertEqual(validate_details(19,{'available':'NA'}),{'available':'NA'})

    def test_clubs_and_resource_persons_derivation(self):
        self.assert_rejected(422,validate_details,7,{'club_type':'NSS'})
        self.assert_rejected(422,validate_details,7,{'themes':['Research Methodology']})
        self.assert_rejected(422,validate_details,7,{'themes':['IPR']})
        valid_club = validate_details(7,{
            'club_name':'Tech Club',
            'club_type':'Technical',
            'student_leader':'Asha Rao',
            'social_relevance_activity_and_coordination':'Village Digital Drive with NSS',
            'themes':['Technical','Social'],
            'outreach_extension_activities':[{'title':'School Camp','type':'Outreach'}],
            'sponsored_events':[{'company_name':'Acme','amount':25000}],
        })
        self.assertEqual(valid_club['club_type'],'Technical')
        self.assertEqual(valid_club['themes'],['Technical','Social'])
        total = count_resource_persons(
            {'speakers_performers':[{'name':'Dr. A'},{'name':'Ms. B'}],'coordinator_convener':'Dr. C'},
            club_organisers=['Dr. C','Student D'],
            interaction_speakers=['Dr. A','Prof. E'],
        )
        self.assertEqual(total,5)

    def test_section_03_04_10_fields_and_options(self):
        # Section 03 Internships: Country, State, and updated Type of Internship options
        validated_intern = validate_details(3, {
            'student_name': 'Riya Kulkarni',
            'admission_no': 'PU2022COMP0084',
            'company_type': 'MNC',
            'role_project_title': 'Cloud Intern',
            'skills_or_domain': 'Cloud',
            'type_of_internship': 'International',
            'credit_based': True,
            'credits': '4.00',
            'start_date': '2025-05-01',
            'end_date': '2025-10-31',
            'duration': '6.00',
            'mode': 'Remote',
            'stipend': '25000.00',
            'country': 'Germany',
            'state': 'Bavaria',
        })
        self.assertEqual(validated_intern['country'], 'Germany')
        self.assertEqual(validated_intern['state'], 'Bavaria')
        self.assertEqual(validated_intern['type_of_internship'], 'International')
        self.assert_rejected(422, validate_details, 3, {'type_of_internship': 'Corporate'})

        # Section 04 VAC: updated Type, single Dept/School field, Provider Type, POC
        validated_vac = validate_details(4, {
            'course_name': 'Applied AI',
            'course_code': 'VAC-101',
            'type': 'Technical',
            'department_school_offering_the_vac': 'Computer Engineering / School of Engineering',
            'provider': 'Spoken Tutorial IIT Bombay',
            'provider_type': 'Spoken Tutorial',
            'poc': 'Dr. Arvind Gokhale',
            'target_year_of_students': 'TY',
            'duration': '30.00',
        }, creating=True)
        self.assertEqual(validated_vac['type'], 'Technical')
        self.assertEqual(validated_vac['poc'], 'Dr. Arvind Gokhale')
        self.assert_rejected(422, validate_details, 4, {'provider_type': 'Industry', 'duration': '30'}, creating=True)
        self.assert_rejected(422, validate_details, 4, {'course_type': 'Value-Added', 'duration': '30'}, creating=True)

        # Section 10 Outside World Interactions: Details of Interaction, Location / Place, removed fields
        validated_ow = validate_details(10, {
            'faculty_name': 'Dr. Arvind Gokhale',
            'interaction_type': 'Resource Person',
            'organisation_type': 'Industry',
            'location_place': 'Mumbai, Maharashtra',
            'details_of_interaction': 'Delivered invited keynote session.',
        })
        self.assertEqual(validated_ow['location_place'], 'Mumbai, Maharashtra')
        self.assertEqual(validated_ow['details_of_interaction'], 'Delivered invited keynote session.')
        for removed in ('position_role', 'membership_no_and_grade', 'place', 'description'):
            self.assert_rejected(422, validate_details, 10, {removed: 'value'})
        self.assert_rejected(422, validate_details, 10, {'interaction_type': 'Membership'})
        self.assert_rejected(422, validate_details, 10, {'organisation_type': 'Professional Body'})

    def test_internship_analysis(self):
        rows = [
            {'record_id': '1', 'admission_no': 'A1', 'stipend': 15000, 'type_of_internship': 'National', 'country': 'India', 'skills_or_domain': 'AI', 'mode': 'Onsite', 'duration': 6},
            {'record_id': '2', 'admission_no': 'A2', 'stipend': 0, 'type_of_internship': 'International', 'country': 'USA', 'skills_or_domain': 'AI', 'mode': 'Remote', 'duration': 3},
            {'record_id': '3', 'admission_no': 'A3', 'stipend': None, 'type_of_internship': 'Research', 'country': 'India', 'skills_or_domain': 'Cloud', 'mode': 'Hybrid', 'start_date': date(2025, 1, 1), 'end_date': date(2025, 3, 2)},
        ]
        result = analyze_internships(rows)
        self.assertEqual(result['paid_unpaid'], {'Paid': 1, 'Unpaid': 2})
        self.assertEqual(result['national_international'], {'National': 2, 'International': 1, 'Unspecified': 0})
        self.assertEqual(result['max_students_per_domain'], {'count': 2, 'domains': ['AI']})
        self.assertEqual(result['mode_breakdown'], {'Hybrid': 1, 'Onsite': 1, 'Remote': 1})
        self.assertEqual(result['duration']['count'], 3)
        self.assertEqual(result['duration']['min_months'], 2.0)
        self.assertEqual(result['duration']['max_months'], 6.0)

    def test_restricted_values_are_denied_or_redacted(self):
        secret = {'company_contact_person':'Private information'}
        self.assert_rejected(403,validate_details,3,secret)
        self.assertNotIn('company_contact_person',public_details(3,secret))
        self.assertEqual(public_details(3,secret,True)['company_contact_person'],'Private information')

    def test_proof_and_csv_validation(self):
        self.assertEqual(safe_proof('https://example.com/evidence.pdf'),'https://example.com/evidence.pdf')
        self.assert_rejected(422,safe_proof,'javascript:alert(1)')
        self.assert_rejected(422,safe_proof,'https://user:secret@example.com')
        self.assertEqual(csv_cell(' =1+1'),"' =1+1")
        self.assertEqual(csv_cell('Faculty workshop'),'Faculty workshop')

    def test_password_storage_is_salted_and_tokens_are_hashed(self):
        password = 'example-password-only-for-test'
        stored = hash_password(password)
        self.assertNotIn(password,stored)
        self.assertNotEqual(stored,hash_password(password))
        self.assertTrue(verify_password(password,stored))
        self.assertFalse(verify_password('wrong',stored))
        self.assertFalse(verify_password(password,None))
        self.assertEqual(len(digest_token('example')),64)


class WithoutDatabaseTests(unittest.TestCase):
    @patch('backend.db.os.getenv',return_value=None)
    def test_reference_is_available_and_mutations_fail_closed(self,mock_env):
        with TestClient(app) as client:
            self.assertEqual(client.get('/api/status').json(),{'status':'not_configured'})
            self.assertEqual(len(client.get('/api/catalog').json()),25)
            self.assertIn('CREATE TABLE staff_sessions',client.get('/api/schema').text)
            self.assertEqual(client.get('/api/docs').status_code,200)
            self.assertEqual(client.get('/api/records').status_code,503)
            result = client.post('/api/auth/login',json={'email':'staff@example.com','password':'not-a-real-password'})
            self.assertEqual(result.status_code,503)
            self.assertEqual(result.headers['cache-control'],'no-store')

    def test_reports_auth_and_workflow_are_in_the_openapi_contract(self):
        schema = app.openapi()
        self.assertIn('HTTPBearer',schema['components']['securitySchemes'])
        for path in ('/api/auth/login','/api/records/{record_id}/verify','/api/admin/assignments','/api/audit','/api/reports/export','/api/reports/internships/analysis','/api/records/resource-persons'):
            self.assertIn(path,schema['paths'])

    def test_section_10_feeds_section_17_resource_persons(self):
        event_id = uuid4()
        rp_id = uuid4()
        g = grant(role_id=7, permissions={
            '10': {'can_view': True, 'can_edit_any': True},
            '17': {'can_view': True, 'can_edit_any': True},
        })
        staff = Staff(9, 'Coordinator', 'coord@example.com', 1, 2, False, 't', 's', [g])
        event_row = {'id': event_id, 'type_id': 17, 'academic_year_id': 1, 'school_id': 1, 'department_id': 2,
                     'programme_id': None, 'proof': None, 'remarks': None, 'status': 'Draft',
                     'added_by': 9, 'added_on': date.today(), 'edited_by': 9, 'edited_on': date.today(), 'assigned': False}
        rp_row = event_row | {'id': rp_id, 'type_id': 10}

        class FakeConn:
            def __init__(self):
                self.synced_count = None

            def transaction(self, **kwargs):
                class Tx:
                    async def __aenter__(self_tx): return self
                    async def __aexit__(self_tx, *args): return False
                return Tx()

            async def fetchrow(self, query, *args):
                if 'FROM records r WHERE r.id=$1' in query:
                    return event_row if args[0] == event_id else rp_row
                if 'FROM "events"' in query or 'FROM events' in query:
                    return {'record_id': event_id, 'number_of_resource_persons': self.synced_count}
                return None

            async def fetchval(self, query, *args):
                if 'INSERT INTO record_links' in query:
                    return rp_id
                return None

            async def fetch(self, query, *args):
                if 'JOIN faculty_interactions fi' in query:
                    return [{'id': rp_id, 'academic_year_id': 1, 'status': 'Verified',
                             'faculty_name': 'Dr. Arvind Gokhale', 'title': 'AI Talk', 'organisation': 'IEEE'}]
                if 'FROM faculty_interactions fi' in query:
                    return [{'faculty_name': 'Dr. Arvind Gokhale'}, {'faculty_name': 'Prof. Sneha Rao'}]
                return []

            async def execute(self, query, *args):
                if 'UPDATE events SET number_of_resource_persons' in query:
                    self.synced_count = args[1]

        conn = FakeConn()
        req = type('Req', (), {'client': None, 'headers': {}})()

        res = asyncio.run(list_resource_persons(None, staff, conn))
        self.assertEqual(res['count'], 1)

        asyncio.run(link_record(event_id, LinkRecord(target_id=rp_id, relationship='Resource Person'), req, staff, conn))
        self.assertEqual(conn.synced_count, 2)

        event_detail = asyncio.run(read_record(event_id, req, staff, conn))
        self.assertEqual(event_detail['details']['number_of_resource_persons'], 2)


if __name__ == '__main__':
    unittest.main()
