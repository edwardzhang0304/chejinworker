"""A user waiver stays truthful and cannot approve a changed business file."""
import copy
import hashlib
from pathlib import Path
import sys
from unittest.mock import patch
import pytest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import review_authorization as a

BASE='a'*40
REF='b'*40
NAME='worker-client/chejin_worker_client/__init__.py'
RAW=b'__version__ = "0.10.48"\n'

def record(name=NAME):
    auth={'candidate':REF,'scope':'release_metadata_and_waiver_format',
          'user_instruction':'Use the existing review; no additional review.',
          'tool_change_instruction':'Allow the explicit waiver format change without another review.',
          'reviewed_business_commit':BASE,'original_source_review_turns':['real-prior-review'],
          'changed_inputs_sha256':{name:hashlib.sha256(RAW).hexdigest()}}
    return {'result':'waived','authority':'explicit_human_user','independent_review_performed':False,
            'authorization':auth,'evidence_sha256':a.digest(auth)}

def run(r,name=NAME,raw=RAW):
    def git(*args):
        if args[0]=='merge-base':return b''
        if args[0]=='diff':return (name+'\0').encode()
        if args[0]=='ls-tree':return b'100644 blob object\t'+name.encode()+b'\0'
        if args[0]=='show':return raw
        raise AssertionError(args)
    with patch.object(a,'git',side_effect=git):return a.validate_review(r,REF,'passed','REVIEW_REQUIRED')

def test_waiver_is_not_reported_as_independent_pass():
    r=record();assert run(r)=='waived';assert r['result']=='waived';assert r['independent_review_performed'] is False

def test_original_passed_review_does_not_need_waiver_fields():
    with patch.object(a,'git',side_effect=AssertionError('not needed')):
        assert a.validate_review({'result':'passed','thread_id':'actual-reviewer','turn_id':'actual-turn'},REF,'passed','REVIEW_REQUIRED')=='passed'

@pytest.mark.parametrize('name',['backend/app/services/hook_work_service.py','worker-client/requirements.txt','ops/formal_release/verify.py','../backend/app/main.py'])
def test_waiver_cannot_expand_to_business_dependencies_or_other_tools(name):
    with pytest.raises(ValueError,match='WAIVER_OUTSIDE_AUTHORIZED_SCOPE'):run(record(name),name)

def test_changed_bytes_rejected_even_with_same_candidate_label():
    with pytest.raises(ValueError,match='WAIVER_INPUT_CHANGED'):run(record(),raw=RAW+b'changed')

@pytest.mark.parametrize('field,value',[('candidate','c'*40),('scope','any_change'),('user_instruction',''),('tool_change_instruction',''),('original_source_review_turns',[])])
def test_waiver_requires_exact_candidate_scope_and_explicit_authorization(field,value):
    r=record();r['authorization'][field]=value;r['evidence_sha256']=a.digest(r['authorization'])
    with pytest.raises(ValueError,match='WAIVER_AUTHORIZATION_INVALID'):run(r)

def test_waiver_must_not_claim_independent_review():
    r=record();r['independent_review_performed']=True
    with pytest.raises(ValueError,match='REVIEW_REQUIRED'):run(r)

def test_tampered_authorization_rejected():
    r=record();r['authorization']['user_instruction']='other'
    with pytest.raises(ValueError,match='WAIVER_AUTHORIZATION_INVALID'):run(r)

def test_unlisted_input_rejected():
    r=record();r['authorization']['changed_inputs_sha256']={};r['evidence_sha256']=a.digest(r['authorization'])
    with pytest.raises(ValueError,match='WAIVER_INPUT_COVERAGE_INVALID'):run(r)

def test_explicitly_authorized_waiver_format_file_is_bound_by_hash():
    name='ops/formal_release/review_authorization.py';assert run(record(name),name)=='waived'


def test_even_approved_hash_cannot_change_runtime_in_a_version_file():
    r=record();bad=RAW+b"raise RuntimeError('unexpected runtime change')\n"
    r['authorization']['changed_inputs_sha256'][NAME]=hashlib.sha256(bad).hexdigest()
    r['evidence_sha256']=a.digest(r['authorization'])
    def git(*args):
        if args[0]=='merge-base':return b''
        if args[0]=='diff':return (NAME+'\0').encode()
        if args[0]=='ls-tree':return b'entry'
        if args[0]=='show':return RAW if args[1].startswith(BASE+':') else bad
        raise AssertionError(args)
    with patch.object(a,'git',side_effect=git),pytest.raises(ValueError,match='WAIVER_NON_METADATA_VERSION_CHANGE'):
        a.validate_review(r,REF,'passed','REVIEW_REQUIRED')
