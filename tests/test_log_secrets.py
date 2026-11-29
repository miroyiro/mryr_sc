"""httpx 요청 로그(INFO, 전체 URL)에 키가 남지 않는지 — 컬렉터 모듈 하나만 import 한 깨끗한 프로세스에서 확인.

같은 pytest 프로세스에서 보면 다른 테스트가 먼저 import 한 모듈의 로거 설정이 남아 있어
결과가 테스트 순서에 따라 달라진다 → 서브프로세스로 띄워 '그 컬렉터만 쓰는 서버'와 같은 상태로 본다.
키를 일부러 쿼리에 실어 보내고(KOPIS service=, TMDB v3 api_key= 와 같은 모양), 출력 전체에 키가 없어야 한다.
"""
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
FAKE = "FAKE-SECRET-KEY-9f8e7d"

SCRIPT = r'''
import asyncio, logging, sys
from types import SimpleNamespace
logging.basicConfig(level=logging.INFO, stream=sys.stdout, format="%(name)s %(levelname)s %(message)s")
import importlib
import httpx
module, cls_name, fake = sys.argv[1], sys.argv[2], sys.argv[3]
cls = getattr(importlib.import_module(module), cls_name)     # 이 컬렉터 모듈만 import
from src.collectors import base_api_collector

async def _no_sleep(_):
    return None
base_api_collector._sleep = _no_sleep
calls = []

def handler(req):
    calls.append(1)
    return httpx.Response(503) if len(calls) == 1 else httpx.Response(200, text="<ok/>")

async def run():
    src = SimpleNamespace(name="log-" + cls_name, base_url=None, cfg=lambda k, d=None: {"delay_ms": 0}.get(k, d))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await cls(src, client=client).get("http://api.example.test/v1/thing", params={"service": fake})
asyncio.run(run())
assert len(calls) == 2
'''


@pytest.mark.parametrize("module, cls_name", [
    ("src.collectors.api.kopis", "KopisCollector"),
    ("src.collectors.api.tmdb", "TmdbCollector"),
    ("src.collectors.api.x", "XCollector"),
    ("src.collectors.api.anissia", "AnissiaCollector"),
])
def test_key_not_in_httpx_logs_in_fresh_process(module, cls_name):
    proc = subprocess.run([sys.executable, "-c", SCRIPT, module, cls_name, FAKE],
                          cwd=ROOT, capture_output=True, text=True, timeout=60)
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out
    assert "retry" in out          # 로그 캡처가 실제로 동작함 (빈 출력으로 통과하는 것 방지)
    assert FAKE not in out, out
