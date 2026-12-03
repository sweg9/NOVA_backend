"""Puts each sealed photo in S3 under its `photo_id`, as it is (C-05; wiki: Hub messages > Sealed photos).

The server cannot open a photo: what it stores is the sealed JSON the hub sent (the KMS-encrypted data key,
the nonce, the AES-256-GCM ciphertext and the size), at `photos/<photo_id>.json`. Only the attested enclave
can get the key that opens it. The run log names a photo only by `photo_id` (L-07).

Storing never holds up a request: the gateway starts it beside the enclave call, and a failed upload is
logged and dropped. The request itself, and so the safety gate (C-04), does not depend on S3.
"""

import asyncio
import logging
from collections.abc import Callable
from typing import Any, Protocol

from backend.common.messages import Envelope, Sealed

log = logging.getLogger(__name__)
PREFIX = "photos/"


def sealed_photos(msg: Envelope) -> list[Sealed]:
    """Every sealed photo in a request to the enclave: `recognize`, `refind` and `people` carry one,
    `check` its before and after photos; `decide` none."""
    p = msg.payload
    raw: list[Any] = []
    if isinstance(p.get("photo"), dict):
        raw.append(p["photo"])
    for key in ("before", "after"):
        if isinstance(p.get(key), list):
            raw.extend(x for x in p[key] if isinstance(x, dict))
    return [Sealed.model_validate(x) for x in raw]


class PhotoStore(Protocol):
    async def keep(self, msg: Envelope) -> int: ...


class NoStore:
    """No bucket set (`s3_bucket: null`, outside AWS): nothing is stored."""

    async def keep(self, msg: Envelope) -> int:
        return 0


def s3_client(region: str):
    import boto3  # the instance role gives the credentials on EC2

    return boto3.client("s3", region_name=region)


class S3Store:
    def __init__(self, bucket: str, region: str, client: Callable[[str], Any] = s3_client):
        self.bucket, self.region = bucket, region
        self._make = client
        self._client: Any = None

    def _put(self, photo: Sealed) -> None:
        if self._client is None:
            self._client = self._make(self.region)
        self._client.put_object(
            Bucket=self.bucket,
            Key=f"{PREFIX}{photo.photo_id}.json",
            Body=photo.model_dump_json().encode(),
            ContentType="application/json",
        )

    async def keep(self, msg: Envelope) -> int:
        """Stores the request's photos; returns how many were stored. Never raises."""
        stored = 0
        for photo in sealed_photos(msg):
            try:
                await asyncio.to_thread(self._put, photo)
                stored += 1
            except Exception as e:  # S3 is a record, not a step of the run
                log.warning("could not store photo %s in S3: %s", photo.photo_id, type(e).__name__)
        return stored


def make_store(bucket: str | None, region: str) -> PhotoStore:
    return S3Store(bucket, region) if bucket else NoStore()
