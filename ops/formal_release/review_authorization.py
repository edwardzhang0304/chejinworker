"""Keep a human waiver distinct from an independent review result.

A waiver is release-input approval, never test evidence. Existing source identity,
CI provenance, signature and native upgrade validation remain separate gates.
"""
import hashlib
import json
import re
from pathlib import PurePosixPath
from source_evidence import git, require

VERSION_PATHS = {
    'backend/compose.web.yml', 'backend/docker-compose.yml', 'backend/pyproject.toml',
    'contracts/c2_contract_v3.json', 'contracts/hook_contract_v1.json',
    'frontend/package.json', 'frontend/package-lock.json',
    'worker-client/chejin_worker_client/__init__.py',
    'worker-client/packaging/chejin_worker_client_entry.py',
    'worker-client/omniauto-rpa/.chejin-source.json',
    'worker-client/omniauto-rpa/apps/wechat_ai_customer_service/adapters/chejin_c2_observation_schema.generated.json',
}
FORMAT_PATHS = {
    'ops/formal_release/review_authorization.py',
    'ops/formal_release/reviewed_handoff.py',
    'ops/formal_release/tooling_handoff.py',
    'ops/formal_release/tests/test_review_authorization.py',
}

def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()

def validate_review(review, ref, passed_result, error):
    if review.get('result') == passed_result:
        require(review.get('thread_id') and review.get('turn_id'), error)
        return 'passed'
    require(review.get('result') == 'waived' and review.get('authority') == 'explicit_human_user'
            and review.get('independent_review_performed') is False, error)
    a=review.get('authorization',{})
    require(a.get('candidate') == ref and a.get('scope') == 'release_metadata_and_waiver_format'
            and a.get('user_instruction') and a.get('tool_change_instruction')
            and a.get('reviewed_business_commit') and a.get('original_source_review_turns')
            and review.get('evidence_sha256') == digest(a), 'WAIVER_AUTHORIZATION_INVALID')
    base=a['reviewed_business_commit']
    require(re.fullmatch(r'[0-9a-f]{40}',base) and re.fullmatch(r'[0-9a-f]{40}',ref), 'WAIVER_COMMIT_INVALID')
    git('merge-base','--is-ancestor',base,ref)
    changed={n for n in git('diff','--name-only','-z',base,ref).decode().split('\0') if n}
    approved=a.get('changed_inputs_sha256',{})
    require(changed and set(approved)==changed, 'WAIVER_INPUT_COVERAGE_INVALID')
    for name in changed:
        p=PurePosixPath(name)
        document=name.startswith('deliverables/') and p.suffix in {'.md','.puml'}
        handoff=name.startswith('ops/formal_release/handoffs/') and p.suffix=='.json'
        require(not p.is_absolute() and '..' not in p.parts and
                (name in VERSION_PATHS or name in FORMAT_PATHS or document or handoff), 'WAIVER_OUTSIDE_AUTHORIZED_SCOPE')
        exists=git('ls-tree','-z',ref,'--',name)
        expected=hashlib.sha256(git('show',ref+':'+name)).hexdigest() if exists else None
        require(approved[name]==expected, 'WAIVER_INPUT_CHANGED')
        if name in VERSION_PATHS:
            from reviewed_handoff import normalized_hook
            old=git('show',base+':'+name);new=git('show',ref+':'+name)
            if name.endswith('/.chejin-source.json'):
                x,y=json.loads(old),json.loads(new)
                x.pop('current_release',None);y.pop('current_release',None)
                require(x==y,'WAIVER_NON_METADATA_VERSION_CHANGE')
            else:
                require(normalized_hook(name,old)==normalized_hook(name,new),'WAIVER_NON_METADATA_VERSION_CHANGE')
    return 'waived'
