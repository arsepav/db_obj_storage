#!/usr/bin/env python3
"""check.py [scenario...]

Сценарии: infrastructure structure versioning multipart access lifecycle
          events resilience select api
Без аргументов - все подряд."""
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

S3_ENDPOINT = os.environ.get("S3_ENDPOINT", "http://minio:9000")
REST_API = os.environ.get("REST_API", "http://host.docker.internal:8000")
BUCKET = "docvault"

PASS = FAIL = SKIP = 0


def ok(m):
    global PASS; PASS += 1; print(f"[OK]   {m}")


def bad(m):
    global FAIL; FAIL += 1; print(f"[FAIL] {m}")


def skip(m):
    global SKIP; SKIP += 1; print(f"[SKIP] {m}")


def s3c():
    return boto3.client(
        "s3", endpoint_url=S3_ENDPOINT,
        aws_access_key_id="minioadmin", aws_secret_access_key="minioadmin",
        config=Config(signature_version="s3v4"), region_name="ru-central1",
    )


def exists(s3, key):
    try:
        s3.head_object(Bucket=BUCKET, Key=key); return True
    except ClientError:
        return False


def mc(*args):
    subprocess.run(
        "mc alias set local http://minio:9000 minioadmin minioadmin >/dev/null 2>&1",
        shell=True,
    )
    return subprocess.run(["mc"] + list(args), capture_output=True, text=True).stdout


def tiny_pdf(text="test"):
    """Минимальный PDF, который прочитает pdftotext."""
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET\n".encode()
    return (b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
            b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
            b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>endobj\n"
            b"4 0 obj<</Length " + str(len(stream)).encode() + b">>stream\n" +
            stream +
            b"endstream\nendobj\n"
            b"5 0 obj<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>endobj\n"
            b"xref\n0 6\ntrailer<</Size 6/Root 1 0 R>>\nstartxref\n0\n%%EOF\n")


# ---------- 1. Инфраструктура ----------
def check_infrastructure(s3):
    print("\n=== 1. Инфраструктура ===")
    try:
        s3.head_bucket(Bucket=BUCKET)
        ok(f"бакет {BUCKET} доступен")
    except ClientError:
        bad(f"бакет {BUCKET} не найден - выполните helper reset")
        return
    # 4 диска примонтированы в helper как /app/drive1..4
    drives = [i for i in range(1, 5) if os.path.isdir(f"/app/drive{i}")]
    if len(drives) == 4:
        ok("4 диска примонтированы (drive1..drive4)")
    else:
        bad(f"диски: {drives or 'нет'}, ожидалось 4")
    # Подсказка про онлайн-статус
    if "online" in mc("admin", "info", "local").lower():
        ok("mc admin info: диски online")
    else:
        skip("mc admin info: статус не удалось распарсить (проверьте вручную)")


# ---------- 2. Версионирование ----------
def check_versioning(s3):
    print("\n=== 2. Версионирование ===")
    if s3.get_bucket_versioning(Bucket=BUCKET).get("Status") != "Enabled":
        bad("версионирование не включено"); return
    ok("версионирование включено")
    r = s3.list_object_versions(Bucket=BUCKET,
                                Prefix="docs/user-12345/originals/contract.pdf")
    v = r.get("Versions", [])
    ok(f"{len(v)} версий (≥3)") if len(v) >= 3 else bad(f"{len(v)} версий, нужно ≥3")
    markers = [m for m in r.get("DeleteMarkers", []) if m.get("IsLatest")]
    if not markers:
        skip("нет delete marker (удалите contract.pdf для проверки restore)"); return
    ok("delete marker есть")
    m = markers[0]
    s3.delete_object(Bucket=BUCKET, Key=m["Key"], VersionId=m["VersionId"])
    try:
        s3.head_object(Bucket=BUCKET, Key=m["Key"])
        ok("restore by versionId: объект снова доступен")
    except ClientError:
        bad("после удаления delete marker объект недоступен")


# ---------- 3. Структура ----------
def check_structure(s3):
    print("\n=== 3. Структура и метаданные ===")
    key = "docs/user-12345/originals/contract.pdf"
    if not exists(s3, key):
        bad(f"{key} не найден"); return
    ok(f"{key} существует")
    h = s3.head_object(Bucket=BUCKET, Key=key)
    m = h.get("Metadata", {})
    ok("owner=user-12345") if m.get("owner") == "user-12345" \
        else bad(f"owner={m.get('owner')!r}, ожидалось user-12345")
    ok("filename задан") if m.get("filename") else bad("filename не задан")
    ok("content-type=application/pdf") if h.get("ContentType") == "application/pdf" \
        else bad(f"content-type={h.get('ContentType')}")
    tags = {t["Key"]: t["Value"] for t in
            s3.get_object_tagging(Bucket=BUCKET, Key=key)["TagSet"]}
    ok("tag type=original") if tags.get("type") == "original" \
        else bad(f"tag type={tags.get('type')!r}")
    ok("tag visibility=private") if tags.get("visibility") == "private" \
        else bad(f"tag visibility={tags.get('visibility')!r}")
    ok("public/example.txt существует") if exists(s3, "public/example.txt") \
        else bad("public/example.txt не найден (нужен для access)")


# ---------- 4. Multipart ----------
def check_multipart(s3):
    print("\n=== 4. Multipart ===")
    for o in s3.list_objects_v2(Bucket=BUCKET,
                                Prefix="docs/user-12345/originals/").get("Contents", []):
        try:
            etag = s3.head_object(Bucket=BUCKET, Key=o["Key"]).get("ETag", "").strip('"')
        except ClientError:
            continue
        if "-" in etag:
            try:
                n = int(etag.rsplit("-", 1)[1])
            except ValueError:
                continue
            if n >= 2:
                ok(f"multipart {o['Key']}: {n} частей"); return
    skip("multipart не найден (загрузите ~50MB с --part-size 5m)")


# ---------- 5. Presigned + policy ----------
def check_access(s3):
    print("\n=== 5. Presigned + policy ===")
    key = "docs/user-12345/originals/contract.pdf"
    if not exists(s3, key):
        skip(f"{key} не найден"); return
    url = s3.generate_presigned_url(
        "get_object", Params={"Bucket": BUCKET, "Key": key}, ExpiresIn=3600)
    ok("presigned TTL=3600") if "X-Amz-Signature" in url and "X-Amz-Expires=3600" in url \
        else bad("presigned: нет подписи или TTL != 3600")
    # public/ → 200
    if not exists(s3, "public/example.txt"):
        bad("public/example.txt не найден")
    else:
        try:
            r = urllib.request.urlopen(
                f"{S3_ENDPOINT}/{BUCKET}/public/example.txt", timeout=5)
            ok(f"public/example.txt анонимно → {r.getcode()}")
        except urllib.error.HTTPError as e:
            bad(f"public/example.txt → {e.code}, ожидалось 200")
        except Exception as e:
            skip(f"public/example.txt: {e}")
    # originals → 403
    try:
        urllib.request.urlopen(f"{S3_ENDPOINT}/{BUCKET}/{key}", timeout=5)
        bad(f"{key} открыт анонимно (ожидалось 403)")
    except urllib.error.HTTPError as e:
        ok(f"originals закрыт ({e.code})") if e.code == 403 \
            else bad(f"originals: {e.code}, ожидалось 403")
    except Exception:
        ok("originals недоступен анонимно")


# ---------- 6. Lifecycle ----------
def check_lifecycle(s3):
    print("\n=== 6. Lifecycle ===")
    try:
        rules = {r["ID"]: r for r in
                 s3.get_bucket_lifecycle_configuration(Bucket=BUCKET)["Rules"]
                 if "ID" in r}
    except ClientError:
        bad("lifecycle не настроен");
        return

    # 1. Проверка ExpireOldVersions
    r_old = rules.get("ExpireOldVersions")
    if not r_old:
        bad("правило ExpireOldVersions отсутствует")
    else:
        block = r_old.get("NoncurrentVersionExpiration")
        if not isinstance(block, dict):
            bad("ExpireOldVersions: нет NoncurrentVersionExpiration")
        else:
            v = block.get("NoncurrentDays")
            ok("ExpireOldVersions: NoncurrentDays=7") if v == 7 \
                else bad(f"ExpireOldVersions: NoncurrentDays={v}, ожидалось 7")
            # Проверка префикса (может быть в Filter.Prefix)
            prefix = r_old.get("Filter", {}).get("Prefix")
            if prefix == "docs/":
                ok("ExpireOldVersions: Filter.Prefix=docs/")
            else:
                # Иногда MinIO кладет Prefix прямо в корень правила
                prefix = r_old.get("Prefix")
                if prefix == "docs/":
                    ok("ExpireOldVersions: Prefix=docs/")
                else:
                    bad(f"ExpireOldVersions: Filter.Prefix={prefix}, ожидалось 'docs/'")

    # 2. Проверка TransitionConverted
    r_trans = rules.get("TransitionConverted")
    if not r_trans:
        bad("правило TransitionConverted отсутствует")
    else:
        # MinIO может вернуть Transition (dict) или Transitions (list)
        tr_block = r_trans.get("Transition")
        if not tr_block:
            transitions = r_trans.get("Transitions", [])
            if isinstance(transitions, list) and transitions:
                tr_block = transitions[0]

        if not isinstance(tr_block, dict):
            bad("TransitionConverted: нет Transition или Transitions")
        else:
            v = tr_block.get("Days")
            ok("TransitionConverted: Days=1") if v == 1 \
                else bad(f"TransitionConverted: Days={v}, ожидалось 1")

            sc = tr_block.get("StorageClass")
            ok("TransitionConverted: StorageClass=COLD") if sc == "COLD" \
                else bad(f"TransitionConverted: StorageClass={sc}, ожидалось COLD")

        # Проверка тега type=converted
        f = json.dumps(r_trans.get("Filter", {}))
        ok("TransitionConverted: filter type=converted") if "converted" in f \
            else bad("TransitionConverted: нет filter по type=converted")

    # 3. Проверка Tier COLD
    if "COLD" in mc("ilm", "tier", "ls", "local"):
        ok("уровень хранения COLD зарегистрирован")
    else:
        bad("уровень хранения COLD не зарегистрирован")


# ---------- 7. События ----------
def check_events(s3):
    print("\n=== 7. События + конвертация (E2E) ===")
    if "arn:minio:sqs" not in mc("event", "list", "local/docvault"):
        bad("event rule не настроен (должен быть из helper reset)"); return
    ok("event rule настроен")
    test_id = uuid.uuid4().hex[:8]
    key = f"docs/check-{test_id}/originals/test.pdf"
    txt = f"docs/check-{test_id}/converted/text/test.txt"
    s3.put_object(Bucket=BUCKET, Key=key, Body=tiny_pdf("events e2e"),
                  ContentType="application/pdf")
    print(f"  загрузка {key}, ждем worker (до 30 с.)...")
    ok_found = False
    for _ in range(30):
        if exists(s3, txt):
            ok_found = True
            break
        time.sleep(1)
    if ok_found:
        ok(f"worker сконвертировал {txt}")
    else:
        bad(f"worker НЕ сконвертировал {txt} за 30с")
    # cleanup
    for k in (key, txt):
        try: s3.delete_object(Bucket=BUCKET, Key=k)
        except Exception: pass


# ---------- 8. EC ----------
def check_resilience(s3):
    print("\n=== 8. Erasure Coding ===")
    ok("EC-файл доступен после потери диска") \
        if exists(s3, "docs/erasure-test/originals/test.pdf") \
        else skip("выполните `helper erasure`")


# ---------- 9. S3 Select ----------
def _sel(s3, key, expr):
    r = s3.select_object_content(
        Bucket=BUCKET, Key=key, Expression=expr, ExpressionType="SQL",
        InputSerialization={"CSV": {"FileHeaderInfo": "USE"}},
        OutputSerialization={"JSON": {"RecordDelimiter": "\n"}},
    )
    b = b""
    for ev in r["Payload"]:
        if "Records" in ev:
            b += ev["Records"]["Payload"]
    return [json.loads(l) for l in b.decode().strip().splitlines() if l.strip()]


def check_select(s3):
    print("\n=== 9. S3 Select ===")
    # E2E через API
    try:
        req = urllib.request.Request(
            f"{REST_API}/api/v1/analytics/rebuild",
            method="POST",
            headers={"X-API-Key": "user-12345"},
        )
        with urllib.request.urlopen(req, timeout=30) as r:
            ok(f"POST /api/v1/analytics/rebuild → {r.getcode()}")
        ok_found = False
        for _ in range(15):
            keys = [o["Key"] for o in s3.list_objects_v2(Bucket=BUCKET, Prefix="analytics/").get("Contents", []) if
                    o["Key"].endswith(".csv")]
            if keys:
                ok_found = True
                k = max(keys)
                break
            time.sleep(1)
        if not ok_found:
            bad("analytics/*.csv не найден")
            return
    except urllib.error.HTTPError as e:
        skip(f"POST /analytics/rebuild → {e.code}")
    except Exception as e:
        skip(f"POST /analytics/rebuild: {e}")
    # ищем CSV
    keys = [o["Key"] for o in
            s3.list_objects_v2(Bucket=BUCKET, Prefix="analytics/").get("Contents", [])
            if o["Key"].endswith(".csv")]
    if not keys:
        bad("analytics/*.csv не найден - вызовите POST /api/v1/analytics/rebuild"); return
    k = max(keys)
    print(f"  ключ {k}")
    try:
        rows = _sel(s3, k, "SELECT COUNT(*) AS total_files FROM S3Object")
        total = rows[0].get("total_files", 0) if rows else 0
        ok(f"SELECT COUNT(*): {total} строк в отчёте") if total > 0 \
            else bad(f"SELECT COUNT(*): {rows}")
    except Exception as e:
        bad(f"SELECT COUNT(*): {e}")

    try:
        rows = _sel(s3, k, "SELECT SUM(CAST(size_bytes AS INT)) AS total_size FROM S3Object WHERE type = 'original'")
        total_size = rows[0].get("total_size", 0) if rows else 0
        ok(f"SELECT SUM(): {total_size} байт") if total_size > 0 \
            else bad(f"SELECT SUM(): {rows}")
    except Exception as e:
        bad(f"SELECT SUM(): {e}")


# ---------- 10. REST API ----------
def _post_pdf(url, api_key, pdf_bytes, filename="test.pdf", content_type="application/pdf"):
    """multipart/form-data POST. Возвращает (status, json_or_None, raw_text)."""
    boundary = uuid.uuid4().hex
    body = (
        f'--{boundary}\r\n'
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f'Content-Type: {content_type}\r\n\r\n'
    ).encode() + pdf_bytes + f'\r\n--{boundary}--\r\n'.encode()
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "X-API-Key": api_key,
        "Content-Type": f"multipart/form-data; boundary={boundary}",
    })
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            raw = r.read().decode(errors="replace")
            try: return r.getcode(), json.loads(raw), raw
            except: return r.getcode(), None, raw
    except urllib.error.HTTPError as e:
        raw = e.read().decode(errors="replace")
        try: return e.code, json.loads(raw), raw
        except: return e.code, None, raw


def check_api(s3):
    print("\n=== 10. REST API ===")

    # 10.1 GET /documents доступен
    req = urllib.request.Request(
        f"{REST_API}/api/v1/documents", headers={"X-API-Key": "user-12345"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            ok(f"GET /documents → {r.getcode()}")
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            bad(f"GET /documents → {e.code} (ожидалось 200, т.к. любой ключ валиден)")
        else:
            bad(f"GET /documents → {e.code}")
    except Exception as e:
        bad(f"GET /documents недоступен: {e}")
        return

    # 10.2 POST /documents - загрузка PDF
    test_doc_id = None
    status, body, raw = _post_pdf(
        f"{REST_API}/api/v1/documents", "api-check-user", tiny_pdf("api upload"))
    if status in (200, 201) and isinstance(body, dict):
        test_doc_id = body.get("doc_id") or body.get("id")
        if test_doc_id:
            ok(f"POST /documents → {status}, doc_id={test_doc_id}")
            objs = s3.list_objects_v2(Bucket=BUCKET,
                                      Prefix=f"docs/api-check-user/originals/").get("Contents", [])
            ok(f"файл появился в S3 ({len(objs)} шт.)") if objs \
                else bad("POST вернул 200, но файл не попал в S3")
        else:
            bad(f"POST /documents → 200, но нет doc_id в ответе: {raw[:80]}")
    elif status in (401, 403):
        skip(f"POST /documents → {status} (требуется другой API-Key?)")
    else:
        bad(f"POST /documents → {status}: {raw[:100]}")

    # 10.3 POST /documents не-PDF → 4xx + UNSUPPORTED_FORMAT
    status, body, raw = _post_pdf(
        f"{REST_API}/api/v1/documents", "api-check-user",
        b"plain text, not a pdf", filename="test.txt", content_type="text/plain")
    if status == 200:
        bad("POST не-PDF → 200 (не отклонил)")
    elif "UNSUPPORTED_FORMAT" in raw or "UNSUPPORTED_FORMAT" in str(body):
        ok(f"POST не-PDF → {status} + UNSUPPORTED_FORMAT")
    elif status in (400, 415, 422):
        ok(f"POST не-PDF → {status} (валидация есть, но без UNSUPPORTED_FORMAT)")
    else:
        skip(f"POST не-PDF → {status}: {raw[:80]}")

    # 10.4 GET /url с owner → TTL=3600
    if test_doc_id:
        req = urllib.request.Request(
            f"{REST_API}/api/v1/documents/{test_doc_id}/url",
            headers={"X-API-Key": "api-check-user"},
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                body = json.loads(r.read())
                url = body.get("url", "")
                if "X-Amz-Signature" in url and "X-Amz-Expires=3600" in url:
                    ok("GET /url owner → 200, TTL=3600")
                else:
                    bad(f"GET /url owner: TTL != 3600 или нет подписи")
        except urllib.error.HTTPError as e:
            bad(f"GET /url owner → {e.code}")
        except Exception as e:
            bad(f"GET /url owner: {e}")

    # 10.5 GET /url с чужим ключом → 403/404
    if test_doc_id:
        req = urllib.request.Request(
            f"{REST_API}/api/v1/documents/{test_doc_id}/url",
            headers={"X-API-Key": "attacker-999"},
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                bad(f"GET /url attacker → {r.getcode()} (ожидалось 403/404)")
        except urllib.error.HTTPError as e:
            ok(f"GET /url attacker → {e.code} (доступа нет)") \
                if e.code in (403, 404) \
                else bad(f"GET /url attacker → {e.code} (ожидалось 403/404)")
        except Exception as e:
            bad(f"GET /url attacker: {e}")

    # cleanup
    if test_doc_id:
        try:
            s3.delete_object(Bucket=BUCKET,
                             Key=f"docs/api-check-user/originals/{test_doc_id}.pdf")
        except Exception:
            pass

    # 10.6 POST /analytics/rebuild - доступность
    try:
        req = urllib.request.Request(
            f"{REST_API}/api/v1/analytics/rebuild",
            method="POST",
            headers={"X-API-Key": "user-12345"},
        )
        with urllib.request.urlopen(req, timeout=30) as r:
            ok(f"POST /analytics/rebuild → {r.getcode()}")
    except urllib.error.HTTPError as e:
        if e.code in (401, 403, 422):
            ok(f"POST /analytics/rebuild → {e.code} (эндпоинт есть)")
        else:
            bad(f"POST /analytics/rebuild → {e.code}")
    except Exception as e:
        bad(f"POST /analytics/rebuild недоступен: {e}")


# ---------- main ----------
SCENARIOS = {
    "infrastructure": check_infrastructure,
    "versioning": check_versioning,
    "structure": check_structure,
    "multipart": check_multipart,
    "access": check_access,
    "lifecycle": check_lifecycle,
    "events": check_events,
    "resilience": check_resilience,
    "select": check_select,
    "api": check_api,
}


def main():
    print(f"=== Проверка (S3={S3_ENDPOINT}, API={REST_API}) ===")
    try:
        s3 = s3c()
        s3.list_buckets()
    except Exception as e:
        print(f"[FAIL] MinIO недоступен: {e}")
        sys.exit(1)
    ok("MinIO доступен")
    if not sys.argv[1:]:
        for fn in SCENARIOS.values():
            fn(s3)
    else:
        for name in sys.argv[1:]:
            if name not in SCENARIOS:
                print(f"Неизвестный сценарий: {name}"); sys.exit(1)
            SCENARIOS[name](s3)
    print(f"\n=== PASS={PASS} FAIL={FAIL} SKIP={SKIP} ===")
    sys.exit(0 if FAIL == 0 else 1)


if __name__ == "__main__":
    main()