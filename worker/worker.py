#!/usr/bin/env python3
"""Worker: HTTP-сервер :8090. Принимает webhook-события MinIO (ObjectCreated:Put),
   конвертирует PDF -> TXT через pdftotext. Ничего не пишет кроме .txt в docs/{api_key}/converted/text/."""
import json
import subprocess
import sys
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer


def run(cmd):
    return subprocess.run(cmd, shell=True, capture_output=True, text=True)


def process(key):
    parts = key.split("/")
    # Строгая проверка формата: docs/{api_key}/originals/{doc_id}.pdf
    if len(parts) != 4 or parts[0] != "docs" or parts[2] != "originals" or not key.endswith(".pdf"):
        print(f"[worker] пропуск: ключ не подходит под формат -> {key}")
        return

    api_key, doc_id = parts[1], parts[3].removesuffix(".pdf")
    txt = f"docs/{api_key}/converted/text/{doc_id}.txt"

    run("mc alias set local http://minio:9000 minioadmin minioadmin")

    # Проверка идемпотентности: если файл уже есть, не делаем работу дважды
    if run(f"mc stat local/docvault/{txt}").returncode == 0:
        print(f"[worker] пропуск: {txt} уже существует")
        return

    print(f"[worker] начинаю конвертацию: {key}")

    # 1. Скачивание PDF
    res = run(f"mc cp local/docvault/{key} /tmp/doc.pdf")
    if res.returncode != 0:
        print(f"[worker] ОШИБКА скачивания: {res.stderr.strip()}")
        return

    # 2. Конвертация
    res = run("pdftotext /tmp/doc.pdf /tmp/doc.txt")
    if res.returncode != 0:
        print(f"[worker] ОШИБКА pdftotext: {res.stderr.strip()}")
        return

    # 3. Загрузка TXT с метаданными
    res = run(
        f"mc cp --attr 'Content-Type=text/plain;X-Amz-Meta-Owner={api_key};X-Amz-Meta-Source={doc_id}' "
        f"/tmp/doc.txt local/docvault/{txt}"
    )
    if res.returncode != 0:
        print(f"[worker] ОШИБКА загрузки TXT: {res.stderr.strip()}")
        return

    # 4. Установка тегов
    res = run(f"mc tag set local/docvault/{txt} 'type=converted&visibility=private'")
    if res.returncode != 0:
        print(f"[worker] ПРЕДУПРЕЖДЕНИЕ: не удалось установить теги: {res.stderr.strip()}")

    print(f"[worker] успешно: {txt}")


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        try:
            event = json.loads(self.rfile.read(n))
        except json.JSONDecodeError:
            print("[worker] ОШИБКА: невалидный JSON в webhook")
            self.send_response(400)
            self.end_headers()
            return

        event_name = event.get("EventName", "Unknown")
        print(f"[worker] получено событие: {event_name}")

        for rec in event.get("Records", []):
            key = urllib.parse.unquote(rec.get("s3", {}).get("object", {}).get("key", ""))
            if key:
                try:
                    process(key)
                except Exception as e:
                    print(f"[worker] НЕОЖИДАННАЯ ОШИБКА при обработке {key}: {e}")

        # Всегда возвращаем 200, чтобы MinIO не пытался бесконечно ретраить одно и то же событие
        self.send_response(200)
        self.end_headers()

    def log_message(self, format, *args):
        # Не пишем стандартный спам HTTP-сервера (каждый GET/POST),
        # уже логируем важные события вручную через print.
        pass


if __name__ == "__main__":
    print("[worker] слушаю порт :8090")
    try:
        HTTPServer(("0.0.0.0", 8090), Handler).serve_forever()
    except KeyboardInterrupt:
        print("\n[worker] остановка")
        sys.exit(0)