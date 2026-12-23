"""The MCP endpoint: token authentication, the JSON-RPC protocol, and every tool's scoping to its user."""

import json
from datetime import date, timedelta
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from lab_tests.models import LabTestType
from medical_reports.models import MedicalReport, TestResult
from prescriptions.models import Medication, Prescription
from symptoms.models import Symptom

from .models import McpAccessToken
from .tools import TOOLS

User = get_user_model()


class McpTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('populate_lab_tests', stdout=StringIO())

    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(
            username='patient', password='testpass123', first_name='Asha', date_of_birth=date(1980, 1, 1),
            gender='F', health_summary='Hypothyroid since 2015.',
        )
        self.token, self.key = McpAccessToken.issue(self.user, 'Claude')
        self.may = self._report('May panel', date(2026, 5, 1))
        self.june = self._report('June panel', date(2026, 6, 1))
        self.hb_may = self._result(self.may, 'Hemoglobin (Hb)', '13.2', 'hemoglobin', unit='g/dL', status='NORMAL',
                                   reference_range='12 - 15')
        self.hb_june = self._result(self.june, 'Hemoglobin', '11.1', 'hemoglobin', unit='g/dL', status='LOW',
                                    reference_range='12 - 15')
        self.mystery = self._result(self.june, 'Mystery Marker', '4.0', unit='ng/mL')

        self.other = User.objects.create_user(username='someone', password='testpass123')
        self.other_report = self._report('Not yours', date(2026, 6, 2), user=self.other)
        self.other_result = self._result(self.other_report, 'Hemoglobin', '9.0', 'hemoglobin', status='LOW')

    def _report(self, title, report_date, user=None):
        return MedicalReport.objects.create(
            user=user or self.user, title=title, report_date=report_date,
            file=f'medical_reports/{title}.pdf', status='COMPLETED',
            parsed_data={'text': f'{title}\nPatient Name: Asha\nHemoglobin 13.2 g/dL'},
        )

    def _result(self, report, test_name, value, type_name=None, **fields):
        test_type = LabTestType.objects.get(name=type_name) if type_name else None
        return TestResult.objects.create(report=report, test_name=test_name, value=value, test_type=test_type,
                                         **fields)

    def rpc(self, method, params=None, *, key=None, message_id=1, **headers):
        message = {'jsonrpc': '2.0', 'id': message_id, 'method': method}
        if params is not None:
            message['params'] = params
        return self.client.post(
            '/mcp', data=json.dumps(message), content_type='application/json',
            HTTP_AUTHORIZATION=f'Bearer {key or self.key}', **headers,
        )

    def call(self, name, arguments=None, **kwargs):
        response = self.rpc('tools/call', {'name': name, 'arguments': arguments or {}}, **kwargs)
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertNotIn('error', body, body)
        return body['result']

    def data(self, name, arguments=None, **kwargs):
        result = self.call(name, arguments, **kwargs)
        self.assertFalse(result['isError'], result)
        self.assertEqual(json.loads(result['content'][0]['text']), result['structuredContent'])
        return result['structuredContent']


class TransportTests(McpTestCase):
    def test_initialize_negotiates_the_version_and_offers_tools(self):
        body = self.rpc('initialize', {'protocolVersion': '2025-03-26', 'capabilities': {},
                                       'clientInfo': {'name': 'test', 'version': '1'}}).json()
        self.assertEqual(body['result']['protocolVersion'], '2025-03-26')
        self.assertIn('tools', body['result']['capabilities'])
        self.assertEqual(body['result']['serverInfo']['name'], 'diagnoseit')

        body = self.rpc('initialize', {'protocolVersion': '1999-01-01'}).json()
        self.assertEqual(body['result']['protocolVersion'], '2025-06-18')

    def test_notifications_get_202_and_no_body(self):
        response = self.client.post(
            '/mcp', data=json.dumps({'jsonrpc': '2.0', 'method': 'notifications/initialized'}),
            content_type='application/json', HTTP_AUTHORIZATION=f'Bearer {self.key}',
        )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.content, b'')

    def test_get_and_trailing_slash(self):
        self.assertEqual(self.client.get('/mcp', HTTP_AUTHORIZATION=f'Bearer {self.key}').status_code, 405)
        response = self.client.post('/mcp/', data=json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}),
                                    content_type='application/json', HTTP_AUTHORIZATION=f'Bearer {self.key}')
        self.assertEqual(response.json(), {'jsonrpc': '2.0', 'id': 1, 'result': {}})

    def test_batches_parse_errors_and_unknown_methods(self):
        batch = [{'jsonrpc': '2.0', 'id': 1, 'method': 'ping'},
                 {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
                 {'jsonrpc': '2.0', 'id': 2, 'method': 'resources/list'}]
        response = self.client.post('/mcp', data=json.dumps(batch), content_type='application/json',
                                    HTTP_AUTHORIZATION=f'Bearer {self.key}')
        replies = response.json()
        self.assertEqual([reply['id'] for reply in replies], [1, 2])
        self.assertEqual(replies[1]['error']['code'], -32601)

        response = self.client.post('/mcp', data='{not json', content_type='application/json',
                                    HTTP_AUTHORIZATION=f'Bearer {self.key}')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['error']['code'], -32700)

    def test_unsupported_protocol_version_header_is_refused(self):
        response = self.rpc('ping', HTTP_MCP_PROTOCOL_VERSION='1999-01-01')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.rpc('ping', HTTP_MCP_PROTOCOL_VERSION='2025-06-18').status_code, 200)

    def test_other_sites_origins_are_refused(self):
        self.assertEqual(self.rpc('ping', HTTP_ORIGIN='https://evil.example').status_code, 403)
        self.assertEqual(self.rpc('ping', HTTP_ORIGIN='http://localhost:3000').status_code, 200)
        with override_settings(MCP_ALLOWED_ORIGINS=['https://inspector.example']):
            self.assertEqual(self.rpc('ping', HTTP_ORIGIN='https://inspector.example').status_code, 200)

    @override_settings(MCP_RATE_LIMIT='2/m')
    def test_requests_are_rate_limited_per_token(self):
        self.assertEqual(self.rpc('ping').status_code, 200)
        self.assertEqual(self.rpc('ping').status_code, 200)
        self.assertEqual(self.rpc('ping').status_code, 429)


class AuthenticationTests(McpTestCase):
    def test_missing_wrong_or_login_tokens_are_refused(self):
        login_token = Token.objects.create(user=self.user).key
        for key in ('', 'dit_mcp_wrong', login_token):
            response = self.client.post('/mcp', data='{}', content_type='application/json',
                                        HTTP_AUTHORIZATION=f'Bearer {key}')
            self.assertEqual(response.status_code, 401)
            self.assertIn('Bearer', response['WWW-Authenticate'])

    def test_expired_revoked_and_inactive_tokens_are_refused(self):
        McpAccessToken.objects.filter(pk=self.token.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.rpc('ping').status_code, 401)

        token, key = McpAccessToken.issue(self.user, 'Other', expires_in_days=30)
        self.assertEqual(self.rpc('ping', key=key).status_code, 200)
        self.user.is_active = False
        self.user.save()
        self.assertEqual(self.rpc('ping', key=key).status_code, 401)
        self.user.is_active = True
        self.user.save()
        token.delete()
        self.assertEqual(self.rpc('ping', key=key).status_code, 401)

    def test_only_the_hash_is_stored_and_use_is_recorded(self):
        self.assertNotIn(self.key, self.token.key_hash)
        self.assertTrue(self.key.startswith(self.token.prefix))
        self.rpc('ping')
        self.token.refresh_from_db()
        self.assertIsNotNone(self.token.last_used_at)


class ToolListingTests(McpTestCase):
    def test_read_only_tokens_see_and_can_call_only_read_tools(self):
        tools = self.rpc('tools/list').json()['result']['tools']
        names = {tool['name'] for tool in tools}
        self.assertIn('list_health_metrics', names)
        self.assertNotIn('add_symptom', names)
        self.assertTrue(all(tool['annotations']['readOnlyHint'] for tool in tools))
        self.assertTrue(all(tool['inputSchema']['type'] == 'object' for tool in tools))

        body = self.rpc('tools/call', {'name': 'add_symptom', 'arguments': {'description': 'x'}}).json()
        self.assertEqual(body['error']['code'], -32602)
        self.assertFalse(Symptom.objects.exists())

    def test_write_tokens_see_every_tool(self):
        _, key = McpAccessToken.issue(self.user, 'Writer', can_write=True)
        names = {tool['name'] for tool in self.rpc('tools/list', key=key).json()['result']['tools']}
        self.assertEqual(names, set(TOOLS))

    def test_bad_arguments_come_back_as_tool_errors(self):
        result = self.call('get_metric_history', {})
        self.assertTrue(result['isError'])
        self.assertIn('tests is required', result['content'][0]['text'])
        result = self.call('list_test_results', {'since': 'May'})
        self.assertTrue(result['isError'])
        result = self.call('list_reports', {'bogus': 1})
        self.assertIn('unknown fields', result['content'][0]['text'])


class ReadToolTests(McpTestCase):
    def test_overview(self):
        data = self.data('get_health_overview')
        self.assertEqual(data['profile']['age'], timezone.localdate().year - 1980)
        self.assertEqual(data['profile']['health_summary'], 'Hypothyroid since 2015.')
        self.assertEqual(data['counts']['test_results'], 3)
        self.assertEqual(data['results_span'], {'first': '2026-05-01', 'last': '2026-06-01'})
        self.assertEqual([item['name'] for item in data['latest_out_of_range']], ['Hemoglobin'])

    def test_metrics_list_every_test_with_its_latest_value(self):
        metrics = self.data('list_health_metrics')['metrics']
        by_key = {metric['key']: metric for metric in metrics}
        self.assertEqual(set(by_key), {'type:hemoglobin', 'name:Mystery Marker'})
        hemoglobin = by_key['type:hemoglobin']
        self.assertEqual(hemoglobin['result_count'], 2)
        self.assertEqual(hemoglobin['first_date'], '2026-05-01')
        self.assertEqual(hemoglobin['latest']['value'], '11.1')
        self.assertEqual(hemoglobin['printed_names'], ['Hemoglobin', 'Hemoglobin (Hb)'])

        only = self.data('list_health_metrics', {'out_of_range_only': True})['metrics']
        self.assertEqual([metric['key'] for metric in only], ['type:hemoglobin'])

    def test_history_by_key_by_printed_name_and_by_text(self):
        series = self.data('get_metric_history', {
            'tests': ['type:hemoglobin', 'name:Mystery Marker', 'Hb'],
        })['series']
        # "Hb" is hemoglobin again, so it is not drawn twice.
        self.assertEqual([item['key'] for item in series], ['type:hemoglobin', 'name:Mystery Marker'])
        self.assertEqual([point['value'] for point in series[0]['points']], ['13.2', '11.1'])
        self.assertEqual(series[1]['points'][0]['value'], '4.0')

        since = self.data('get_metric_history', {'tests': ['type:hemoglobin'], 'since': '2026-05-15'})
        self.assertEqual([point['date'] for point in since['series'][0]['points']], ['2026-06-01'])

    def test_results_filter_and_page(self):
        data = self.data('list_test_results', {'status': ['LOW']})
        self.assertEqual([item['id'] for item in data['results']], [self.hb_june.id])
        page = self.data('list_test_results', {'limit': 2})
        self.assertEqual(page['total'], 3)
        self.assertTrue(page['has_more'])
        self.assertEqual(page['results'][0]['date'], '2026-06-01')

    def test_report_text_only_when_asked(self):
        report = self.data('get_report', {'report_id': self.may.id})
        self.assertNotIn('text', report)
        self.assertEqual([item['value'] for item in report['results']], ['13.2'])
        report = self.data('get_report', {'report_id': self.may.id, 'include_text': True})
        self.assertIn('Patient Name: Asha', report['text'])

    def test_prescriptions_symptoms_and_catalog(self):
        prescription = Prescription.objects.create(user=self.user, prescription_date=date(2026, 6, 3),
                                                   doctor_name='Dr Rao', file='prescriptions/a.pdf')
        Medication.objects.create(prescription=prescription, medication_name='Levothyroxine', dosage='50 mcg')
        Symptom.objects.create(user=self.user, description='Fatigue', onset_date=timezone.now())

        prescriptions = self.data('list_prescriptions', {'query': 'levo'})['prescriptions']
        self.assertEqual(prescriptions[0]['medications'][0]['dosage'], '50 mcg')
        self.assertEqual(self.data('list_symptoms', {'ongoing_only': True})['symptoms'][0]['description'], 'Fatigue')
        tests = self.data('lookup_lab_test', {'query': 'hemoglobin'})['tests']
        self.assertTrue(any(test['name'] == 'hemoglobin' and test['best_match'] for test in tests))

    def test_no_tool_reaches_another_users_records(self):
        self.assertNotIn('Not yours', json.dumps(self.data('list_reports')))
        self.assertNotIn(self.other_result.id, [r['id'] for r in self.data('list_test_results')['results']])
        result = self.call('get_report', {'report_id': self.other_report.id})
        self.assertTrue(result['isError'])
        _, key = McpAccessToken.issue(self.user, 'Writer', can_write=True)
        result = self.call('update_test_result', {'result_id': self.other_result.id, 'value': '1'}, key=key)
        self.assertTrue(result['isError'])
        result = self.call('delete_test_result', {'result_id': self.other_result.id}, key=key)
        self.assertTrue(result['isError'])
        self.assertTrue(TestResult.objects.filter(pk=self.other_result.pk, value='9.0').exists())


class WriteToolTests(McpTestCase):
    def setUp(self):
        super().setUp()
        _, self.write_key = McpAccessToken.issue(self.user, 'Writer', can_write=True)

    def write(self, name, arguments):
        return self.data(name, arguments, key=self.write_key)

    def test_symptoms(self):
        symptom = self.write('add_symptom', {'description': 'Headache', 'severity': 2, 'body_part': 'head'})
        self.assertTrue(symptom['is_ongoing'])
        self.write('log_symptom_update', {'symptom_id': symptom['id'], 'severity': 1, 'notes': 'Better'})
        ended = self.write('update_symptom', {'symptom_id': symptom['id'], 'end_date': '2026-12-22T10:00:00Z'})
        self.assertFalse(ended['is_ongoing'])
        self.assertEqual(ended['updates'][0]['notes'], 'Better')
        self.write('delete_symptom', {'symptom_id': symptom['id']})
        self.assertFalse(Symptom.objects.exists())

    def test_results_are_linked_to_the_catalog(self):
        added = self.write('add_test_result', {'report_id': self.june.id, 'test_name': 'Haemoglobin',
                                               'value': '11.5', 'unit': 'g/dL'})
        self.assertEqual(added['catalog_test'], 'hemoglobin')
        updated = self.write('update_test_result', {'result_id': self.mystery.id, 'test_name': 'Hemoglobin'})
        self.assertEqual(updated['catalog_test'], 'hemoglobin')
        result = self.call('update_test_result', {'result_id': self.mystery.id, 'status': 'WEIRD'},
                           key=self.write_key)
        self.assertTrue(result['isError'])
        self.write('delete_test_result', {'result_id': added['id']})
        self.assertFalse(TestResult.objects.filter(pk=added['id']).exists())

    def test_medications_and_summary(self):
        prescription = Prescription.objects.create(user=self.user, prescription_date=date(2026, 6, 3),
                                                   file='prescriptions/a.pdf')
        medicine = self.write('add_medication', {'prescription_id': prescription.id, 'medication_name': 'Metformin'})
        self.write('update_medication', {'medication_id': medicine['id'], 'dosage': '500 mg'})
        self.assertEqual(Medication.objects.get(pk=medicine['id']).dosage, '500 mg')
        self.write('delete_medication', {'medication_id': medicine['id']})
        self.write('update_health_summary', {'summary': 'Type 2 diabetes.'})
        self.user.refresh_from_db()
        self.assertEqual(self.user.health_summary, 'Type 2 diabetes.')


class TokenApiTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='owner', password='testpass123')
        self.client = APIClient()
        self.client.credentials(HTTP_AUTHORIZATION=f'Token {Token.objects.create(user=self.user).key}')

    def test_create_list_and_revoke(self):
        response = self.client.post('/api/mcp/tokens/', {'name': 'Claude', 'can_write': True,
                                                         'expires_in_days': 90}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        key = response.data['key']
        self.assertTrue(key.startswith('dit_mcp_'))
        self.assertTrue(response.data['can_write'])

        listed = self.client.get('/api/mcp/tokens/').data
        self.assertEqual(len(listed), 1)
        self.assertNotIn('key', listed[0])
        self.assertIsNotNone(McpAccessToken.authenticate(key))

        self.assertEqual(self.client.delete(f'/api/mcp/tokens/{listed[0]["id"]}/').status_code, 204)
        self.assertIsNone(McpAccessToken.authenticate(key))

    def test_invalid_requests_and_other_users_tokens(self):
        self.assertEqual(self.client.post('/api/mcp/tokens/', {'name': ''}, format='json').status_code, 400)
        self.assertEqual(
            self.client.post('/api/mcp/tokens/', {'name': 'x', 'expires_in_days': 3}, format='json').status_code, 400
        )
        other = User.objects.create_user(username='other', password='testpass123')
        token, _ = McpAccessToken.issue(other, 'Theirs')
        self.assertEqual(self.client.delete(f'/api/mcp/tokens/{token.id}/').status_code, 404)
        self.assertTrue(McpAccessToken.objects.filter(pk=token.pk).exists())

    def test_info_lists_tools_and_needs_sign_in(self):
        data = self.client.get('/api/mcp/').data
        self.assertEqual(data['endpoint_path'], '/mcp')
        self.assertIn('get_metric_history', [tool['name'] for tool in data['tools']])
        self.assertEqual(APIClient().get('/api/mcp/tokens/').status_code, 401)
