import csv
import io
import os
import re
from datetime import datetime, timezone
from urllib.parse import quote, unquote
from uuid import uuid4

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from fastapi import Depends, FastAPI, Header, UploadFile
from fastapi.responses import JSONResponse

BUCKET = "docvault"
PDF = "application/pdf"
URL_TTL = 3600
API_KEY_PATTERN = re.compile(r"[A-Za-z0-9_-]+")
MISSING_OBJECT = {"404", "NoSuchKey", "NotFound", "NoSuchVersion"}

app = FastAPI(title="DocVault")


def make_s3_client(endpoint):
    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        region_name="us-east-1",
        aws_access_key_id=os.getenv("AWS_ACCESS_KEY_ID", "minioadmin"),
        aws_secret_access_key=os.getenv("AWS_SECRET_ACCESS_KEY", "minioadmin"),
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
    )


s3_endpoint = os.getenv("S3_ENDPOINT", "http://localhost:9000")
s3 = make_s3_client(s3_endpoint)
public_s3 = make_s3_client(os.getenv("S3_PUBLIC_ENDPOINT", s3_endpoint))


class ApiError(Exception):
    def __init__(self, status, code):
        self.status = status
        self.code = code


@app.exception_handler(ApiError)
async def respond_with_error(_request, error):
    return JSONResponse({"error": error.code}, status_code=error.status)


def require_api_key(x_api_key: str | None = Header(default=None)):
    if not x_api_key or not API_KEY_PATTERN.fullmatch(x_api_key):
        raise ApiError(401, "UNAUTHORIZED")
    return x_api_key


def originals_prefix(owner):
    return f"docs/{owner}/originals/"


def list_objects(prefix=""):
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=BUCKET, Prefix=prefix):
        yield from page.get("Contents", [])


def head_object(key):
    try:
        return s3.head_object(Bucket=BUCKET, Key=key)
    except ClientError as error:
        if error.response["Error"]["Code"] in MISSING_OBJECT:
            return None
        raise


@app.post("/api/v1/documents", status_code=201)
def upload_document(file: UploadFile, owner: str = Depends(require_api_key)):
    filename = file.filename or ""
    if file.content_type != PDF or not filename.lower().endswith(".pdf"):
        raise ApiError(415, "UNSUPPORTED_FORMAT")

    doc_id = str(uuid4())
    metadata = {"owner": owner, "filename": filename, "content-type": PDF}
    if not (filename.isascii() and filename.isprintable()):
        metadata["filename"] = quote(filename)
        metadata["filename-encoding"] = "percent"

    s3.upload_fileobj(
        file.file,
        BUCKET,
        originals_prefix(owner) + doc_id + ".pdf",
        ExtraArgs={
            "ContentType": PDF,
            "Metadata": metadata,
            "Tagging": "type=original&visibility=private",
        },
    )
    return {"doc_id": doc_id, "filename": filename}


@app.get("/api/v1/documents")
def get_documents(owner: str = Depends(require_api_key)):
    prefix = originals_prefix(owner)
    documents = []
    for obj in list_objects(prefix):
        key = obj["Key"]
        suffix = key.removeprefix(prefix)
        if "/" in suffix or not suffix.endswith(".pdf"):
            continue
        details = head_object(key)
        if details is None:
            continue
        metadata = details.get("Metadata", {})
        filename = metadata.get("filename", suffix)
        if metadata.get("filename-encoding") == "percent":
            filename = unquote(filename)
        documents.append({
            "doc_id": suffix.removesuffix(".pdf"),
            "filename": filename,
            "size": details["ContentLength"],
            "uploaded_at": details["LastModified"].isoformat(),
        })
    return {"documents": documents}


@app.get("/api/v1/documents/{doc_id}/url")
def get_download_url(doc_id: str, owner: str = Depends(require_api_key)):
    if not API_KEY_PATTERN.fullmatch(doc_id):
        raise ApiError(404, "NOT_FOUND")
    key = originals_prefix(owner) + doc_id + ".pdf"
    details = head_object(key)
    if details is None:
        raise ApiError(404, "NOT_FOUND")
    if details.get("Metadata", {}).get("owner") != owner:
        raise ApiError(403, "FORBIDDEN")

    url = public_s3.generate_presigned_url(
        "get_object", Params={"Bucket": BUCKET, "Key": key}, ExpiresIn=URL_TTL
    )
    return {"url": url, "expires_in": URL_TTL}


@app.post("/api/v1/analytics/rebuild")
def rebuild_analytics(_owner: str = Depends(require_api_key)):
    report = io.StringIO(newline="")
    writer = csv.writer(report)
    writer.writerow(("owner", "type", "size_bytes"))

    for obj in list_objects():
        key = obj["Key"]
        details = head_object(key)
        if details is None:
            continue
        version = {"VersionId": details["VersionId"]} if "VersionId" in details else {}
        try:
            tags = s3.get_object_tagging(Bucket=BUCKET, Key=key, **version)["TagSet"]
        except ClientError as error:
            if error.response["Error"]["Code"] in MISSING_OBJECT:
                continue
            raise
        object_type = next((tag["Value"] for tag in tags if tag["Key"] == "type"), "")
        segments = key.split("/")
        prefix_owner = segments[1] if len(segments) >= 3 and segments[0] == "docs" else ""
        owner = details.get("Metadata", {}).get("owner") or prefix_owner
        writer.writerow((owner, object_type, details["ContentLength"]))

    date = datetime.now(timezone.utc).date()
    key = f"analytics/{date}/audit_report.csv"
    s3.put_object(
        Bucket=BUCKET, Key=key, Body=report.getvalue().encode(), ContentType="text/csv"
    )
    return {"status": "ok", "key": key}
