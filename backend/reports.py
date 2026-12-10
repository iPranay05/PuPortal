import csv
from collections import Counter
from datetime import date
from io import StringIO
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response

from .access import ADMIN, PRINCIPAL, grants_for, require_named, sql_scope
from .auth import require_staff
from .db import TYPES, as_json, audit, connection
from .records import record_details

router = APIRouter(prefix='/api', tags=['Reports and audit'])

# Limiter will be accessed from app.state.limiter instead of importing


def _duration_months(row):
    duration = row.get('duration')
    if duration is not None:
        return round(float(duration), 2)
    start = row.get('start_date')
    end = row.get('end_date')
    if isinstance(start, str):
        start = date.fromisoformat(start)
    if isinstance(end, str):
        end = date.fromisoformat(end)
    if isinstance(start, date) and isinstance(end, date) and end >= start:
        return round((end - start).days / 30.0, 2)
    return None


def analyze_internships(rows):
    paid = 0
    unpaid = 0
    national = 0
    international = 0
    unspecified_geo = 0
    domain_students = {}
    modes = Counter()
    durations = []
    duration_buckets = {'< 1 month': 0, '1-3 months': 0, '3-6 months': 0, '> 6 months': 0}

    for idx, row in enumerate(rows):
        stipend = row.get('stipend')
        if stipend is not None and float(stipend) > 0:
            paid += 1
        else:
            unpaid += 1

        country = (row.get('country') or '').strip().lower()
        kind = row.get('type_of_internship') or ''
        if kind == 'International' or (country and country != 'india'):
            international += 1
        elif kind == 'National' or country == 'india':
            national += 1
        else:
            unspecified_geo += 1

        domain = (row.get('skills_or_domain') or '').strip() or 'Unspecified'
        admission_no = (row.get('admission_no') or '').strip().lower()
        student_key = admission_no or f'__row_{row.get("record_id") or idx}'
        domain_students.setdefault(domain, set()).add(student_key)

        mode = (row.get('mode') or '').strip() or 'Unspecified'
        modes[mode] += 1

        months = _duration_months(row)
        if months is not None:
            durations.append(months)
            if months < 1:
                duration_buckets['< 1 month'] += 1
            elif months <= 3:
                duration_buckets['1-3 months'] += 1
            elif months <= 6:
                duration_buckets['3-6 months'] += 1
            else:
                duration_buckets['> 6 months'] += 1

    domain_counts = dict(sorted(((d, len(s)) for d, s in domain_students.items()), key=lambda item: (-item[1], item[0])))
    max_domain_count = max(domain_counts.values(), default=0)
    top_domains = [d for d, count in domain_counts.items() if count == max_domain_count] if max_domain_count else []

    return {
        'total': len(rows),
        'paid_unpaid': {'Paid': paid, 'Unpaid': unpaid},
        'national_international': {'National': national, 'International': international, 'Unspecified': unspecified_geo},
        'domain_counts': domain_counts,
        'max_students_per_domain': {'count': max_domain_count, 'domains': top_domains},
        'mode_breakdown': dict(sorted(modes.items())),
        'duration': {
            'count': len(durations),
            'average_months': round(sum(durations) / len(durations), 2) if durations else 0.0,
            'min_months': min(durations) if durations else 0.0,
            'max_months': max(durations) if durations else 0.0,
            'buckets': duration_buckets,
        },
    }


def csv_cell(value):
    if value is None:
        return ''
    if isinstance(value,(dict,list)):
        value = as_json(value)
    if isinstance(value,str) and (value[:1] in ('\t','\n','\r') or value.lstrip()[:1] in ('=','+','-','@')):
        return "'" + value
    return value


@router.get('/reports/summary')
async def summary(academic_year_id: Optional[int] = Query(None, gt=0), staff=Depends(require_staff), conn=Depends(connection)):
    rows = await conn.fetch(f'''SELECT r.type_id,r.status,count(*) AS total FROM records r WHERE {sql_scope(1,2)}
        AND ($3::bigint IS NULL OR r.academic_year_id=$3) GROUP BY r.type_id,r.status ORDER BY r.type_id,r.status''',
        [dict(g) for g in staff.grants], staff.id, academic_year_id)
    return [{**dict(row), 'type_name': TYPES[row['type_id']]['name']} for row in rows]


@router.get('/reports/internships/analysis')
async def internship_analysis(academic_year_id: Optional[int] = Query(None, gt=0), staff=Depends(require_staff), conn=Depends(connection)):
    rows = await conn.fetch(f'''SELECT r.id AS record_id, i.admission_no, i.stipend, i.type_of_internship, i.country,
        i.skills_or_domain, i.mode, i.duration, i.start_date, i.end_date
        FROM records r JOIN internships i ON i.record_id=r.id
        WHERE {sql_scope(1,2)} AND r.type_id=3 AND ($3::bigint IS NULL OR r.academic_year_id=$3)''',
        [dict(g) for g in staff.grants], staff.id, academic_year_id)
    return analyze_internships([dict(row) for row in rows])


@router.get('/reports/export')
async def export_report(request: Request, type_id: int = Query(ge=1, le=25), academic_year_id: int = Query(gt=0),
                        staff=Depends(require_staff), conn=Depends(connection)):
    eligible = [g for g in staff.grants if g['role_export'] and g['name'] != 'IQAC Member'
                and (flags := g['permissions'].get(str(type_id), {})).get('can_view') and flags.get('can_export')]
    if not eligible:
        raise HTTPException(403, 'Your role cannot export this record type.')
    output = StringIO(newline='')
    writer = csv.writer(output)
    fmt = ('id','academic_year','school','department','programme','status','proof','remarks','added_by','added_on','edited_by','edited_on')
    definition = TYPES[type_id]
    writer.writerow([*fmt,*definition['fields']])
    async with conn.transaction(isolation='repeatable_read'):
        rows = await conn.fetch(f'''SELECT r.*, y.label AS academic_year,s.name AS school,d.name AS department,p.name AS programme
            FROM records r JOIN academic_years y ON y.id=r.academic_year_id JOIN schools s ON s.id=r.school_id
            JOIN departments d ON d.id=r.department_id LEFT JOIN programmes p ON p.id=r.programme_id
            WHERE {sql_scope(1,2,'can_export')} AND r.type_id=$3 AND r.academic_year_id=$4 AND r.status='Verified'
            ORDER BY r.edited_on,r.id LIMIT 1001''', [dict(g) for g in eligible], staff.id, type_id, academic_year_id)
        if len(rows)>1000:
            raise HTTPException(422, 'This report exceeds 1,000 records. Export a narrower selection.')
        for row in rows:
            details = await record_details(conn, type_id, row['id'])
            can_export = list(grants_for(eligible, row, staff.id, 'can_export'))
            allowed = bool(next(grants_for(can_export, row, staff.id, 'can_see_restricted'), None))
            writer.writerow([*(csv_cell(row[key]) for key in fmt),
                *(csv_cell(details.get(c['key'])) if allowed or not c['restricted'] else '' for c in definition['columns'])])
        await audit(conn, request, 'Exported', staff, eligible[0]['role_id'], {'type_id': type_id, 'academic_year_id': academic_year_id},
                    new={'rows': len(rows), 'format': 'csv'})
    return Response('\ufeff'+output.getvalue(), media_type='text/csv', headers={
        'Content-Disposition': f'attachment; filename="{definition["table"]}-{academic_year_id}.csv"'})


@router.get('/audit')
async def audit_log(limit: int = Query(100, ge=1, le=250), offset: int = Query(0, ge=0),
                    staff=Depends(require_staff), conn=Depends(connection)):
    require_named(staff.grants, ADMIN, PRINCIPAL)
    return [dict(row) for row in await conn.fetch('''SELECT id,at,user_id,role_id,action,type_id,record_reference,field_changed,
        status_before,status_after,reason,school_id,department_id,academic_year_id,host(ip_address) AS ip_address,
        device_or_browser,session_id FROM audit_log ORDER BY at DESC,id DESC LIMIT $1 OFFSET $2''',limit,offset)]
