"""Bounded allocation transport must not forward private proof elsewhere."""
import io
import json
from unittest.mock import MagicMock
import pytest
from chejin_worker_client import hook_rdv_setup as setup

@pytest.mark.parametrize('status,body,error', [
    (200, {'code':'OK','data':{'rdv':'12345678'}}, None),
    (302, {'code':'OK','data':{}}, 'ALLOCATION_FAILED'),
    (403, {'code':'DENIED'}, 'ALLOCATION_FAILED'),
    (200, {'code':'OK'}, 'ALLOCATION_UNAVAILABLE'),
    (200, b'broken-json', 'ALLOCATION_UNAVAILABLE'),
    (200, b' '*8193, 'RESPONSE_TOO_LARGE'),
])
def test_transport_bounded_and_no_redirect_or_environment_proxy(monkeypatch,status,body,error):
    session=MagicMock();session.__enter__.return_value=session
    response=MagicMock();response.__enter__.return_value=response
    response.status_code=status
    source=io.BytesIO(body if isinstance(body,bytes) else json.dumps(body).encode())
    response.raw.read.side_effect=lambda size,decode_content:source.read(size)
    session.post.return_value=response
    monkeypatch.setattr(setup.requests,'Session',lambda:session)
    headers={'X-Installation-Proof':'synthetic-proof'}
    if error:
        with pytest.raises(ValueError,match=error):setup.request_json('http://127.0.0.1/synthetic',headers,{})
    else:
        assert setup.request_json('http://127.0.0.1/synthetic',headers,{})=={'rdv':'12345678'}
    assert session.trust_env is False
    assert session.post.call_args.kwargs=={'headers':headers,'json':{},'timeout':(5,15),'allow_redirects':False,'stream':True}
    response.raw.read.assert_called_once_with(8193,decode_content=True)
    response.__exit__.assert_called_once()
