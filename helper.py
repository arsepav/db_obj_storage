#!/usr/bin/env python3
"""helper {reset|check|erasure|logs|help}

  reset                 - очистить диски, поднять MinIO, создать бакеты, уровень хранения COLD,
                          настроить notify_webhook и bucket event для docs/*.pdf
  check <scenario>      - проверить сценарий:
                          structure versioning multipart access lifecycle
                          events resilience select api
  check all             - все сценарии разом
  erasure               - self-contained EC-тест (создаёт файл, теряет диск, сравнивает md5)
  logs <worker|minio>   - docker logs -f
"""
import subprocess, sys, time


def run(cmd):
    r = subprocess.run(cmd, shell=True, capture_output=True, text=True)
    return r.stdout, r.returncode


def sh(cmd):
    return subprocess.run(cmd, shell=True).returncode


def wait_minio():
    for _ in range(15):
        stdout, returncode = run("mc alias set local http://minio:9000 minioadmin minioadmin")
        if returncode == 0:
            return True
        time.sleep(2)
    return False


def wait_cold():
    for _ in range(15):
        stdout, returncode = run("mc alias set cold http://minio-cold:9000 minioadmin minioadmin")
        if returncode == 0:
            return True
        time.sleep(2)
    return False


def reset():
    print("Остановка minio...")
    sh("docker stop s3-minio")
    sh("docker stop s3-minio-cold")
    print("Очистка дисков...")
    sh("for d in /app/drive1 /app/drive2 /app/drive3 /app/drive4 /app/drive-cold; do find $d -mindepth 1 -delete; done")
    print("Запуск minio...")
    sh("docker start s3-minio")
    sh("docker start s3-minio-cold")

    # Ждем запуска обоих хранилищ
    if not wait_minio() or not wait_cold():
        print("ОШИБКА: MinIO или MinIO-Cold не запустились за 30 секунд.")
        sys.exit(1)

    # 1. Настраиваем 2 алиаса
    run("mc alias set local http://minio:9000 minioadmin minioadmin")
    run("mc alias set cold http://minio-cold:9000 minioadmin minioadmin")

    # 2. Создаем бакеты в нужных хранилищах
    run("mc mb --ignore-existing local/docvault")
    run("mc mb --ignore-existing cold/docvault-cold")

    # 3. Настраиваем Tier
    out, _ = run("mc ilm tier ls local")
    if "COLD" not in out:
        print("Регистрация уровня COLD...")
        run("mc ilm tier add minio local COLD "
            "--endpoint http://minio-cold:9000 "
            "--access-key minioadmin --secret-key minioadmin "
            "--bucket docvault-cold")

    # Автонастройка событий
    print("Настройка вебхуков и событий...")
    run("mc admin config set local notify_webhook:primary "
        "endpoint=http://worker:8090 queue_limit=10000")
    if sh("docker restart s3-minio") or not wait_minio():
        sys.exit("ОШИБКА: MinIO не запустился после настройки вебхука.")
    if sh("mc event add local/docvault arn:minio:sqs::primary:webhook "
          "--event put --prefix docs/ --suffix .pdf"):
        sys.exit("ОШИБКА: не удалось добавить правило событий.")

    print("Готово. Настройте S3 и выполните `helper check <сценарий>`.")
    print("События настроены: загрузите PDF в docs/{api_key}/originals/ и дождитесь конвертации.")


def check(scenarios):
    if scenarios == ["all"]:
        scenarios = []
    sys.exit(subprocess.run(["python3", "check.py"] + scenarios).returncode)


def erasure():
    print("=== EC test ===")
    run("mc alias set local http://minio:9000 minioadmin minioadmin")

    key = "docs/erasure-test/originals/test.pdf"
    with open("/tmp/e.pdf", "wb") as f:
        f.write(b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
                b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
                b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 4 0 R>>endobj\n"
                b"4 0 obj<</Length 4>>stream\nBT ET\nendstream\nendobj\n"
                b"xref\n0 5\ntrailer<</Size 5/Root 1 0 R>>\nstartxref\n0\n%%EOF\n")
    run(f"mc cp /tmp/e.pdf local/docvault/{key}")

    before, _ = run(f"mc cat local/docvault/{key} | md5sum")
    print("md5 до:", before.strip())

    print("Остановка MinIO, удаление drive3...")
    sh("docker stop s3-minio")
    sh("find /app/drive3 -mindepth 1 -delete")
    sh("docker start s3-minio")
    wait_minio()
    run("mc alias set local http://minio:9000 minioadmin minioadmin")

    after, _ = run(f"mc cat local/docvault/{key} | md5sum")
    print("md5 после :", after.strip())
    print("MATCH" if before.strip() == after.strip() else "MISMATCH")
    print(run("mc admin heal -r local/docvault")[0])


def logs():
    name = sys.argv[2] if len(sys.argv) > 2 else "worker"
    container = {"worker": "s3-worker", "minio": "s3-minio"}.get(name, name)
    subprocess.run(["docker", "logs", container, "--tail", "100", "-f"])


COMMANDS = {
    "reset": reset,
    "erasure": erasure,
    "logs": logs,
    "help": lambda: print(__doc__),
}


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(__doc__); sys.exit(1)
    name = sys.argv[1]
    if name == "check":
        check(sys.argv[2:])
    elif name in COMMANDS:
        COMMANDS[name]()
    else:
        print(__doc__); sys.exit(1)