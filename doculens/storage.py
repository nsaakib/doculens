from contextlib import contextmanager
import os
from pathlib import Path
import re
from uuid import uuid4


class OriginalFiles:
    """Store originals on disk or use disk as a cache for a private S3 bucket."""

    def __init__(self, directory, schema):
        self.directory = Path(directory)
        self.bucket = os.getenv("DOCULENS_S3_BUCKET", "").strip()
        self.prefix = f"doculens/{schema}/"
        self.client = None
        if not self.bucket:
            if os.getenv("DOCULENS_REQUIRE_OBJECT_STORAGE") == "1":
                raise ValueError("DOCULENS_S3_BUCKET is required on this deployment")
            return

        import boto3
        from boto3.exceptions import S3UploadFailedError
        from boto3.s3.transfer import TransferConfig
        from botocore.config import Config
        from botocore.exceptions import BotoCoreError, ClientError
        from filelock import FileLock, Timeout

        self.lock = FileLock
        self.lock_timeout = Timeout
        self.remote_errors = (BotoCoreError, ClientError, S3UploadFailedError)
        self.transfer = TransferConfig(use_threads=False)
        access_key = os.getenv("DOCULENS_S3_ACCESS_KEY_ID", "")
        secret = os.getenv("DOCULENS_S3_SECRET_ACCESS_KEY", "")
        region = os.getenv("DOCULENS_S3_REGION", "")
        if not all((access_key, secret, region)):
            raise ValueError("Configure DOCULENS_S3_ACCESS_KEY_ID, DOCULENS_S3_SECRET_ACCESS_KEY and DOCULENS_S3_REGION")
        self.cache_limit = max(128, int(os.getenv("DOCULENS_CACHE_MB", "256"))) * 1024 ** 2
        self.client = boto3.client(
            "s3", endpoint_url=os.getenv("DOCULENS_S3_ENDPOINT_URL") or None, region_name=region,
            aws_access_key_id=access_key, aws_secret_access_key=secret,
            config=Config(
                connect_timeout=8, read_timeout=45, retries={"max_attempts": 3, "mode": "standard"},
                s3={"addressing_style": "path"}, request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
            ),
        )

    def path(self, document_id, kind):
        return self.directory / f"{document_id}.{kind}"

    def publish(self, staged, document_id, kind):
        target = self.path(document_id, kind)
        if self.client is None:
            staged.replace(target)
            return
        try:
            self.client.upload_file(str(staged), self.bucket, self.prefix + target.name, Config=self.transfer)
        except self.remote_errors as exc:
            raise OSError("Could not persist the original in object storage") from exc
        try:
            staged.replace(target)
        except OSError:
            return  # The durable copy is already available to processing workers.
        self.prune()

    def discard(self, document_id, kind):
        target = self.path(document_id, kind)
        if self.client is not None:
            try:
                self.client.delete_object(Bucket=self.bucket, Key=self.prefix + target.name)
            except self.remote_errors as exc:
                raise OSError("Could not remove a redundant object") from exc
        target.unlink(missing_ok=True)

    @contextmanager
    def materialize(self, document_id, kind):
        target = self.path(document_id, kind)
        if self.client is None:
            yield target
            return
        try:
            with self.lock(str(target) + ".lock", timeout=120):
                if not target.is_file():
                    part = self.directory / (uuid4().hex + ".part")
                    try:
                        self.client.download_file(self.bucket, self.prefix + target.name, str(part), Config=self.transfer)
                        part.replace(target)
                    except self.remote_errors as exc:
                        raise OSError("Could not load the original from object storage") from exc
                    finally:
                        part.unlink(missing_ok=True)
                target.touch(exist_ok=True)
                yield target
        except self.lock_timeout as exc:
            raise OSError("Original file cache is busy") from exc
        finally:
            self.prune()

    def prune(self):
        files = []
        for candidate in self.directory.iterdir():
            if not re.fullmatch(r"[a-f0-9]{32}\.[a-z0-9]+", candidate.name):
                continue
            try:
                stat = candidate.stat()
                files.append((stat.st_mtime, stat.st_size, candidate))
            except FileNotFoundError:
                continue
        size = sum(item[1] for item in files)
        for _, length, target in sorted(files):
            if size <= self.cache_limit:
                break
            try:
                with self.lock(str(target) + ".lock", timeout=0):
                    target.unlink(missing_ok=True)
                    size -= length
            except (self.lock_timeout, OSError):
                continue
