"""File-backed replacement for the HTTP transport in an isolated test Brain process."""

import io
import os
import time
from pathlib import Path
from urllib.error import HTTPError
from uuid import uuid4

from app.services.ai_adapter import RealOmniAutoAIEngineAdapter
from app.services.ai_provider_worker import main


def local_response(request, **kwargs):
    folder = Path(os.environ["TEST_RULE_SWITCH_WIRES"])
    pending = folder / uuid4().hex
    pending.write_bytes(request.data)
    pending.rename(pending.with_suffix(".wire"))
    response = pending.with_suffix(".reply")
    deadline = time.monotonic() + 10
    while not response.exists():
        if time.monotonic() >= deadline:
            raise TimeoutError("local model did not answer")
        time.sleep(0.01)
    body = response.read_bytes()
    if body == b"503":
        raise HTTPError(request.full_url, 503, "local retry", {}, io.BytesIO(b"{}"))
    return io.BytesIO(body)


if __name__ == "__main__":
    RealOmniAutoAIEngineAdapter._load_brain()
    from apps.wechat_ai_customer_service import llm_config

    llm_config.llm_urlopen = local_response
    raise SystemExit(main())
