"""Compose reviewed, unaffected tool checks with new checks, preserving provenance.

This is not Windows acceptance. The ordinary formal gate still requires the
current Windows job, current input fingerprint and current CI report to pass.
"""
from release_profiles import HOOK_SOURCE_BRANCHES, SOURCE_BRANCHES

import hashlib
import io
import json
from pathlib import Path
import re
import xml.etree.ElementTree as ET
import zipfile

from source_evidence import (ROOT, REPO, WORKFLOW, api, git, relevant, require,
                             validate_report, EVIDENCE_MEMBER_LIMIT, EVIDENCE_ARCHIVE_LIMIT)


def inputs(ref, handoff):
    rows = {}
    for row in git('ls-tree', '-rz', ref).split(b'\0'):
        if not row:
            continue
        meta, name = row.decode().split('\t', 1)
        if relevant(name, 'tooling') and name != handoff:
            rows[name] = meta
    return rows


def original(record, *, allow_composed=False):
    """Read a successful *component* from its original attempt, not latest retry."""
    run_id, attempt = str(record['run_id']), str(record['attempt'])
    require(all(re.fullmatch(r'[1-9][0-9]*', v) for v in (run_id, attempt)), 'INVALID_TOOL_ORIGIN')
    run = api(f'actions/runs/{run_id}/attempts/{attempt}')
    require(run.get('id') == int(run_id) and run.get('run_attempt') == int(attempt)
            and run.get('head_sha') == record['commit'] and run.get('head_branch') == record['branch']
            and record['branch'] in HOOK_SOURCE_BRANCHES | {SOURCE_BRANCHES['ocr']}
            and run.get('event') in {'push', 'workflow_dispatch'} and run.get('status') == 'completed'
            and run.get('repository', {}).get('full_name') == REPO and run.get('path') == WORKFLOW,
            'UNTRUSTED_TOOL_COMPONENT')
    jobs = api(f'actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100')['jobs']
    matches = [j for j in jobs if j.get('name') == 'Release tools checks'
               and j.get('run_attempt') == int(attempt) and j.get('conclusion') == 'success']
    require(len(matches) == 1 and matches[0]['id'] == record['job_id'], 'TOOL_COMPONENT_NOT_PASSED')
    artifacts = api(f'actions/runs/{run_id}/artifacts?per_page=100')['artifacts']
    selected = [a for a in artifacts if a.get('name') == f'tooling-evidence-{run_id}-{attempt}'
                and not a.get('expired')]
    require(len(selected) == 1 and selected[0]['id'] == record['artifact_id']
            and selected[0]['size_in_bytes'] < EVIDENCE_ARCHIVE_LIMIT, 'TOOL_COMPONENT_ARTIFACT_INVALID')
    raw = api(f"actions/artifacts/{record['artifact_id']}/zip", binary=True)
    require(hashlib.sha256(raw).hexdigest() == record['artifact_sha256'], 'TOOL_COMPONENT_ARTIFACT_CHANGED')
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        def read(name):
            entries = [i for i in archive.infolist() if i.filename == name]
            require(len(entries) == 1 and entries[0].file_size < EVIDENCE_MEMBER_LIMIT, 'TOOL_COMPONENT_FILE_INVALID')
            return archive.read(entries[0])
        report = json.loads(read('evidence.json'))
        validate_report(report, run, 'tooling', reference=record['commit'])
        require(allow_composed or not report.get('tooling_reuse'), 'TOOL_COMPONENT_MUST_BE_ORIGINAL_EXECUTION')
        # A composed report may contribute only XML actually executed in this run.
        # Its historical summary is never recursively trusted or counted as fresh.
        require(len(report['scope']) == len(report['results']), 'TOOL_COMPONENT_SCOPE_INVALID')
        groups = []
        for index, (scope, result) in enumerate(zip(report['scope'], report['results'])):
            if scope.get('mode') == 'reused':
                require(index == 0 and report.get('tooling_reuse') and scope.get('check') == 'reviewed_unaffected_tool_checks'
                        and result.get('type') == 'original_ci_evidence_reuse'
                        and result.get('tests_executed') == 0, 'TOOL_COMPONENT_SCOPE_INVALID')
                continue
            require(set(scope) in ({'cwd', 'nodes'}, {'cwd', 'nodes', 'report_xml'})
                    and not result.get('type'), 'TOOL_COMPONENT_SCOPE_INVALID')
            xml = f'pytest-{len(groups)}.xml'
            require(scope.get('report_xml', xml) == xml, 'TOOL_COMPONENT_XML_MAPPING_INVALID')
            cases = ET.fromstring(read(xml)).findall('.//testcase')
            require(cases and all(c.find('failure') is None and c.find('error') is None
                                 and c.find('skipped') is None for c in cases), 'TOOL_COMPONENT_CASE_NOT_PASSED')
            require(result['passed'] == len(cases), 'TOOL_COMPONENT_COUNT_MISMATCH')
            groups.append(({'cwd': scope['cwd'], 'nodes': scope['nodes'], 'report_xml': xml,
                            'scope_index': index, 'result_index': index}, cases))
        require(groups, 'TOOL_COMPONENT_NO_FRESH_EXECUTION')
    return groups


def belongs(node, case):
    parts = node.split('::')
    name = case.get('name', '').split('[', 1)[0]
    cls = case.get('classname', '').split('.')
    if Path(parts[0]).stem not in cls:
        return False
    return len(parts) == 1 or (parts[-1] == name and (len(parts) == 2 or parts[-2] == cls[-1]))


def validate(path):
    path = Path(path)
    require(path.parent == Path('ops/formal_release/handoffs') and path.suffix == '.json', 'INVALID_TOOL_HANDOFF_PATH')
    data = json.loads((ROOT / path).read_text())
    version = data.get('schema_version')
    require(version in (1, 2) and data.get('repository') == REPO, 'INVALID_TOOL_HANDOFF')
    review = data['review']
    require(re.fullmatch(r'[0-9a-f]{64}', review.get('evidence_sha256', '')), 'TOOL_REVIEW_REQUIRED')
    ref = data['reviewed_commit']
    from review_authorization import validate_review
    validate_review(review, ref, 'passed', 'TOOL_REVIEW_REQUIRED')
    scope_path = Path(data['scope_file'])
    require(scope_path.parent == Path('ops/formal_release/handoffs') and scope_path.suffix == '.json'
            and scope_path != path, 'INVALID_TOOL_REVIEW_SCOPE_PATH')
    scope = json.loads(git('show', ref + ':' + str(scope_path)))
    fields = {'original', 'changed_inputs', 'pytest', 'unaffected_scope_review'}
    require(set(scope) == (fields if version == 1 else fields | {'additional_originals'}), 'INVALID_TOOL_REVIEW_SCOPE')
    base = scope['original']['commit']
    require(all(re.fullmatch(r'[0-9a-f]{40}', r) for r in (ref, base)), 'INVALID_TOOL_REVIEW_COMMIT')
    git('merge-base', '--is-ancestor', base, ref)
    git('merge-base', '--is-ancestor', ref, 'HEAD')
    before, reviewed, current = inputs(base, str(path)), inputs(ref, str(path)), inputs('HEAD', str(path))
    require(current == reviewed == data['reviewed_inputs'], 'TOOL_REVIEW_INPUT_CHANGED')
    changed = {n for n in before.keys() | reviewed.keys() if before.get(n) != reviewed.get(n)}
    require(changed and changed == set(scope['changed_inputs']), 'TOOL_REVIEW_DELTA_INCOMPLETE')
    # Each changed input must have an explicit reviewer-approved impact decision.
    for name, impact in scope['changed_inputs'].items():
        require(impact.get('reason') and impact.get('covered_by'), 'TOOL_IMPACT_REVIEW_REQUIRED')
    plan = scope['pytest']
    require(plan and all(set(g) == {'cwd', 'nodes'} and g['nodes'] for g in plan), 'TOOL_SELECTION_REQUIRED')
    fresh = {str(Path(g['cwd']) / node) for g in plan for node in g['nodes']}
    require(all('::' not in node for node in fresh), 'TOOL_RECHECK_FULL_AFFECTED_FILES_REQUIRED')
    records = [scope['original'], *scope.get('additional_originals', [])]
    require(1 <= len(records) <= 8, 'INVALID_TOOL_ORIGIN_COUNT')
    require(len({r['commit'] for r in records}) == len(records), 'DUPLICATE_TOOL_ORIGIN')
    executions = {}
    origin_impacts = {}
    previous = base
    for record in records:
        commit = record['commit']
        require(re.fullmatch(r'[0-9a-f]{40}', commit), 'INVALID_TOOL_REVIEW_COMMIT')
        git('merge-base', '--is-ancestor', previous, commit)
        git('merge-base', '--is-ancestor', commit, ref)
        previous = commit
        origin_inputs = before if commit == base else inputs(commit, str(path))
        impact = scope['changed_inputs'] if commit == base else record.get('changed_inputs', {})
        delta = {n for n in origin_inputs.keys() | reviewed.keys() if origin_inputs.get(n) != reviewed.get(n)}
        require(set(impact) == delta, 'TOOL_ORIGIN_DELTA_INCOMPLETE')
        require(all(v.get('reason') and v.get('covered_by') for v in impact.values()), 'TOOL_IMPACT_REVIEW_REQUIRED')
        origin_impacts[commit] = impact
        used_expansions = set()
        for group, cases in original(record, allow_composed=version == 2):
            assigned = [sum(belongs(n, c) for n in group['nodes']) for c in cases]
            require(all(n == 1 for n in assigned), 'TOOL_ORIGINAL_SCOPE_AMBIGUOUS')
            for node in group['nodes']:
                key = (group['cwd'], node)
                found = [c for c in cases if belongs(node, c)]
                require(found, 'TOOL_ORIGINAL_CASE_MISSING')
                # Later exact-node executions replace older ones, never add their counts.
                require(key not in executions or executions[key][0]['commit'] != commit,
                        'DUPLICATE_TOOL_EXECUTION')
                if key in executions and str(Path(group['cwd']) / node.split('::')[0]) not in fresh:
                    old_cases = {(c.get('classname'), c.get('name')) for c in executions[key][2]}
                    new_cases = {(c.get('classname'), c.get('name')) for c in found}
                    missing = old_cases - new_cases
                    expansions = record.get('parameter_expansions', [])
                    for expansion_index, item in enumerate(expansions):
                        if (item.get('cwd'), item.get('node')) != key:
                            continue
                        old = (item['classname'], item['name'])
                        targets = {(item['classname'], name) for name in item['parameters']}
                        file = str(Path(key[0]) / key[1].split('::')[0])
                        require(item.get('reason') and old in missing and targets and targets <= new_cases
                                and '[' not in item['name']
                                and all(name.startswith(item['name'] + '[') and name.endswith(']') for _, name in targets)
                                and executions[key][1].get(file) != origin_inputs.get(file)
                                and origin_inputs.get(file) == reviewed.get(file), 'TOOL_PARAMETER_EXPANSION_INVALID')
                        missing.remove(old)
                        used_expansions.add(expansion_index)
                    require(not missing, 'TOOL_ORIGINAL_CASE_COVERAGE_LOST')
                executions[key] = (record, origin_inputs, found, {k: group[k] for k in ('report_xml', 'scope_index', 'result_index')})
        require(used_expansions == set(range(len(record.get('parameter_expansions', [])))), 'TOOL_PARAMETER_EXPANSION_INVALID')
    reusable = {str(Path(cwd) / node.split('::')[0]) for cwd, node in executions} - fresh
    allowed = fresh | reusable | {'windows-parser', 'gui-driver', 'hook-launcher-setup'}
    require(all(set(v['covered_by']) <= allowed for impact in origin_impacts.values() for v in impact.values()), 'TOOL_IMPACT_SELECTION_MISSING')
    rows = []
    identities = set()
    for (cwd, node), (record, origin_inputs, found, locator) in executions.items():
        file = str(Path(cwd) / node.split('::')[0])
        require(origin_inputs.get(file) == reviewed.get(file) or file in fresh, 'CHANGED_TEST_NOT_REEXECUTED')
        if file in fresh:
            continue
        # A changed dependency can be covered by an earlier execution only if
        # that run already contained exactly the reviewed dependency bytes.
        for name, impact in origin_impacts[record['commit']].items():
            if file in impact['covered_by']:
                require(origin_inputs.get(name) == reviewed.get(name), 'REUSED_TOOL_DEPENDENCY_CHANGED')
        for case in found:
            identity = (cwd, case.get('classname'), case.get('name'))
            require(identity not in identities, 'DUPLICATE_TOOL_CASE')
            identities.add(identity)
            rows.append({'cwd': cwd, 'node': node, 'classname': case.get('classname'), 'name': case.get('name'),
                         'result': 'passed', 'mode': 'reused', 'origin': record, 'locator': locator})
    require(rows and scope.get('unaffected_scope_review'), 'TOOL_UNAFFECTED_SCOPE_REVIEW_REQUIRED')
    return {'original': scope['original'], 'originals': records, 'review': review, 'cases': rows,
            'count': len(rows), 'pytest': plan, 'reason': scope['unaffected_scope_review'],
            'changed_inputs': scope['changed_inputs'], 'business_tests_executed': 0}
