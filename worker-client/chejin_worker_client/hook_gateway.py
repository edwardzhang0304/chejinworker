"""Fixed local routes for identity and callback registration, not a send API.

Only this gateway's local requests hold the existing WeChat action lease.
Callbacks, backend HTTP and SQLite projection do not hold that lease.
"""
from __future__ import annotations

import math
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import HTTPServer
from threading import Thread,local
from typing import Callable

from . import hook_transport, hook_read_retry, hook_memory
import uuid

from . import ui_lock
from .hook_config import HookDeployment
from .hook_inbox import HookReceiveScope
from .hook_history import HookHistoryCatalog, HookHistoryQuery, HookHistoryCapture
from .hook_process import HookProcessSnapshot, inspect_windows_process, inspect_windows_generation, inspect_windows_generation_exited
from .shared_rules import hook_contract_rules as rules


@dataclass(frozen=True)
class HookLocalResponse:
    raw_body: bytes

    @property
    def payload(self) -> dict:
        result = rules.loads(self.raw_body.decode("utf-8"))
        if not isinstance(result, dict):
            raise ValueError("HOOK_LOCAL_RESPONSE_INVALID")
        return result


class HookLocalError(RuntimeError):
    def __init__(self, code: str, *, outcome_unknown: bool = False) -> None:
        super().__init__(code)  # No upstream body, wxid, URL or credential.
        self.code = code
        self.outcome_unknown = outcome_unknown


@dataclass(frozen=True)
class HookLoginStatus:
    onlinestatus: str
    self_wxid: str | None
    process_generation: str

    @property
    def logged_in(self) -> bool:
        return self.onlinestatus == "3"


@dataclass(frozen=True)
class HookCallbackRegistration:
    scope: HookReceiveScope
    callback_url: str
    history_required: bool = True
    business_ready: bool = False


class _HistoryReadSession:
    """One capture's lease; each SQL keeps live account/catalog/response checks.

    No backend call, projection, cached identity, or physical action belongs here.
    Full component inspection happens at both lease boundaries; PID reuse is
    checked around every read. A caught read failure poisons the whole session.
    """
    def __init__(self, gateway, process, scope, lease):
        self.gateway, self.process, self.scope, self.lease = gateway, process, scope, lease
        self.closed = self.failed = self.uncertain = False
        self.deadline = time.monotonic() + 30.0
        self.api_calls = 0
        self.api_seconds = 0.0

    def check_budget(self):
        if time.monotonic() >= self.deadline:
            self.failed = True
            raise ValueError('HOOK_HISTORY_READ_BUDGET_EXCEEDED')

    @contextmanager
    def _reading(self, process, scope):
        if self.closed or self.failed or process != self.process or scope != self.scope:
            raise HookLocalError("HOOK_HISTORY_SESSION_INVALID")
        try:
            self.check_budget()
            self.lease.raise_if_lost()
            self.gateway.generation_inspector(process)
            yield self.lease
            self.check_budget()
            self.gateway.generation_inspector(process)
            self.lease.raise_if_lost()
        except BaseException:
            self.failed = True
            raise

    def history_catalog(self, process, scope):
        with self._reading(process, scope):
            return self.gateway._history_catalog(process, scope)

    def history_capture(self, process, catalog, query):
        with self._reading(process, catalog.scope) as lease:
            return self.gateway._history_capture(process, catalog, query, lease,
                                                 self.gateway.generation_inspector)


class HookGateway:
    def __init__(self, deployment: HookDeployment, *, timeout_seconds: float,
                 max_response_bytes: int, lock_timeout_seconds: float,
                 inspector: Callable[[HookDeployment], HookProcessSnapshot] = inspect_windows_process,
                 generation_inspector: Callable[[HookProcessSnapshot], None] | None = None,
                 generation_exited: Callable[[str], bool] = inspect_windows_generation_exited) -> None:
        if (type(timeout_seconds) not in {int, float} or not math.isfinite(timeout_seconds)
                or not 0 < timeout_seconds <= 60 or type(max_response_bytes) is not int
                or not 0 < max_response_bytes <= 2 * 1024 * 1024
                or type(lock_timeout_seconds) not in {int, float} or not math.isfinite(lock_timeout_seconds)
                or not 0 < lock_timeout_seconds <= 60):
            raise ValueError("HOOK_GATEWAY_LIMIT_INVALID")
        self.deployment = deployment
        self.timeout_seconds = timeout_seconds
        self.max_response_bytes = max_response_bytes
        self.lock_timeout_seconds = lock_timeout_seconds
        self.inspector = inspector
        # Injected platforms retain their inspector unless they explicitly supply
        # a separate live identity checker; never call Windows APIs in replay.
        self.generation_inspector = generation_inspector or (
            inspect_windows_generation if inspector is inspect_windows_process else self._same_process)
        self._call_context=local()
        self.generation_exited=generation_exited
        self.retry_intent=lambda: 'standalone'
        self.retry_allowed=lambda: True

    def inspect(self) -> HookProcessSnapshot:
        result = self.inspector(self.deployment)
        result.validate(self.deployment)
        return result

    def _same_process(self, expected: HookProcessSnapshot) -> None:
        if self.inspect().generation != expected.generation:
            raise HookLocalError("HOOK_PROCESS_GENERATION_CHANGED")

    @contextmanager
    def _locked(self, process: HookProcessSnapshot, step: str):
        process.validate(self.deployment)
        from .hook_active_calls import unresolved, verify_previous_generations, quarantine_details
        from .hook_voice import process_voice_call_unresolved
        # Acquire the original action lease before classifying durable calls.
        # A live owner normally has a calling/transcribing row. A contender must
        # wait for that owner, then inspect its committed outcome; only a row
        # still unresolved after acquiring the lease is abandoned or unknown.
        lease = ui_lock.acquire_ui_lock(operation_type="hook_control", owner=f"hook-{process.generation}",
            current_step=step, timeout_seconds=self.lock_timeout_seconds)
        try:
            lease.start_auto_renew()
            lease.raise_if_lost()
            self._same_process(process)
            voice_pending=process_voice_call_unresolved(process.generation)
            if voice_pending or unresolved(process.generation):
                error=HookLocalError("HOOK_PROCESS_ACTIVE_CALL_QUARANTINED")
                # Capture the actual blocking rows before releasing the lease;
                # later export-time state may already have changed.
                error.active_call_check=quarantine_details(process.generation,step,voice_pending)
                raise error
            verify_previous_generations(process.generation,self.generation_exited)
            if hook_read_retry.pending():
                hook_read_retry.gate(process.generation,self.retry_intent(), allowed=self.retry_allowed())
                if step not in hook_read_retry.READ_STEPS:
                    raise hook_read_retry.ReadRetryWait('HOOK_READ_RETRY_WAIT')
            old_generation=getattr(self._call_context,'generation',None)
            old_step=getattr(self._call_context,'step',None)
            old_process=getattr(self._call_context,'process',None)
            self._call_context.process=process
            self._call_context.step=step
            self._call_context.generation=process.generation
            try:yield lease
            finally:
                self._call_context.generation=old_generation
                self._call_context.step=old_step
                self._call_context.process=old_process
            lease.raise_if_lost()
            self._same_process(process)
        finally:
            lease.release()

    @contextmanager
    def history_session(self, process, scope, *, retry_subject=None):
        if getattr(self._call_context, 'history_reader', None) is not None:
            raise HookLocalError("HOOK_HISTORY_SESSION_INVALID")
        from .hook_active_calls import reserve, finish
        with self._locked(process, "hook_history_capture") as lease:
            reader = _HistoryReadSession(self, process, scope, lease)
            reader.retry_subject=retry_subject
            call_id = str(uuid.uuid4())
            # Persist BEFORE the first DLL read. A crash anywhere in this lease
            # leaves calling; an unknown HTTP outcome leaves uncertain. Neither
            # can expire or authorize a later action in this process generation.
            reserve(process.generation, call_id, 'history_capture')
            reader.http_session = None
            reader.call_id=call_id
            self._call_context.history_reader = reader
            try:
                try:
                    reader.http_session = hook_transport.connection(self.deployment.hook_api_port,self.timeout_seconds)
                except BaseException as exc:
                    hook_memory.record_gap('history_capture', exc, generation=process.generation,
                                           action_id=call_id, operation='hook_history_capture')
                    raise
                yield reader
                reader.check_budget()
                if reader.failed:
                    raise HookLocalError("HOOK_HISTORY_SESSION_INVALID")
            finally:
                reader.closed = True
                self._call_context.history_reader = None
                try:
                    if reader.http_session is not None:reader.http_session.close()
                finally:
                    finish(process.generation, call_id, not reader.uncertain)

    def _response(self,route,payload,*,uncertain_on_failure=False,validate_send_window=None):
        reader = getattr(self._call_context, 'history_reader', None)
        if reader is not None:
            if reader.closed or reader.failed or reader.uncertain:
                raise HookLocalError("HOOK_HISTORY_SESSION_INVALID")
            if route not in {"IsLoginStatus", "GetDBHandleAndPath", "QueryDB"}:
                reader.failed = True
                raise HookLocalError("HOOK_ROUTE_NOT_ALLOWED")
            reader.check_budget()
            started = time.perf_counter()
            reader.api_calls += 1
            try:
                return self._response_http(route,payload,uncertain_on_failure=uncertain_on_failure)
            except BaseException as exc:
                reader.failed = True
                reader.uncertain = (not getattr(exc, '_hook_request_not_attempted', False)
                    and (not isinstance(exc, HookLocalError) or self._unfinished(exc)))
                if isinstance(exc,HookLocalError):
                    try:
                        self._read_failure(route,payload,exc)
                    except hook_read_retry.ReadRetryWait:
                        raise
                    except BaseException:
                        reader.uncertain = True
                        raise
                raise
            finally:
                reader.api_seconds += time.perf_counter() - started
        generation=getattr(self._call_context,'generation',None)
        if generation is None:
            return self._response_http(route,payload,uncertain_on_failure=uncertain_on_failure,validate_send_window=validate_send_window)
        from .hook_active_calls import reserve,finish
        call_id=str(uuid.uuid4())
        reserve(generation,call_id,route)
        old_action_id = getattr(self._call_context, 'action_id', None)
        self._call_context.action_id=call_id
        try:
            try:
                result=self._response_http(route,payload,uncertain_on_failure=uncertain_on_failure,validate_send_window=validate_send_window)
            except HookLocalError as exc:
                # Persist the retry budget before releasing the call barrier. A
                # crash or failed journal commit can only retain isolation, never
                # create an uncounted retry on the next Worker start.
                try:
                    self._read_failure(route,payload,exc)
                except hook_read_retry.ReadRetryWait:
                    finish(generation,call_id,True)
                    raise
                except BaseException:
                    finish(generation,call_id,False)
                    raise
                finish(generation,call_id,not self._unfinished(exc))
                raise
            except BaseException as exc:
                finish(generation,call_id,bool(getattr(exc, '_hook_request_not_attempted', False)))
                raise
            finish(generation,call_id,True)
            return result
        finally:
            self._call_context.action_id = old_action_id

    @staticmethod
    def _unfinished(error):
        if getattr(error, '_hook_request_not_attempted', False):return False
        return error.outcome_unknown or getattr(error,'delivery',None)=='unknown' or (error.code == 'HOOK_LOCAL_TRANSPORT_FAILED'
            and getattr(error,'delivery',None) != 'not_sent')

    def _read_failure(self,route,payload,error):
        if getattr(error, '_hook_request_not_attempted', False):return
        if (getattr(error,'delivery',None)=='not_sent'
                and getattr(self._call_context,'step',None) in hook_read_retry.READ_STEPS):
            reader=getattr(self._call_context,'history_reader',None)
            subject=getattr(reader,'retry_subject',None) if route=='QueryDB' else None
            hook_read_retry.failed(self._call_context.generation,self.retry_intent(),route,
                subject if subject is not None else payload,
                scope_key=hook_read_retry.fingerprint(route,subject) if subject is not None else None,
                transport_event_id=error.transport_event_id)

    def _response_http(self, route: str, payload: dict, *, uncertain_on_failure: bool = False, validate_send_window=None) -> HookLocalResponse:
        if route not in {"IsLoginStatus", "ConfigureMsgReciveFullURL", "GetDBHandleAndPath", "QueryDB", "SendTextMsg", "GetFriendAndChatRoomList", "Voice2Text", *hook_memory.DIAGNOSTIC_ROUTES}:
            raise HookLocalError("HOOK_ROUTE_NOT_ALLOWED")
        if route in hook_memory.DIAGNOSTIC_ROUTES and (
                getattr(self._call_context, 'step', None) != 'hook_memory_probe'
                or getattr(self._call_context, 'generation', None) is None or payload != {}):
            raise HookLocalError("HOOK_MEMORY_PROBE_NOT_AUTHORIZED")
        reader = getattr(self._call_context,'history_reader',None)
        conn = None
        request_evidence = {}
        try:
            try:
                conn = reader.http_session if reader else hook_transport.connection(self.deployment.hook_api_port,self.timeout_seconds)
                generation = getattr(self._call_context,'generation',None)
                action_id = reader.call_id if reader else getattr(self._call_context,'action_id',None)
                process = getattr(self._call_context, 'process', None)
                memory_before = hook_memory.sample_pair(process)
                request_evidence={'request_sha256':hook_read_retry.fingerprint(route,payload),
                                  'operation':getattr(self._call_context,'step',None)}
                event_id = hook_read_retry.record_transport(generation, action_id, route, {
                    **request_evidence, 'phase': 'in_flight', 'delivery': 'unknown',
                    'memory': {'schema': 1, 'before': memory_before, 'after': None,
                               'delta_bytes': None, 'attribution': 'process_net_change_not_dll_allocation',
                               'peak_measured': False, 'delayed_release_measured': False}})
            except BaseException as exc:
                # No transport invocation occurred. Keep the original exception
                # and record a gap independently; never invent a DLL unknown.
                exc._hook_request_not_attempted = True
                hook_memory.record_gap(route, exc,
                    generation=getattr(self._call_context, 'generation', None),
                    action_id=reader.call_id if reader else getattr(self._call_context, 'action_id', None),
                    operation=getattr(self._call_context, 'step', None),
                    request_sha256=request_evidence.get('request_sha256'))
                raise
            if validate_send_window is None:
                raw,evidence=hook_transport.post(conn,route,payload,self.max_response_bytes)
            else:
                raw,evidence=hook_transport.post(conn,route,payload,self.max_response_bytes,
                                                validate_send_window=validate_send_window)
            evidence.update(request_evidence, phase='finished')
            evidence['memory'] = hook_memory.comparison(memory_before, hook_memory.sample_pair(process))
            if route in hook_memory.DIAGNOSTIC_ROUTES:
                evidence['dll_diagnostic'] = hook_memory.provider_summary(route, raw)
            hook_read_retry.complete_transport(event_id, evidence)
            result=HookLocalResponse(raw)
            _=result.payload
            if route!='QueryDB' or getattr(reader,'retry_subject',None) is None:
                hook_read_retry.succeeded(generation,route,payload)
            return result
        except hook_transport.TransportFailure as exc:
            exc.evidence.update(request_evidence, phase='finished')
            exc.evidence['memory'] = hook_memory.comparison(memory_before, hook_memory.sample_pair(process))
            if route in hook_memory.DIAGNOSTIC_ROUTES:
                exc.evidence['dll_diagnostic'] = {'status': 'response_unavailable',
                    'allocation_bytes_known': False}
            hook_read_retry.complete_transport(event_id, exc.evidence)
            error=HookLocalError(exc.code,outcome_unknown=uncertain_on_failure and exc.evidence['delivery']!='not_sent')
            if exc.evidence.get('stage')=='send_permit' and exc.evidence.get('request_started') is False:
                error.pre_dispatch_error=exc.__cause__
            error.operation=route
            error.delivery=exc.evidence['delivery']
            error.transport_event_id=event_id
            error.transport_kind=exc.evidence.get('transport_kind')
            raise error from None
        except (ValueError,RecursionError) as exc:
            if getattr(exc, '_hook_request_not_attempted', False):raise
            raise HookLocalError('HOOK_LOCAL_RESPONSE_INVALID',outcome_unknown=uncertain_on_failure) from None
        finally:
            if reader is None and conn is not None:conn.close()

    def _post(self, route: str, payload: dict, *, uncertain_on_failure: bool = False) -> dict:
        return self._response(route, payload, uncertain_on_failure=uncertain_on_failure).payload

    def _login(self, process: HookProcessSnapshot) -> HookLoginStatus:
        response = self._post("IsLoginStatus", {})
        status = response.get("onlinestatus")
        wxid = response.get("selfwxid")
        status_valid = isinstance(status, str) and status in {"0", "1", "2", "3"}
        identity_valid = rules.wxid(wxid)
        if not status_valid or status == "3" and not identity_valid:
            error = HookLocalError("HOOK_LOGIN_RESPONSE_INVALID" if not status_valid else "HOOK_LOGIN_IDENTITY_MISSING")
            error.operation = "IsLoginStatus"
            error.diagnostic_details = {
                "status_is_string": isinstance(status, str), "status_valid": status_valid,
                "account_present": "selfwxid" in response, "account_is_string": isinstance(wxid, str),
                "account_length": len(wxid) if isinstance(wxid, str) else None,
                "account_has_outer_spaces": wxid != wxid.strip() if isinstance(wxid, str) else None,
                "account_matches_rule": identity_valid,
            }
            raise error
        wxid = wxid if status == "3" else None
        return HookLoginStatus(status, wxid, process.generation)

    def login_status(self, process: HookProcessSnapshot) -> HookLoginStatus:
        with self._locked(process, "hook_login_check"):
            return self._login(process)

    def memory_diagnostic(self, process, route, *, operator_requested=False):
        """Explicit engineering probe only; never invoked by polling or export.

        Use the same identity, lease and durable unknown-call barrier as other
        DLL calls. A timeout must not authorize a second overlapping probe.
        """
        if route not in hook_memory.DIAGNOSTIC_ROUTES or operator_requested is not True:
            raise HookLocalError("HOOK_MEMORY_PROBE_NOT_AUTHORIZED")
        with self._locked(process, "hook_memory_probe"):
            response = self._response(route, {}, uncertain_on_failure=True)
            return hook_memory.provider_summary(route, response.raw_body)

    def register_callback(self, process: HookProcessSnapshot, scope: HookReceiveScope,
                          receiver: HTTPServer, receiver_thread: Thread) -> HookCallbackRegistration:
        if (scope.process_generation != process.generation or scope.hook_api_port != self.deployment.hook_api_port
                or getattr(receiver, "hook_receive_scope", None) != scope
                or receiver.server_address != ("127.0.0.1", self.deployment.receiver_port)
                or receiver.fileno() < 0 or not receiver_thread.is_alive()):
            raise HookLocalError("HOOK_RECEIVER_NOT_READY")
        with self._locked(process, "hook_callback_register") as lease:
            identity = self._login(process)
            if not identity.logged_in or identity.self_wxid != scope.self_wxid:
                raise HookLocalError("HOOK_CALLBACK_ACCOUNT_MISMATCH")
            lease.raise_if_lost()
            self._same_process(process)
            response = self._post("ConfigureMsgReciveFullURL", {"RecvType": 1,
                "CallBackURL": self.deployment.callback_url}, uncertain_on_failure=True)
            if (type(response.get("code")) is not int or response["code"] != 0
                    or response.get("CallBackURL") != self.deployment.callback_url
                    or type(response.get("RecvType")) is not int or response["RecvType"] != 1):
                raise HookLocalError("HOOK_CALLBACK_REGISTRATION_UNCONFIRMED", outcome_unknown=True)
            lease.raise_if_lost()
            self._same_process(process)
            identity = self._login(process)
            if not identity.logged_in or identity.self_wxid != scope.self_wxid:
                raise HookLocalError("HOOK_CALLBACK_ACCOUNT_CHANGED", outcome_unknown=True)
            if receiver.fileno() < 0 or not receiver_thread.is_alive():
                raise HookLocalError("HOOK_RECEIVER_STOPPED", outcome_unknown=True)
            return HookCallbackRegistration(scope, self.deployment.callback_url)


    def _history_identity(self, process: HookProcessSnapshot, scope: HookReceiveScope) -> None:
        if scope.process_generation != process.generation or scope.hook_api_port != self.deployment.hook_api_port:
            raise HookLocalError("HOOK_HISTORY_INSTANCE_MISMATCH")
        login = self._login(process)
        if not login.logged_in or login.self_wxid != scope.self_wxid:
            raise HookLocalError("HOOK_HISTORY_ACCOUNT_MISMATCH")

    def history_catalog(self, process: HookProcessSnapshot, scope: HookReceiveScope) -> HookHistoryCatalog:
        with self._locked(process, "hook_history_catalog"):
            return self._history_catalog(process, scope)

    def _history_catalog(self, process, scope):
        self._history_identity(process, scope)
        catalog = HookHistoryCatalog.capture(scope, self._post("GetDBHandleAndPath", {}))
        self._history_identity(process, scope)
        return catalog

    def history_read(self, process: HookProcessSnapshot, catalog: HookHistoryCatalog,
                     query: HookHistoryQuery) -> dict:
        return self.history_capture(process, catalog, query).payload

    def history_capture(self, process: HookProcessSnapshot, catalog: HookHistoryCatalog,
                        query: HookHistoryQuery) -> HookHistoryCapture:
        """Only validated local templates; callers must persist before advancing."""
        if not isinstance(catalog, HookHistoryCatalog) or not isinstance(query, HookHistoryQuery):
            raise HookLocalError("HOOK_HISTORY_QUERY_INVALID")
        query.validate_scope(catalog)
        with self._locked(process, "hook_history_read") as lease:
            return self._history_capture(process, catalog, query, lease, self._same_process)

    def _history_capture(self, process, catalog, query, lease, process_check):
        if not isinstance(catalog, HookHistoryCatalog) or not isinstance(query, HookHistoryQuery):
            raise HookLocalError("HOOK_HISTORY_QUERY_INVALID")
        query.validate_scope(catalog)
        self._history_identity(process, catalog.scope)
        before = HookHistoryCatalog.capture(catalog.scope, self._post("GetDBHandleAndPath", {}))
        if before != catalog:
            raise HookLocalError("HOOK_HISTORY_CATALOG_CHANGED")
        lease.raise_if_lost()
        process_check(process)
        query_started = time.monotonic()
        response = self._response("QueryDB", query.payload())
        from .performance_evidence import emit
        emit('history', name='history_reads', count=1, bytes=len(response.raw_body),
             duration_ms=(time.monotonic()-query_started)*1000)
        after = HookHistoryCatalog.capture(catalog.scope, self._post("GetDBHandleAndPath", {}))
        if after != catalog:
            raise HookLocalError("HOOK_HISTORY_CATALOG_CHANGED")
        self._history_identity(process, catalog.scope)
        return HookHistoryCapture(catalog, query, response.raw_body)


    def send_text_once(self,process,scope,permit,expected_barrier,barrier,begin,mark_trigger,record_result):
        from .hook_sender import NativeSendPermit
        if not isinstance(permit,NativeSendPermit):raise HookLocalError('HOOK_SEND_PERMIT_INVALID')
        permit.validate_scope(process,scope)
        with self._locked(process,'hook_send_text') as lease:
            self._history_identity(process,scope)
            if barrier()!=expected_barrier:raise HookLocalError('HOOK_SEND_NEW_OBSERVATION')
            begin()
            lease.raise_if_lost()
            self._history_identity(process,scope)
            permit.validate_scope(process,scope)
            if barrier()!=expected_barrier:raise HookLocalError('HOOK_SEND_NEW_OBSERVATION')
            mark_trigger()
            # The sender's durable outer call belongs to this same lease. Keep
            # response/unknown-result recording inside it so another health
            # check cannot mistake a live sender's bookkeeping for abandonment.
            try:
                response=self._response('SendTextMsg',{'toid':permit.peer_wxid,'msg':permit.reply_text},
                                        uncertain_on_failure=True,validate_send_window=permit.validate_send_window)
            except HookLocalError as exc:
                return record_result(None,exc)
            return record_result(response,None)

    def friend_list(self,process,scope):
        with self._locked(process,'hook_formal_friend_read'):
            self._history_identity(process,scope)
            result=self._response('GetFriendAndChatRoomList',{'type':'1'})
            self._history_identity(process,scope)
            return result
