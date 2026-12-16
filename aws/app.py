"""譯手通 AWS 版後端（EC2 Auto Scaling 與 Elastic Beanstalk 共用同一支）。

與學校主機的 bundle_server.py 差在三件事：
- /clip、/clips 從私有 S3 讀，不讀本機 recordings/
- /translate 先查 RDS 快取；學校 GPU 在線才轉送；都不行回 424，前端會改用查表翻譯
- 學校 GPU 的在線狀態由 Lambda 定時檢查，寫進 RDS

前端不必改：signavatar-config.js 在非本機網域一律打 /api/*，這裡兩種路徑都接。
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import lru_cache
import gzip
import hashlib
import hmac
import http.client
import json
import math
import os
from pathlib import Path, PurePosixPath
import queue
import ssl
import time
import urllib.error
import urllib.request

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.middleware.gzip import GZipMiddleware
import pymysql
from starlette.concurrency import run_in_threadpool

SITE = Path(os.environ.get("SITE_ROOT", Path(__file__).resolve().parent.parent))
LEXICON = Path(os.environ.get("LEXICON_FILE", Path(__file__).resolve().parent / "lexicon_aws.json"))
REGION = os.environ.get("AWS_REGION", "us-east-1")
BUCKET = os.environ.get("CLIP_BUCKET", "")
DB_HOST = os.environ.get("DB_HOST", "")
DB_NAME = os.environ.get("DB_NAME", "signbridge")
DB_SECRET = os.environ.get("DB_SECRET_ARN", "")
TOKEN_SECRET = os.environ.get("STATUS_TOKEN_SECRET", "signbridge/status-token")
SCHOOL_API = os.environ.get("SCHOOL_API", "https://signbridge-2co.pages.dev/api").rstrip("/")
DEPLOY_KIND = os.environ.get("DEPLOY_KIND", "local")
KNEE42_PORT = int(os.environ.get("KNEE42_PORT", "8642"))
GPU_STATUS_MAX_AGE = 600  # 超過 10 分鐘沒有新的檢查結果，就當作離線
CLIP_MAX_BATCH = 96
PUBLIC_DIRECTORIES = {"models", "vendor"}
PUBLIC_SUFFIXES = {".css", ".html", ".ico", ".jpeg", ".jpg", ".js", ".json", ".png", ".svg", ".txt", ".webp", ".xml"}

aws_config = Config(region_name=REGION, retries={"max_attempts": 3}, max_pool_connections=32)
s3 = boto3.client("s3", config=aws_config)
secrets = boto3.client("secretsmanager", config=aws_config)
pool = ThreadPoolExecutor(max_workers=16)

app = FastAPI(title="SignBridge AWS", docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=6)
api = APIRouter()


# ── RDS ────────────────────────────────────────────────────────────────
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS translation_cache (
        id CHAR(64) PRIMARY KEY, source_text VARCHAR(500) NOT NULL, response JSON NOT NULL,
        hits INT NOT NULL DEFAULT 0, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    ) CHARACTER SET utf8mb4""",
    """CREATE TABLE IF NOT EXISTS gpu_status (
        id TINYINT PRIMARY KEY, online BOOLEAN NOT NULL, detail VARCHAR(200), checked_at BIGINT NOT NULL
    ) CHARACTER SET utf8mb4""",
    """CREATE TABLE IF NOT EXISTS lexicon_entries (
        gloss VARCHAR(191) COLLATE utf8mb4_bin PRIMARY KEY, source VARCHAR(100), variants INT NOT NULL
    ) CHARACTER SET utf8mb4""",
    # 使用紀錄只記路徑與結果，不記使用者輸入的句子
    """CREATE TABLE IF NOT EXISTS usage_log (
        id BIGINT AUTO_INCREMENT PRIMARY KEY, route VARCHAR(40), result VARCHAR(40), ms INT,
        instance_id VARCHAR(40), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    ) CHARACTER SET utf8mb4""",
)
idle: "queue.LifoQueue[pymysql.Connection]" = queue.LifoQueue(maxsize=8)


@lru_cache(maxsize=1)
def db_login() -> dict:
    return json.loads(secrets.get_secret_value(SecretId=DB_SECRET)["SecretString"])


def connect(database: str | None = DB_NAME) -> pymysql.Connection:
    login = db_login()
    return pymysql.connect(
        host=DB_HOST, user=login["username"], password=login["password"], database=database,
        charset="utf8mb4", autocommit=True, connect_timeout=3, read_timeout=5, write_timeout=5,
        cursorclass=pymysql.cursors.DictCursor,
    )


@contextmanager
def cursor():
    try:
        conn = idle.get_nowait()
        conn.ping(reconnect=True)
    except queue.Empty:
        conn = connect()
    try:
        with conn.cursor() as cur:
            yield cur
    except Exception:
        conn.close()
        raise
    try:
        idle.put_nowait(conn)
    except queue.Full:
        conn.close()


def init_database() -> None:
    """建庫、建表、匯入詞條。可重複執行；啟動前由部署腳本呼叫一次。"""
    with connect(None) as conn, conn.cursor() as cur:
        cur.execute(f"CREATE DATABASE IF NOT EXISTS `{DB_NAME}` CHARACTER SET utf8mb4")
    rows = []
    for gloss, value in json.loads(LEXICON.read_text("utf-8")).items():
        variants = value if isinstance(value, list) else [value]
        rows.append((gloss[:191], str(variants[0].get("source", ""))[:100], len(variants)))
    with cursor() as cur:
        for statement in SCHEMA:
            cur.execute(statement)
        cur.executemany("REPLACE INTO lexicon_entries (gloss, source, variants) VALUES (%s, %s, %s)", rows)


def record(route: str, result: str, started: float) -> None:
    try:
        with cursor() as cur:
            cur.execute(
                "INSERT INTO usage_log (route, result, ms, instance_id) VALUES (%s, %s, %s, %s)",
                (route, result, int((time.monotonic() - started) * 1000), machine()["instance_id"]),
            )
    except Exception as error:  # 記錄失敗不能影響使用者
        print(f"usage_log failed: {error}", flush=True)


def gpu_status() -> dict:
    with cursor() as cur:
        cur.execute("SELECT online, detail, checked_at FROM gpu_status WHERE id = 1")
        row = cur.fetchone()
    if not row:
        return {"online": False, "detail": "尚未檢查", "age_seconds": None}
    age = int(time.time()) - row["checked_at"]
    fresh = age <= GPU_STATUS_MAX_AGE
    return {"online": bool(row["online"]) and fresh,
            "detail": row["detail"] if fresh else "檢查結果過期", "age_seconds": age}


# ── 這台機器是誰（驗證負載平衡與自動擴充用）─────────────────────────────
@lru_cache(maxsize=1)
def machine() -> dict:
    base = "http://169.254.169.254/latest"
    try:
        request = urllib.request.Request(
            f"{base}/api/token", method="PUT", headers={"X-aws-ec2-metadata-token-ttl-seconds": "300"})
        token = urllib.request.urlopen(request, timeout=1).read().decode()

        def read(path: str) -> str:
            req = urllib.request.Request(f"{base}/meta-data/{path}", headers={"X-aws-ec2-metadata-token": token})
            return urllib.request.urlopen(req, timeout=1).read().decode()

        return {"instance_id": read("instance-id"), "zone": read("placement/availability-zone")}
    except OSError:
        return {"instance_id": "local", "zone": "local"}


# ── 動作片段（S3）──────────────────────────────────────────────────────
def clip_digest(name: str, start: float, end: float) -> str:
    return hashlib.sha1(f"{name}|{start:.4f}|{end:.4f}".encode("utf-8")).hexdigest()


@lru_cache(maxsize=512)
def load_clip(digest: str) -> bytes:
    """gzip 過的片段。找不到會丟例外，所以失敗不會被快取。"""
    return s3.get_object(Bucket=BUCKET, Key=f"clips/{digest[:2]}/{digest}.json.gz")["Body"].read()


def clip_or_none(item: tuple[str, float, float]) -> bytes | None:
    try:
        return gzip.decompress(load_clip(clip_digest(*item)))
    except ClientError as error:
        if error.response["Error"]["Code"] in {"NoSuchKey", "404", "AccessDenied"}:
            return None
        raise


def parse_item(entry) -> tuple[str, float, float]:
    if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
        raise HTTPException(400, "each item needs name, start and end")
    start, end = entry.get("start"), entry.get("end")
    for value in (start, end):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise HTTPException(400, "start and end must be numbers")
    if end < start:
        raise HTTPException(400, "end must not be before start")
    return entry["name"], float(start), float(end)


@api.get("/clip")
def get_clip(name: str, start: float, end: float):
    body = clip_or_none(parse_item({"name": name, "start": start, "end": end}))
    if body is None:
        raise HTTPException(404, "clip not found")
    return Response(body, media_type="application/json", headers={"Cache-Control": "private, max-age=604800"})


async def read_json(request: Request, limit: int) -> dict:
    body = await request.body()
    if not body or len(body) > limit:
        raise HTTPException(400, "request body is empty or too large")
    try:
        data = json.loads(body)
    except ValueError:
        raise HTTPException(400, "request body must be JSON") from None
    if not isinstance(data, dict):
        raise HTTPException(400, "request body must be a JSON object")
    return data


@api.post("/clips")
async def post_clips(request: Request):
    started = time.monotonic()
    raw = (await read_json(request, 1_048_576)).get("items")
    if not isinstance(raw, list) or not 1 <= len(raw) <= CLIP_MAX_BATCH:
        raise HTTPException(400, f"items must hold 1-{CLIP_MAX_BATCH} entries")
    items = [parse_item(entry) for entry in raw]

    def build() -> bytes:
        clips = list(pool.map(clip_or_none, items))
        missing = [item[0] for item, clip in zip(items, clips) if clip is None]
        record("clips", "missing" if missing else "ok", started)
        return (b'{"clips":[' + b",".join(clip or b"null" for clip in clips) + b'],"missing":'
                + json.dumps(missing, ensure_ascii=False).encode() + b"}")

    return Response(await run_in_threadpool(build), media_type="application/json",
                    headers={"Cache-Control": "no-store"})


# ── 翻譯：RDS 快取 → 學校 GPU → 424（前端改用查表翻譯）───────────────────
def translate(text: str, context: str) -> tuple[int, dict, str]:
    key = hashlib.sha256(f"{text}\n{context}".encode("utf-8")).hexdigest()
    with cursor() as cur:
        cur.execute("SELECT response FROM translation_cache WHERE id = %s", (key,))
        row = cur.fetchone()
        if row:
            cur.execute("UPDATE translation_cache SET hits = hits + 1 WHERE id = %s", (key,))
            return 200, json.loads(row["response"]), "cache"
    if not gpu_status()["online"]:
        # 不用 502／503／504：前端看到那三種會等 11 秒重試，這裡要它立刻改用查表
        return 424, {"error": "學校 GPU 離線，這句還沒有快取"}, "offline"
    payload = {"text": text, **({"context": context} if context else {})}
    request = urllib.request.Request(
        f"{SCHOOL_API}/translate", data=json.dumps(payload).encode(), method="POST",
        headers={"Content-Type": "application/json", "User-Agent": "SignBridge-AWS/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=50) as response:
            data = json.loads(response.read())
    except (OSError, ValueError) as error:
        print(f"school translate failed: {error}", flush=True)
        return 424, {"error": "學校 GPU 沒有回應"}, "gpu-error"
    if isinstance(data, dict) and data.get("gloss"):
        with cursor() as cur:
            cur.execute(
                "INSERT IGNORE INTO translation_cache (id, source_text, response) VALUES (%s, %s, %s)",
                (key, text, json.dumps(data, ensure_ascii=False)))
    return 200, data, "gpu"


@api.post("/translate")
async def post_translate(request: Request):
    started = time.monotonic()
    data = await read_json(request, 16_384)
    text, context = data.get("text"), data.get("context", "")
    if not isinstance(text, str) or not text.strip() or len(text.strip()) > 500:
        raise HTTPException(400, "text must be 1-500 characters")
    if not isinstance(context, str) or len(context.strip()) > 1000:
        raise HTTPException(400, "context must not exceed 1000 characters")
    try:
        status, body, source = await run_in_threadpool(translate, text.strip(), context.strip())
    except (pymysql.MySQLError, ClientError) as error:
        print(f"translate database error: {error}", flush=True)
        status, body, source = 424, {"error": "資料庫暫時無法使用"}, "db-error"
    await run_in_threadpool(record, "translate", source, started)
    return JSONResponse(body, status, {"X-Translate-Source": source, "Cache-Control": "no-store"})


@api.post("/transcribe")
def post_transcribe():
    return JSONResponse({"error": "AWS 版沒有開放語音輸入，請改用打字。"}, 501)


# ── 手語辨識：轉給同一台機器上的 Knee42 服務 ─────────────────────────────
KNEE42_ROUTES = {("GET", "health"), ("GET", "labels"), ("POST", "predict"), ("POST", "stream")}


def call_knee42(method: str, route: str, body: bytes | None) -> tuple[int, bytes]:
    # 只連本機 loopback，對方用自簽憑證
    connection = http.client.HTTPSConnection(
        "127.0.0.1", KNEE42_PORT, timeout=50, context=ssl._create_unverified_context())
    try:
        connection.request(method, f"/{route}", body=body, headers={"Content-Type": "application/json"})
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


@api.api_route("/knee42/{route}", methods=["GET", "POST"])
async def knee42(route: str, request: Request):
    if (request.method, route) not in KNEE42_ROUTES:
        raise HTTPException(404, "not found")
    body = await request.body() if request.method == "POST" else None
    if body is not None and not 0 < len(body) <= 32 * 1024 * 1024:
        raise HTTPException(400, "request body is empty or too large")
    started = time.monotonic()
    try:
        status, payload = await run_in_threadpool(call_knee42, request.method, route, body)
    except OSError as error:
        return JSONResponse({"ok": False, "error": "辨識服務未啟動", "detail": str(error)}, 503)
    if route == "predict":  # /stream 每 0.1 秒一次，不記，免得塞滿資料表
        await run_in_threadpool(record, "predict", str(status), started)
    return Response(payload, status, media_type="application/json", headers={"Cache-Control": "no-store"})


# ── 健康檢查與狀態 ─────────────────────────────────────────────────────
@api.get("/health")
def health():
    """給負載平衡器。只看這台活著沒有：RDS 斷線時換機器沒有用，不該讓整組被砍掉重開。"""
    return {"status": "ok", "frontend": "ok", "deploy": DEPLOY_KIND, **machine()}


@api.get("/status")
def status():
    result = {"deploy": DEPLOY_KIND, **machine()}
    try:
        result["school_gpu"] = gpu_status()
        with cursor() as cur:
            cur.execute("SELECT (SELECT COUNT(*) FROM translation_cache) AS cached_sentences,"
                        " (SELECT COUNT(*) FROM lexicon_entries) AS lexicon_entries")
            result.update(cur.fetchone(), database="ok")
    except Exception as error:
        result["database"] = f"error: {type(error).__name__}"
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@lru_cache(maxsize=1)
def status_token() -> str:
    return secrets.get_secret_value(SecretId=TOKEN_SECRET)["SecretString"]


@app.post("/internal/gpu-status")
async def set_gpu_status(request: Request):
    """Lambda 回報學校 GPU 狀態。Lambda 不進 VPC，就不必為了同時連外網和 RDS 付 NAT 的錢。"""
    expected = await run_in_threadpool(status_token)
    if not hmac.compare_digest(request.headers.get("X-Status-Token", "").encode(), expected.encode()):
        raise HTTPException(403, "forbidden")
    data = await read_json(request, 4096)
    values = (bool(data.get("online")), str(data.get("detail", ""))[:200], int(time.time()))

    def save() -> None:
        with cursor() as cur:
            cur.execute("REPLACE INTO gpu_status (id, online, detail, checked_at) VALUES (1, %s, %s, %s)", values)

    await run_in_threadpool(save)
    return {"saved": True}


@app.exception_handler(HTTPException)
async def json_error(_request: Request, error: HTTPException):
    return JSONResponse({"error": error.detail}, error.status_code)


app.include_router(api)
app.include_router(api, prefix="/api")


# ── 網頁檔案：只給前端資產，其餘一律 404 ────────────────────────────────
@app.get("/{path:path}")
def static_file(path: str):
    if path == "recordings/lexicon.json":
        return FileResponse(LEXICON, media_type="application/json", headers={"Cache-Control": "no-cache"})
    parts = PurePosixPath(path or "index.html").parts
    if any(part in {"..", "/"} or part.startswith(".") for part in parts):
        raise HTTPException(404, "not found")
    if not (parts[0] in PUBLIC_DIRECTORIES or (len(parts) == 1 and Path(parts[0]).suffix.lower() in PUBLIC_SUFFIXES)):
        raise HTTPException(404, "not found")
    target = SITE.joinpath(*parts).resolve()
    if not target.is_relative_to(SITE.resolve()) or not target.is_file():
        raise HTTPException(404, "not found")
    return FileResponse(target, headers={"Cache-Control": "no-cache"})


if __name__ == "__main__":
    init_database()
    print("database ready", flush=True)
