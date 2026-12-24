"""Storage initialisation reads bucket metadata and never writes."""

from unittest.mock import MagicMock

import pytest

from app.modules.documents.services.storage_service import FirebaseStorageService


@pytest.mark.asyncio
async def test_access_check_reads_metadata_and_writes_nothing() -> None:
    service = FirebaseStorageService()
    service.bucket = MagicMock()

    await service._test_bucket_access()

    service.bucket.reload.assert_called_once_with()
    service.bucket.blob.assert_not_called()


@pytest.mark.asyncio
async def test_unreachable_bucket_is_reported() -> None:
    service = FirebaseStorageService()
    service.bucket = MagicMock()
    service.bucket.reload.side_effect = RuntimeError("403 billing disabled")

    with pytest.raises(Exception, match="Bucket access test failed: 403 billing disabled"):
        await service._test_bucket_access()
