"""The tools an agent can call over MCP, each scoped to the token's user.

Read tools return the user's own records as structured data: every lab result with its catalog test, reference
range, and status; trends with values in one unit; reports; prescriptions and medicines; symptoms; and earlier
AI assessments. Write tools (only for tokens that allow changes) go through the same serializers as the web
app, so names are relinked to the catalog exactly as they are when a result is edited there.

Nothing is redacted: the token belongs to the user and the agent is theirs. A report's full printed text is
only returned when asked for (get_report with include_text), since it carries the most identifying detail.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date
from types import SimpleNamespace
from typing import Any, Callable

from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone

from diagnosis.models import Diagnosis
from lab_tests.models import LabTestType
from lab_tests.services import normalize_test_identifier, resolve_test_type
from medical_reports.models import MedicalReport, TestResult
from medical_reports.serializers import TestResultCreateSerializer, TestResultSerializer
from medical_reports.views import _trend_series, unlinked_name_key
from prescriptions.models import Medication, Prescription
from prescriptions.serializers import MedicationCreateSerializer, MedicationSerializer
from symptoms.models import Symptom
from symptoms.serializers import SymptomLogCreateSerializer, SymptomSerializer

ABNORMAL_STATUSES = ('HIGH', 'LOW', 'ABNORMAL')
MAX_TEXT_CHARS = 200_000
MAX_COMPARED_TRENDS = 10


class ToolError(Exception):
    """A failure the agent should see and can act on (bad id, invalid value); returned with isError."""


@dataclass
class ToolContext:
    user: Any
    can_write: bool = False

    @property
    def request(self):
        # The serializers only read request.user, to relink names with the user's own test name links.
        return SimpleNamespace(user=self.user)


@dataclass
class Tool:
    name: str
    title: str
    description: str
    input_schema: dict
    handler: Callable[[ToolContext, dict], Any]
    write: bool = False
    destructive: bool = False

    def describe(self) -> dict:
        return {
            'name': self.name,
            'title': self.title,
            'description': self.description,
            'inputSchema': self.input_schema,
            'annotations': {
                'title': self.title,
                'readOnlyHint': not self.write,
                'destructiveHint': self.destructive,
                # Adding twice adds two rows; reading, changing, or deleting again changes nothing more.
                'idempotentHint': not self.name.startswith(('add_', 'log_')),
                'openWorldHint': False,
            },
        }


TOOLS: dict[str, Tool] = {}


def _schema(properties: dict | None = None, required: list[str] | None = None) -> dict:
    return {
        'type': 'object',
        'properties': properties or {},
        'required': required or [],
        'additionalProperties': False,
    }


def tool(name: str, title: str, description: str, properties: dict | None = None,
         required: list[str] | None = None, *, write: bool = False, destructive: bool = False):
    def register(handler):
        TOOLS[name] = Tool(name, title, description, _schema(properties, required), handler, write, destructive)
        return handler
    return register


def to_json(value: Any) -> Any:
    """Plain JSON types, with dates, datetimes, and decimals as strings."""
    return json.loads(json.dumps(value, cls=DjangoJSONEncoder))


# Shared argument schemas -----------------------------------------------------------------------------------

SINCE = {'type': 'string', 'format': 'date', 'description': 'Only include entries on or after this date (YYYY-MM-DD).'}
UNTIL = {'type': 'string', 'format': 'date', 'description': 'Only include entries on or before this date (YYYY-MM-DD).'}
LIMIT = {'type': 'integer', 'minimum': 1, 'maximum': 1000, 'description': 'Most entries to return (default 200).'}
OFFSET = {'type': 'integer', 'minimum': 0, 'description': 'Entries to skip, for paging (default 0).'}
ID = {'type': 'integer', 'minimum': 1}
RESULT_STATUS = {'type': 'string', 'enum': ['NORMAL', 'HIGH', 'LOW', 'ABNORMAL', '']}
SEVERITY = {'type': 'integer', 'enum': [1, 2, 3, 4], 'description': '1 mild, 2 moderate, 3 severe, 4 very severe.'}
DURATION = {
    'type': 'string', 'enum': ['ACUTE', 'SUBACUTE', 'CHRONIC'],
    'description': 'ACUTE under 1 week, SUBACUTE 1-4 weeks, CHRONIC over 4 weeks.',
}


def _date(args: dict, name: str) -> date | None:
    return date.fromisoformat(args[name]) if args.get(name) else None


def _page(queryset_or_list, args: dict, default: int = 200):
    limit = args.get('limit', default)
    offset = args.get('offset', 0)
    items = queryset_or_list[offset:offset + limit + 1]
    items = list(items)
    return items[:limit], {'offset': offset, 'limit': limit, 'has_more': len(items) > limit}


def _owned(model, ctx: ToolContext, pk: int, **lookup):
    """One of the user's own records, or a ToolError that does not say whether someone else's exists."""
    item = model.objects.filter(pk=pk, **lookup).first()
    if item is None:
        raise ToolError(f'No {model._meta.verbose_name} with id {pk}.')
    return item


def _validation_message(errors: Any) -> str:
    if isinstance(errors, dict):
        return '; '.join(f"{name}: {' '.join(map(str, messages if isinstance(messages, list) else [messages]))}"
                         for name, messages in errors.items())
    return ' '.join(map(str, errors)) if isinstance(errors, list) else str(errors)


def _save(serializer):
    if not serializer.is_valid():
        raise ToolError(_validation_message(serializer.errors))
    return serializer.save()


# Shapes returned to the agent -------------------------------------------------------------------------------

def _result(result: TestResult, *, with_report: bool = True) -> dict:
    data = {
        'id': result.id,
        'test_name': result.test_name,
        'catalog_test': result.test_type.name if result.test_type_id else None,
        'catalog_name': result.test_type.display_name if result.test_type_id else None,
        'category': result.test_type.category if result.test_type_id else None,
        'value': result.value,
        'unit': result.unit or '',
        'reference_range': result.reference_range or '',
        'status': result.status or '',
        'notes': result.notes,
    }
    if with_report:
        data.update({
            'date': result.report.report_date,
            'report_id': result.report_id,
            'report_title': result.report.title,
        })
    return data


def _report(report: MedicalReport, result_count: int | None = None, abnormal_count: int | None = None) -> dict:
    data = {
        'id': report.id,
        'title': report.title,
        'report_type': report.report_type,
        'lab_name': report.lab_name,
        'report_date': report.report_date,
        'notes': report.notes,
        'status': report.status,
        'parse_error': report.parse_error,
        'created_at': report.created_at,
    }
    if result_count is not None:
        data['result_count'] = result_count
        data['abnormal_count'] = abnormal_count
    return data


def _medication(medication: Medication) -> dict:
    return {
        'id': medication.id,
        'medication_name': medication.medication_name,
        'dosage': medication.dosage,
        'frequency': medication.frequency,
        'duration': medication.duration,
        'instructions': medication.instructions,
    }


def _prescription(prescription: Prescription) -> dict:
    return {
        'id': prescription.id,
        'prescription_date': prescription.prescription_date,
        'doctor_name': prescription.doctor_name,
        'hospital_clinic': prescription.hospital_clinic,
        'status': prescription.status,
        'notes': prescription.notes,
        'medications': [_medication(item) for item in prescription.medications.all()],
    }


def _symptom(symptom: Symptom, *, logs: bool = True) -> dict:
    data = {
        'id': symptom.id,
        'description': symptom.description,
        'severity': symptom.severity,
        'severity_label': symptom.get_severity_display(),
        'duration': symptom.duration,
        'body_part': symptom.body_part,
        'onset_date': symptom.onset_date,
        'end_date': symptom.end_date,
        'is_ongoing': symptom.is_ongoing,
        'notes': symptom.notes,
    }
    if logs:
        data['updates'] = [
            {'id': log.id, 'severity': log.severity, 'notes': log.notes, 'logged_at': log.logged_at}
            for log in symptom.logs.all()
        ]
    return data


def _diagnosis_brief(diagnosis: Diagnosis) -> dict:
    return {
        'id': diagnosis.id,
        'created_at': diagnosis.created_at,
        'status': diagnosis.status,
        'mode': (diagnosis.context or {}).get('mode', 'symptoms'),
        'condition_name': diagnosis.condition_name,
        'confidence_score': diagnosis.confidence_score,
        'confidence': diagnosis.get_confidence_score_display(),
        'follow_up_required': diagnosis.follow_up_required,
    }


def _age(birth: date | None) -> int | None:
    if not birth:
        return None
    today = timezone.localdate()
    return today.year - birth.year - ((today.month, today.day) < (birth.month, birth.day))


def _metric_groups(user) -> list[dict]:
    """Every test the user has results for, keyed as Health Trends keys them, oldest result first."""
    groups: dict[str, dict] = {}
    rows = (
        TestResult.objects.filter(report__user=user)
        .select_related('test_type', 'report')
        .order_by('report__report_date', 'report__created_at', 'id')
    )
    for row in rows:
        if row.test_type_id:
            group_key = f'type:{row.test_type.name}'
            query = group_key
        elif normalize_test_identifier(row.test_name):
            group_key = f'name:{unlinked_name_key(row.test_name)}'
            query = f'name:{row.test_name}'
        else:
            continue
        group = groups.get(group_key)
        if group is None:
            group = groups[group_key] = {
                'key': query,
                'name': row.test_type.display_name if row.test_type_id else row.test_name,
                'catalog_test': row.test_type.name if row.test_type_id else None,
                'category': row.test_type.category if row.test_type_id else None,
                'result_count': 0,
                'first_date': row.report.report_date,
                'printed_names': set(),
            }
        group['result_count'] += 1
        group['printed_names'].add(row.test_name)
        group['latest'] = {
            'date': row.report.report_date,
            'value': row.value,
            'unit': row.unit or '',
            'reference_range': row.reference_range or '',
            'status': row.status or '',
            'result_id': row.id,
            'report_id': row.report_id,
        }
    metrics = [{**group, 'printed_names': sorted(group['printed_names'])} for group in groups.values()]
    metrics.sort(key=lambda metric: metric['name'].casefold())
    return metrics


# Read tools ------------------------------------------------------------------------------------------------

@tool(
    'get_health_overview', 'Health overview',
    'Start here. The account holder\'s profile (age, sex, their own health summary), how many records of each '
    'kind exist and over what dates, the latest result of every test that is currently out of range, ongoing '
    'symptoms, and the medicines on the most recent prescriptions. Use the other tools for full detail.',
)
def get_health_overview(ctx: ToolContext, args: dict) -> dict:
    user = ctx.user
    results = TestResult.objects.filter(report__user=user)
    dates = MedicalReport.objects.filter(user=user, test_results__isnull=False).order_by('report_date')
    metrics = _metric_groups(user)
    recent_prescriptions = Prescription.objects.filter(user=user).prefetch_related('medications')[:3]
    return {
        'profile': {
            'username': user.username,
            'name': user.get_full_name(),
            'date_of_birth': user.date_of_birth,
            'age': _age(user.date_of_birth),
            'sex': user.get_gender_display() if user.gender else None,
            'health_summary': user.health_summary,
        },
        'counts': {
            'reports': MedicalReport.objects.filter(user=user).count(),
            'test_results': results.count(),
            'distinct_tests': len(metrics),
            'prescriptions': Prescription.objects.filter(user=user).count(),
            'symptoms': Symptom.objects.filter(user=user).count(),
            'ongoing_symptoms': Symptom.objects.filter(user=user, is_ongoing=True).count(),
            'ai_assessments': Diagnosis.objects.filter(user=user, status=Diagnosis.COMPLETED).count(),
        },
        'results_span': {
            'first': dates.values_list('report_date', flat=True).first(),
            'last': dates.reverse().values_list('report_date', flat=True).first(),
        },
        'latest_out_of_range': [
            {'key': metric['key'], 'name': metric['name'], **metric['latest']}
            for metric in metrics if metric['latest']['status'] in ABNORMAL_STATUSES
        ],
        'ongoing_symptoms': [
            _symptom(symptom, logs=False)
            for symptom in Symptom.objects.filter(user=user, is_ongoing=True).order_by('-onset_date')
        ],
        'recent_prescriptions': [_prescription(item) for item in recent_prescriptions],
    }


@tool(
    'list_health_metrics', 'List health metrics',
    'Every lab test the user has results for, one entry per catalog test (or per printed name the catalog does '
    'not know), with how many results there are, the first date, and the latest value, unit, reference range, '
    'and status. Pass an entry\'s `key` to get_metric_history for its full history.',
    {
        'query': {'type': 'string', 'description': 'Only tests whose name or printed name contains this text.'},
        'category': {'type': 'string', 'description': 'Only catalog tests in this category, e.g. "Hematology".'},
        'out_of_range_only': {'type': 'boolean', 'description': 'Only tests whose latest result is HIGH, LOW, or ABNORMAL.'},
    },
)
def list_health_metrics(ctx: ToolContext, args: dict) -> dict:
    metrics = _metric_groups(ctx.user)
    if query := (args.get('query') or '').strip().casefold():
        metrics = [m for m in metrics if query in m['name'].casefold()
                   or any(query in name.casefold() for name in m['printed_names'])]
    if category := (args.get('category') or '').strip().casefold():
        metrics = [m for m in metrics if (m['category'] or '').casefold() == category]
    if args.get('out_of_range_only'):
        metrics = [m for m in metrics if m['latest']['status'] in ABNORMAL_STATUSES]
    return {'metrics': metrics, 'count': len(metrics)}


@tool(
    'get_metric_history', 'Metric history',
    'The full history of up to 10 tests, oldest first, each value put into the unit most of that test\'s '
    'results use (unit_status says whether a point was converted or could not be). Name each test by a `key` '
    'from list_health_metrics ("type:hemoglobin", "name:Vitamin D3") or by plain text such as "HbA1c", which is '
    'matched to the catalog.',
    {
        'tests': {'type': 'array', 'items': {'type': 'string', 'minLength': 1}, 'minItems': 1,
                  'maxItems': MAX_COMPARED_TRENDS},
        'since': SINCE,
        'until': UNTIL,
    },
    ['tests'],
)
def get_metric_history(ctx: ToolContext, args: dict) -> dict:
    since, until = _date(args, 'since'), _date(args, 'until')
    series, seen = [], set()
    for asked in args['tests']:
        asked = asked.strip()
        if asked.startswith('type:'):
            item = _trend_series(ctx.user, test_type_name=asked[5:].strip())
        elif asked.startswith('name:'):
            item = _trend_series(ctx.user, unlinked_name=asked[5:].strip())
        else:
            item = _trend_series(ctx.user, parameter_name=asked)
        if item['key'] in seen:
            continue
        seen.add(item['key'])
        points = [
            point for point in item['trends']
            if (not since or (point['date'] and point['date'] >= since.isoformat()))
            and (not until or (point['date'] and point['date'] <= until.isoformat()))
        ]
        series.append({
            'asked': asked,
            # The key list_health_metrics gives this test, so it can be passed back here.
            'key': f"type:{item['test_type']}" if item['test_type'] else f"name:{item['parameter']}",
            'name': item['parameter'],
            'catalog_test': item['test_type'],
            'unit': item['unit'],
            'unconverted_count': item['unconverted_count'],
            'points': points,
        })
    return {'series': series}


@tool(
    'list_test_results', 'List test results',
    'Individual lab results, newest report first, each with its printed name, catalog test, value, unit, '
    'reference range, status, and the report it came from. Filter by date, status, report, or name; page with '
    'limit and offset.',
    {
        'since': SINCE,
        'until': UNTIL,
        'status': {'type': 'array', 'items': RESULT_STATUS, 'description': 'Only results with one of these statuses.'},
        'report_id': ID,
        'query': {'type': 'string', 'description': 'Only results whose printed or catalog name contains this text.'},
        'limit': LIMIT,
        'offset': OFFSET,
    },
)
def list_test_results(ctx: ToolContext, args: dict) -> dict:
    results = TestResult.objects.filter(report__user=ctx.user).select_related('report', 'test_type')
    if since := _date(args, 'since'):
        results = results.filter(report__report_date__gte=since)
    if until := _date(args, 'until'):
        results = results.filter(report__report_date__lte=until)
    if args.get('status'):
        results = results.filter(status__in=args['status'])
    if args.get('report_id'):
        results = results.filter(report_id=args['report_id'])
    if query := (args.get('query') or '').strip():
        results = results.filter(Q(test_name__icontains=query) | Q(test_type__display_name__icontains=query))
    total = results.count()
    page, paging = _page(results.order_by('-report__report_date', '-report__created_at', 'test_name'), args)
    return {'results': [_result(item) for item in page], 'total': total, **paging}


@tool(
    'list_reports', 'List lab reports',
    'The user\'s uploaded lab reports, newest first, with their date, lab, parsing status, and how many results '
    'each has and how many are out of range.',
    {
        'since': SINCE,
        'until': UNTIL,
        'query': {'type': 'string', 'description': 'Only reports whose title or lab contains this text.'},
        'limit': LIMIT,
        'offset': OFFSET,
    },
)
def list_reports(ctx: ToolContext, args: dict) -> dict:
    reports = MedicalReport.objects.filter(user=ctx.user).annotate(
        result_count=Count('test_results'),
        abnormal_count=Count('test_results', filter=Q(test_results__status__in=ABNORMAL_STATUSES)),
    )
    if since := _date(args, 'since'):
        reports = reports.filter(report_date__gte=since)
    if until := _date(args, 'until'):
        reports = reports.filter(report_date__lte=until)
    if query := (args.get('query') or '').strip():
        reports = reports.filter(Q(title__icontains=query) | Q(lab_name__icontains=query))
    total = reports.count()
    page, paging = _page(reports, args)
    return {
        'reports': [_report(item, item.result_count, item.abnormal_count) for item in page],
        'total': total,
        **paging,
    }


@tool(
    'get_report', 'Get a lab report',
    'One lab report with all of its results. With include_text, also the report\'s text as printed (unredacted, '
    'as extracted from the PDF or by OCR), which can hold notes and results that were not read into rows.',
    {'report_id': ID, 'include_text': {'type': 'boolean', 'description': 'Include the printed text (default false).'}},
    ['report_id'],
)
def get_report(ctx: ToolContext, args: dict) -> dict:
    report = _owned(MedicalReport, ctx, args['report_id'], user=ctx.user)
    data = _report(report)
    data['results'] = [
        _result(item, with_report=False) for item in report.test_results.select_related('test_type')
    ]
    if args.get('include_text'):
        parsed = report.parsed_data if isinstance(report.parsed_data, dict) else {}
        text = str(parsed.get('text') or parsed.get('raw_text') or '')
        data['text'] = text[:MAX_TEXT_CHARS]
        data['text_truncated'] = len(text) > MAX_TEXT_CHARS
    return data


@tool(
    'list_prescriptions', 'List prescriptions',
    'The user\'s prescriptions, newest first, each with its doctor, clinic, and the medicines on it (name, dose, '
    'frequency, duration, instructions). Medicines were read from the document and may have been corrected by '
    'the user.',
    {
        'since': SINCE,
        'until': UNTIL,
        'query': {'type': 'string', 'description': 'Only prescriptions whose doctor, clinic, notes, or medicines contain this text.'},
        'limit': LIMIT,
        'offset': OFFSET,
    },
)
def list_prescriptions(ctx: ToolContext, args: dict) -> dict:
    prescriptions = Prescription.objects.filter(user=ctx.user).prefetch_related('medications')
    if since := _date(args, 'since'):
        prescriptions = prescriptions.filter(prescription_date__gte=since)
    if until := _date(args, 'until'):
        prescriptions = prescriptions.filter(prescription_date__lte=until)
    if query := (args.get('query') or '').strip():
        prescriptions = prescriptions.filter(
            Q(doctor_name__icontains=query) | Q(hospital_clinic__icontains=query) | Q(notes__icontains=query)
            | Q(medications__medication_name__icontains=query)
        ).distinct()
    total = prescriptions.count()
    page, paging = _page(prescriptions, args)
    return {'prescriptions': [_prescription(item) for item in page], 'total': total, **paging}


@tool(
    'get_prescription', 'Get a prescription',
    'One prescription with its medicines. With include_text, also the text read from the document.',
    {'prescription_id': ID, 'include_text': {'type': 'boolean'}},
    ['prescription_id'],
)
def get_prescription(ctx: ToolContext, args: dict) -> dict:
    prescription = _owned(Prescription, ctx, args['prescription_id'], user=ctx.user)
    data = _prescription(prescription)
    data['parse_error'] = prescription.parse_error
    if args.get('include_text'):
        parsed = prescription.parsed_data if isinstance(prescription.parsed_data, dict) else {}
        data['text'] = str(parsed.get('text') or '')[:MAX_TEXT_CHARS]
    return data


@tool(
    'list_symptoms', 'List symptoms',
    'Symptoms the user logged, most recent onset first, with severity, body part, onset and end dates, and every '
    'update logged since.',
    {'ongoing_only': {'type': 'boolean'}, 'since': SINCE, 'limit': LIMIT, 'offset': OFFSET},
)
def list_symptoms(ctx: ToolContext, args: dict) -> dict:
    symptoms = Symptom.objects.filter(user=ctx.user).prefetch_related('logs').order_by('-onset_date')
    if args.get('ongoing_only'):
        symptoms = symptoms.filter(is_ongoing=True)
    if since := _date(args, 'since'):
        symptoms = symptoms.filter(Q(onset_date__date__gte=since) | Q(end_date__date__gte=since) | Q(is_ongoing=True))
    total = symptoms.count()
    page, paging = _page(symptoms, args)
    return {'symptoms': [_symptom(item) for item in page], 'total': total, **paging}


@tool(
    'list_ai_assessments', 'List AI assessments',
    'Differential diagnoses the app\'s AI generated earlier, newest first: the leading condition and its '
    'confidence. Use get_ai_assessment for the full differential and reasoning. These are model output, not a '
    'clinician\'s diagnosis.',
    {'limit': LIMIT, 'offset': OFFSET},
)
def list_ai_assessments(ctx: ToolContext, args: dict) -> dict:
    diagnoses = Diagnosis.objects.filter(user=ctx.user)
    total = diagnoses.count()
    page, paging = _page(diagnoses, args, default=50)
    return {'assessments': [_diagnosis_brief(item) for item in page], 'total': total, **paging}


@tool(
    'get_ai_assessment', 'Get an AI assessment',
    'One earlier AI assessment in full: the ranked differential with what supports and argues against each '
    'candidate, suggested tests, red flags, recommendations, and what it was based on.',
    {'assessment_id': ID},
    ['assessment_id'],
)
def get_ai_assessment(ctx: ToolContext, args: dict) -> dict:
    diagnosis = _owned(Diagnosis, ctx, args['assessment_id'], user=ctx.user)
    return {
        **_diagnosis_brief(diagnosis),
        'description': diagnosis.description,
        'recommendations': diagnosis.recommendations,
        'follow_up_notes': diagnosis.follow_up_notes,
        'analysis': diagnosis.analysis,
        'context': diagnosis.context,
        'error': diagnosis.error,
    }


@tool(
    'lookup_lab_test', 'Look up a lab test',
    'Catalog entries for a test name: what the test is, its category, other names, default unit, the units it '
    'can be converted between, and the catalog reference range when one applies to everyone (otherwise use the '
    'range printed on the report).',
    {'query': {'type': 'string', 'minLength': 2}},
    ['query'],
)
def lookup_lab_test(ctx: ToolContext, args: dict) -> dict:
    query = args['query'].strip()
    tests = list(
        LabTestType.objects.filter(is_active=True)
        .filter(Q(name__icontains=query) | Q(display_name__icontains=query))
        .order_by('display_name')[:20]
    )
    matched = resolve_test_type(query, user_id=ctx.user.pk)
    if matched is not None and matched not in tests:
        tests.insert(0, matched)
    return {
        'tests': [
            {
                'name': test.name,
                'display_name': test.display_name,
                'category': test.category,
                'description': test.description,
                'aliases': test.aliases,
                'default_unit': test.default_unit,
                'normal_min': test.normal_min,
                'normal_max': test.normal_max,
                'units': [
                    {'unit': item.unit.symbol or item.unit.name, 'normal_min': item.normal_min,
                     'normal_max': item.normal_max}
                    for item in test.supported_units.filter(is_active=True).select_related('unit')
                ],
                'best_match': test == matched,
            }
            for test in tests
        ],
    }


# Write tools -----------------------------------------------------------------------------------------------

@tool(
    'add_symptom', 'Log a symptom',
    'Record a new symptom. onset_date defaults to now.',
    {
        'description': {'type': 'string', 'minLength': 1},
        'severity': SEVERITY,
        'duration': DURATION,
        'body_part': {'type': 'string', 'maxLength': 100},
        'onset_date': {'type': 'string', 'description': 'ISO 8601 date and time, e.g. 2026-12-20T09:00:00+05:30.'},
        'notes': {'type': 'string'},
    },
    ['description'],
    write=True,
)
def add_symptom(ctx: ToolContext, args: dict) -> dict:
    data = {'onset_date': timezone.now().isoformat(), **args}
    symptom = _save(SymptomSerializer(data=data, context={'request': ctx.request}))
    return _symptom(symptom)


@tool(
    'update_symptom', 'Update a symptom',
    'Change a symptom. Setting end_date marks it no longer ongoing unless is_ongoing is given.',
    {
        'symptom_id': ID,
        'description': {'type': 'string', 'minLength': 1},
        'severity': SEVERITY,
        'duration': DURATION,
        'body_part': {'type': 'string', 'maxLength': 100},
        'onset_date': {'type': 'string'},
        'end_date': {'type': ['string', 'null'], 'description': 'ISO 8601 date and time, or null to clear it.'},
        'is_ongoing': {'type': 'boolean'},
        'notes': {'type': 'string'},
    },
    ['symptom_id'],
    write=True,
)
def update_symptom(ctx: ToolContext, args: dict) -> dict:
    data = dict(args)
    symptom = _owned(Symptom, ctx, data.pop('symptom_id'), user=ctx.user)
    if data.get('end_date') and 'is_ongoing' not in data:
        data['is_ongoing'] = False
    symptom = _save(SymptomSerializer(symptom, data=data, partial=True, context={'request': ctx.request}))
    return _symptom(symptom)


@tool(
    'log_symptom_update', 'Log a symptom update',
    'Add an update to an existing symptom: its severity now and any notes.',
    {'symptom_id': ID, 'severity': SEVERITY, 'notes': {'type': 'string'}},
    ['symptom_id', 'severity'],
    write=True,
)
def log_symptom_update(ctx: ToolContext, args: dict) -> dict:
    symptom = _owned(Symptom, ctx, args['symptom_id'], user=ctx.user)
    data = {'severity': args['severity'], 'notes': args.get('notes', '')}
    _save(SymptomLogCreateSerializer(data=data, context={'symptom': symptom}))
    return _symptom(symptom)


@tool(
    'delete_symptom', 'Delete a symptom',
    'Delete a symptom and its updates. This cannot be undone.',
    {'symptom_id': ID},
    ['symptom_id'],
    write=True,
    destructive=True,
)
def delete_symptom(ctx: ToolContext, args: dict) -> dict:
    _owned(Symptom, ctx, args['symptom_id'], user=ctx.user).delete()
    return {'deleted': True, 'symptom_id': args['symptom_id']}


RESULT_FIELDS = {
    'test_name': {'type': 'string', 'minLength': 1, 'maxLength': 200},
    'value': {'type': 'string', 'minLength': 1, 'maxLength': 100, 'description': 'As printed, e.g. "13.2" or "Negative".'},
    'unit': {'type': 'string', 'maxLength': 50},
    'reference_range': {'type': 'string', 'maxLength': 100},
    'status': RESULT_STATUS,
    'notes': {'type': 'string'},
}


@tool(
    'add_test_result', 'Add a test result',
    'Add a result row to one of the user\'s reports, for example one the parser missed. The name is linked to '
    'the catalog as it is in the app.',
    {'report_id': ID, **RESULT_FIELDS},
    ['report_id', 'test_name', 'value'],
    write=True,
)
def add_test_result(ctx: ToolContext, args: dict) -> dict:
    data = dict(args)
    report = _owned(MedicalReport, ctx, data.pop('report_id'), user=ctx.user)
    result = _save(TestResultCreateSerializer(data=data, context={'report': report}))
    return _result(TestResult.objects.select_related('report', 'test_type').get(pk=result.pk))


@tool(
    'update_test_result', 'Update a test result',
    'Correct a result: its name, value, unit, reference range, status, or notes. Changing the name or value '
    'relinks it to the catalog.',
    {'result_id': ID, **RESULT_FIELDS},
    ['result_id'],
    write=True,
)
def update_test_result(ctx: ToolContext, args: dict) -> dict:
    data = dict(args)
    result = _owned(TestResult, ctx, data.pop('result_id'), report__user=ctx.user)
    _save(TestResultSerializer(result, data=data, partial=True, context={'request': ctx.request}))
    return _result(TestResult.objects.select_related('report', 'test_type').get(pk=result.pk))


@tool(
    'delete_test_result', 'Delete a test result',
    'Delete a result row from its report. This cannot be undone.',
    {'result_id': ID},
    ['result_id'],
    write=True,
    destructive=True,
)
def delete_test_result(ctx: ToolContext, args: dict) -> dict:
    _owned(TestResult, ctx, args['result_id'], report__user=ctx.user).delete()
    return {'deleted': True, 'result_id': args['result_id']}


MEDICATION_FIELDS = {
    'medication_name': {'type': 'string', 'minLength': 1, 'maxLength': 200},
    'dosage': {'type': 'string', 'maxLength': 100},
    'frequency': {'type': 'string', 'maxLength': 100},
    'duration': {'type': 'string', 'maxLength': 100},
    'instructions': {'type': 'string'},
}


@tool(
    'add_medication', 'Add a medicine',
    'Add a medicine to one of the user\'s prescriptions.',
    {'prescription_id': ID, **MEDICATION_FIELDS},
    ['prescription_id', 'medication_name'],
    write=True,
)
def add_medication(ctx: ToolContext, args: dict) -> dict:
    data = dict(args)
    prescription = _owned(Prescription, ctx, data.pop('prescription_id'), user=ctx.user)
    medication = _save(MedicationCreateSerializer(data=data, context={'prescription': prescription}))
    return _medication(medication)


@tool(
    'update_medication', 'Update a medicine',
    'Correct a medicine on a prescription.',
    {'medication_id': ID, **MEDICATION_FIELDS},
    ['medication_id'],
    write=True,
)
def update_medication(ctx: ToolContext, args: dict) -> dict:
    data = dict(args)
    medication = _owned(Medication, ctx, data.pop('medication_id'), prescription__user=ctx.user)
    return _medication(_save(MedicationSerializer(medication, data=data, partial=True)))


@tool(
    'delete_medication', 'Delete a medicine',
    'Remove a medicine from its prescription. This cannot be undone.',
    {'medication_id': ID},
    ['medication_id'],
    write=True,
    destructive=True,
)
def delete_medication(ctx: ToolContext, args: dict) -> dict:
    _owned(Medication, ctx, args['medication_id'], prescription__user=ctx.user).delete()
    return {'deleted': True, 'medication_id': args['medication_id']}


@tool(
    'update_health_summary', 'Update health summary',
    'Replace the user\'s own health summary (conditions, history, context), which the app sends with health '
    'timeline assessments. Read the current one with get_health_overview first.',
    {'summary': {'type': 'string', 'maxLength': 10000}},
    ['summary'],
    write=True,
)
def update_health_summary(ctx: ToolContext, args: dict) -> dict:
    ctx.user.health_summary = args['summary']
    ctx.user.save(update_fields=['health_summary', 'updated_at'])
    return {'health_summary': ctx.user.health_summary}


def available_tools(ctx: ToolContext) -> list[Tool]:
    return [item for item in TOOLS.values() if ctx.can_write or not item.write]


def call_tool(ctx: ToolContext, name: str, arguments: dict) -> Any:
    """Run a tool the context may use; raises KeyError for one it may not see, ToolError for its failures."""
    item = TOOLS.get(name)
    if item is None or (item.write and not ctx.can_write):
        raise KeyError(name)
    with transaction.atomic():
        return to_json(item.handler(ctx, arguments))

