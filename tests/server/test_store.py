"""store.py: the server keeps each sealed photo in S3 as it is, beside the enclave call (C-05, C-04)."""

import asyncio
import json
from datetime import UTC, datetime

import pytest

from backend.common.messages import Envelope
from backend.server.hub_gateway import HubGateway
from backend.server.store import NoStore, S3Store, make_store, sealed_photos
from tests.conftest import sealed


def env(type_, payload, run_id=None):
    return Envelope(type=type_, id="m-h-1", run_id=run_id, sent_at=datetime.now(UTC), payload=payload)


CHECK = {
    "purpose": "map",
    "before": [sealed("ph_b")],
    "after": [sealed("ph_a1"), sealed("ph_a2")],
    "device_box": None,
    "device_type": None,
    "action": None,
}
PEOPLE = {"photo": sealed("ph_p"), "work_area": [0.4, 0.2, 0.6, 0.6]}


class FakeS3:
    def __init__(self, fail=False):
        self.puts, self.fail = [], fail

    def put_object(self, **kw):
        if self.fail:
            raise RuntimeError("AccessDenied")
        self.puts.append(kw)


def test_every_photo_of_a_request_is_found():
    assert [p.photo_id for p in sealed_photos(env("check", CHECK))] == ["ph_b", "ph_a1", "ph_a2"]
    assert [p.photo_id for p in sealed_photos(env("people", PEOPLE))] == ["ph_p"]


@pytest.mark.fr("FR-10")
def test_a_photo_is_stored_sealed_under_its_id():
    s3 = FakeS3()
    store = S3Store("nova-photos", "ap-northeast-2", client=lambda region: s3)
    assert asyncio.run(store.keep(env("people", PEOPLE))) == 1
    put = s3.puts[0]
    assert (put["Bucket"], put["Key"], put["ContentType"]) == ("nova-photos", "photos/ph_p.json", "application/json")
    assert json.loads(put["Body"]) == sealed("ph_p")  # the ciphertext as the hub sent it, never opened


def test_a_failed_upload_is_dropped_not_raised():
    store = S3Store("b", "r", client=lambda region: FakeS3(fail=True))
    assert asyncio.run(store.keep(env("check", CHECK))) == 0


def test_no_bucket_stores_nothing():
    assert isinstance(make_store(None, "ap-northeast-2"), NoStore)
    assert isinstance(make_store("nova-photos", "ap-northeast-2"), S3Store)


class SlowStore:
    def __init__(self):
        self.started = asyncio.Event()

    async def keep(self, msg):
        self.started.set()
        await asyncio.sleep(10)


class Enclave:
    async def ask(self, request):
        return "answer"


@pytest.mark.fr("FR-10")
def test_storing_never_holds_up_the_enclave_answer():
    async def go():
        store = SlowStore()
        gw = HubGateway(Enclave(), None, 5, 2, store=store)
        answer = await asyncio.wait_for(gw.handle(env("people", PEOPLE)), 1)
        assert answer == "answer" and store.started.is_set()
        for t in gw._storing:
            t.cancel()

    asyncio.run(go())
