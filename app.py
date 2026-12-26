import asyncio
import hashlib
import json
import os
import pickle
import re
import sys
import tempfile
from contextlib import asynccontextmanager, suppress
from datetime import date, timedelta, timezone
from email.utils import format_datetime
from io import BytesIO
from pathlib import Path
import unicodedata

from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.responses import HTMLResponse
from fastapi.responses import RedirectResponse
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
import requests
import uvicorn
from nufi_bana_classification import normalize_bana_to_standard, normalize_ton_bas
try:
    import boto3
    from botocore.exceptions import BotoCoreError
    from botocore.exceptions import ClientError
    from botocore.exceptions import NoCredentialsError
except ImportError:  # pragma: no cover - optional dependency for local dev fallback
    boto3 = None
    BotoCoreError = Exception
    ClientError = Exception
    NoCredentialsError = Exception
try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - optional dependency for local dev convenience
    load_dotenv = None

import nufi_audio as na
import nufi_model as nm
import nufi_training_sync as training_sync
from scripts import generate_training_lexical_reports as tlr

BASE_DIR = Path(__file__).resolve().parent

if load_dotenv is not None:
    load_dotenv(BASE_DIR / ".env")


def _parse_port() -> int:
    """Azure App Service sets PORT; local dev can omit it (default 8010)."""
    for key in ("PORT", "WEBSITES_PORT"):
        v = os.environ.get(key)
        if v:
            return int(v)
    return 8010


def _cors_origins() -> list[str]:
    """Comma-separated list, or * for all. Set ALLOWED_ORIGINS in production."""
    raw = os.environ.get("ALLOWED_ORIGINS", "*").strip()
    if raw == "*":
        return ["*"]
    return [o.strip() for o in raw.split(",") if o.strip()]


APP_PORT = _parse_port()
AUDIO_REGION = os.environ.get("AWS_REGION", "us-east-1").strip() or "us-east-1"
S3_BUCKET_NAME = (
    os.environ.get("S3_BUCKET_NAME", "dictionnaire-nufi-audio").strip()
    or "dictionnaire-nufi-audio"
)
_AUDIO_CACHE_CONTROL = "public, max-age=2592000, stale-while-revalidate=86400"
_AUDIO_REDIRECT_CACHE_CONTROL = "no-store"
_AUDIO_PRESIGNED_URL_TTL_SECONDS = max(
    1,
    min(604800, int(os.environ.get("AUDIO_PRESIGNED_URL_TTL_SECONDS", "3600"))),
)
_AUDIO_TIMEOUT = (5, 30)
_AUDIO_HTTP = requests.Session()

def _load_static_content(name: str) -> str | None:
    try:
        p = BASE_DIR / "static" / name
        return p.read_text(encoding="utf-8")
    except Exception:
        return None

CLEAN_NUFI_HTML_CONTENT = _load_static_content("clean-nufi.html")
STATS_HTML_CONTENT = _load_static_content("stats.html")

_AUDIO_HTTP.headers.update({"User-Agent": "nufi-gen-ai-audio-proxy/1.0"})
_S3_CLIENT = boto3.client("s3", region_name=AUDIO_REGION) if boto3 is not None else None


class GenerateRequest(BaseModel):
    text: str
    n: int = Field(default=4, ge=2, le=6)
    num_candidates: int = Field(default=5, ge=1, le=12)
    max_tokens: int = Field(default=40, ge=1, le=120)
    temperature: float = Field(default=1.0, ge=0.0, le=3.0)
    match_limit: int = Field(default=8, ge=0, le=20)
    max_sources_per_match: int = Field(default=3, ge=1, le=10)


class SuggestRequest(BaseModel):
    text: str
    n: int = Field(default=4, ge=2, le=6)
    limit: int = Field(default=6, ge=1, le=12)
    example_limit: int = Field(default=2, ge=0, le=5)
    max_sources_per_example: int = Field(default=2, ge=1, le=10)


class KeyboardSuggestRequest(BaseModel):
    text: str
    prefix: str = Field(default="", max_length=120)
    n: int = Field(default=4, ge=2, le=6)
    limit: int = Field(default=5, ge=1, le=8)


class CleanNufiTextRequest(BaseModel):
    text: str = ""


MODEL_PATH = BASE_DIR / "data" / "Nufi" / "Nufi_language_model_api.pickle"
NUFI_CALENDAR_PATH = (
    BASE_DIR / "android-keyboard" / "app" / "src" / "main" / "assets" / "nufi_calendar.json"
)
_CLEAN_NUFI_ALLOWED_FILE_EXTENSIONS = {".txt", ".docx"}


def _corpus_sources():
    candidates = [
        BASE_DIR / "corpus_vocabulaire_nufi_test.txt",
        BASE_DIR / "main_file.txt",
        BASE_DIR / "data" / "Nufi" / "conversation_base_nufi.txt",
        BASE_DIR / "data" / "Nufi" / "phrasebooknufi.txt",
    ]
    return [path for path in candidates if path.exists()]


def _model_needs_rebuild(model_path):
    if not model_path.exists():
        return True

    model_mtime = model_path.stat().st_mtime
    for source in _corpus_sources():
        if source.stat().st_mtime > model_mtime:
            return True

    try:
        model = nm.load_model(model_path)
    except Exception:
        return True

    key_lengths = {len(key) for key in model if isinstance(key, tuple)}
    return not key_lengths or min(key_lengths) > 1


def _startup_log(msg: str) -> None:
    """Visible while uvicorn prints 'Waiting for application startup' (corpus/model can take minutes)."""
    print(f"[startup] {msg}", file=sys.stderr, flush=True)


def _load_api_model(tokens):
    snapshot = nm.training_snapshot_path(BASE_DIR)
    if snapshot.is_file():
        tokens = sorted(tokens)
        digest = hashlib.sha256(b"nufi-next-word-order-5-v1\n")
        for sentence in tokens:
            digest.update((" ".join(sentence) + "\n").encode("utf-8"))
        model_key = digest.hexdigest()
        cache = snapshot.with_name(f".nufi-next-word-{model_key}.pickle")
        try:
            model = nm.load_model(cache)
        except (OSError, ValueError, EOFError, pickle.UnpicklingError):
            _startup_log(f"Retraining next-word model on {len(tokens)} sentences.")
            model = nm.build_combined_model(tokens, max_n=5)
            # Publish a complete model even if multiple app workers start together.
            with tempfile.NamedTemporaryFile(dir=cache.parent, delete=False) as output:
                temp_path = Path(output.name)
            try:
                nm.save_model(model, temp_path)
                temp_path.replace(cache)
            finally:
                temp_path.unlink(missing_ok=True)
        _startup_log(f"Next-word model ready for {len(tokens)} sentences ({model_key[:12]}).")
        return model
    if _model_needs_rebuild(MODEL_PATH):
        _startup_log("Rebuilding n-gram model (this can take several minutes)...")
        model = nm.build_combined_model(tokens, max_n=5)
        nm.save_model(model, MODEL_PATH)
        _startup_log("Model saved.")
        return model
    _startup_log("Loading model from pickle...")
    return nm.load_model(MODEL_PATH)


def _resolve_audio_filename(word: str, audio_id: str | None = None) -> str | None:
    trimmed_audio_id = "" if audio_id is None else audio_id.strip()
    if trimmed_audio_id:
        return trimmed_audio_id
    return na.get_audio_filename(word)


def _build_audio_s3_url(audio_filename: str) -> str:
    return na.build_s3_audio_url(
        audio_filename=audio_filename,
        bucket_name=S3_BUCKET_NAME,
        region=AUDIO_REGION,
    )


def _build_audio_redirect_url(audio_filename: str) -> str:
    key = f"{audio_filename}.mp3"
    if _S3_CLIENT is None:
        return _build_audio_s3_url(audio_filename)

    try:
        return _S3_CLIENT.generate_presigned_url(
            "get_object",
            Params={
                "Bucket": S3_BUCKET_NAME,
                "Key": key,
                "ResponseCacheControl": _AUDIO_CACHE_CONTROL,
                "ResponseContentType": "audio/mpeg",
            },
            ExpiresIn=_AUDIO_PRESIGNED_URL_TTL_SECONDS,
        )
    except NoCredentialsError:
        return _build_audio_s3_url(audio_filename)
    except (BotoCoreError, ClientError) as exc:
        raise HTTPException(status_code=502, detail="audio storage unavailable") from exc


def _audio_redirect_headers() -> dict[str, str]:
    return {"Cache-Control": _AUDIO_REDIRECT_CACHE_CONTROL}


def _audio_response_headers(upstream: requests.Response | None = None) -> dict[str, str]:
    headers = {
        "Cache-Control": _AUDIO_CACHE_CONTROL,
        "Accept-Ranges": "bytes",
    }
    if upstream is not None:
        content_type = upstream.headers.get("Content-Type")
        if content_type:
            headers["Content-Type"] = content_type
        content_length = upstream.headers.get("Content-Length")
        if content_length:
            headers["Content-Length"] = content_length
        etag = upstream.headers.get("ETag")
        if etag:
            headers["ETag"] = etag
        last_modified = upstream.headers.get("Last-Modified")
        if last_modified:
            headers["Last-Modified"] = last_modified
    else:
        headers["Content-Type"] = "audio/mpeg"
    return headers


def _s3_audio_headers(response: dict) -> dict[str, str]:
    headers = {
        "Cache-Control": _AUDIO_CACHE_CONTROL,
        "Accept-Ranges": "bytes",
        "Content-Type": response.get("ContentType", "audio/mpeg"),
    }
    content_length = response.get("ContentLength")
    if content_length is not None:
        headers["Content-Length"] = str(content_length)
    etag = response.get("ETag")
    if etag:
        headers["ETag"] = etag
    last_modified = response.get("LastModified")
    if last_modified is not None:
        if last_modified.tzinfo is None:
            last_modified = last_modified.replace(tzinfo=timezone.utc)
        else:
            last_modified = last_modified.astimezone(timezone.utc)
        headers["Last-Modified"] = format_datetime(last_modified, usegmt=True)
    return headers


def _resolve_wordcloud_image_path() -> Path | None:
    candidates = [
        BASE_DIR / "data" / "nufi_wordcloud_real.png",
        BASE_DIR / "data" / "_nufi_wordcloud_real.png",
    ]
    for path in candidates:
        if path.exists():
            return path
    return None


def _clean_nufi_text(text: str) -> str:
    normalized = nm.normalize_text(text or "")
    normalized = normalize_bana_to_standard(normalized)
    normalized = normalize_ton_bas(normalized)
    return unicodedata.normalize("NFC", normalized)


def _safe_download_stem(filename: str | None) -> str:
    raw_stem = Path(filename or "cleaned").stem or "cleaned"
    normalized = unicodedata.normalize("NFKD", raw_stem).encode("ascii", "ignore").decode("ascii")
    sanitized = re.sub(r"[^A-Za-z0-9._-]+", "_", normalized).strip("._-")
    return sanitized or "cleaned"


def _cleaned_download_name(filename: str | None) -> str:
    return f"{_safe_download_stem(filename)}_clean_nufi.txt"


def _decode_uploaded_text(raw_bytes: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "latin1"):
        try:
            return raw_bytes.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("utf-8", errors="ignore")


def _extract_upload_text(filename: str | None, raw_bytes: bytes) -> str:
    extension = Path(filename or "").suffix.lower()
    if extension in {"", ".txt"}:
        return _decode_uploaded_text(raw_bytes)
    if extension == ".docx":
        try:
            from docx import Document
        except ImportError as exc:
            raise HTTPException(status_code=500, detail="docx support unavailable") from exc

        document = Document(BytesIO(raw_bytes))
        return "\n".join(paragraph.text for paragraph in document.paragraphs)

    allowed = ", ".join(sorted(_CLEAN_NUFI_ALLOWED_FILE_EXTENSIONS))
    raise HTTPException(status_code=400, detail=f"unsupported file type; use {allowed}")


def _is_not_found_s3_error(exc: Exception) -> bool:
    if not isinstance(exc, ClientError):
        return False
    code = str(exc.response.get("Error", {}).get("Code", ""))
    return code in {"404", "NoSuchKey", "NotFound"}


def load_runtime_state():
    global CLEANED, CLEANED_SET, TOKENS, MODEL, TEXT_GENERATION_MODEL
    global SENTENCE_SOURCES, LEXICAL_STATS, NUFI_CALENDAR, CHARACTER_VOCABULARY
    NUFI_CALENDAR = {}
    if NUFI_CALENDAR_PATH.exists():
        _startup_log("Loading Nufi calendar...")
        NUFI_CALENDAR = json.loads(NUFI_CALENDAR_PATH.read_text(encoding="utf-8"))

    _startup_log("Loading and cleaning corpus (large files may take a few minutes)...")
    bundle = nm.load_corpus_bundle(BASE_DIR)
    CLEANED = bundle["cleaned"]
    TOKENS = bundle["tokens"]
    # Keep public corpus examples on the original sources.
    original_sources = bundle.get("original_sources")
    SENTENCE_SOURCES = bundle["sentence_sources"] if original_sources is None else original_sources
    CLEANED_SET = set(CLEANED)
    _startup_log(f"Corpus: {len(CLEANED)} sentences, {sum(len(t) for t in TOKENS)} tokens.")
    MODEL = _load_api_model(TOKENS)
    TEXT_GENERATION_MODEL = MODEL
    if original_sources is not None:
        TEXT_GENERATION_MODEL = nm.load_model(MODEL_PATH)
    character_sentences = CLEANED_SET.copy()
    for source in (
        BASE_DIR / "docs" / "training_corpus_unique_sentences_only.txt",
        BASE_DIR / "Corpus Nufi.txt",
        Path(os.environ.get("NUFI_CHARACTER_CORPUS_PATH", "/home/data/nufi-character-corpus.txt")),
    ):
        if source.is_file():
            with source.open(encoding="utf-8-sig", errors="replace") as corpus:
                character_sentences.update(nm.clean_text(line) for line in corpus if line.strip())
    CHARACTER_VOCABULARY = nm.build_character_vocabulary(sentence.split() for sentence in character_sentences)
    _startup_log(f"Character prediction: {len(CHARACTER_VOCABULARY[0])} words.")
    LEXICAL_STATS = tlr.build_lexical_report_data(SENTENCE_SOURCES)
    _startup_log("Ready.")


def _sync_approved_training(snapshot, token_file):
    global MODEL, TOKENS
    entries = training_sync.fetch_entries(token_file)
    added, tokens, model = training_sync.synchronize(snapshot, entries, TOKENS, _load_api_model)
    if model is not None:
        TOKENS = tokens
        MODEL = model
        # Keep the current cache and two recent versions for a restart or rollback.
        caches = sorted(snapshot.parent.glob(".nufi-next-word-*.pickle"), key=lambda path: path.stat().st_mtime_ns)
        for stale in caches[:-3]:
            stale.unlink(missing_ok=True)
    _startup_log(f"Training sync checked {len(entries)} approved entries and added {added} sentences.")


async def _training_sync_loop(snapshot, token_file):
    while True:
        try:
            await asyncio.to_thread(_sync_approved_training, snapshot, token_file)
        except (OSError, ValueError, KeyError, TypeError, EOFError, pickle.UnpicklingError) as exc:
            _startup_log(f"Training sync will retry ({type(exc).__name__}).")
        await asyncio.sleep(training_sync.INTERVAL_SECONDS)


@asynccontextmanager
async def lifespan(_app):
    load_runtime_state()
    snapshot = nm.training_snapshot_path(BASE_DIR)
    token_file = training_sync.token_path()
    sync_task = None
    if snapshot.is_file() and token_file.is_file():
        sync_task = asyncio.create_task(_training_sync_loop(snapshot, token_file))
    try:
        yield
    finally:
        if sync_task is not None:
            sync_task.cancel()
            with suppress(asyncio.CancelledError):
                await sync_task


app = FastAPI(title="Nufī N-gram API", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.mount(
    "/static",
    StaticFiles(directory=str(BASE_DIR / "static")),
    name="static",
)


@app.get("/api/static/{name:path}")
def api_static(name: str):
    content = _load_static_content(name)
    if content is not None:
        return HTMLResponse(content)
    raise HTTPException(status_code=404, detail="Static file not found")
@app.post("/api/generate")
def api_generate(req: GenerateRequest):
    if not nm.clean_text(req.text):
        raise HTTPException(status_code=400, detail="text is required")

    normalized_text, candidates = nm.generate_candidates(
        TEXT_GENERATION_MODEL,
        req.text,
        n=req.n,
        known_sentences=SENTENCE_SOURCES,
        max_tokens=req.max_tokens,
        temperature=req.temperature,
        num_candidates=req.num_candidates,
    )
    matches = nm.find_corpus_matches_with_sources(
        SENTENCE_SOURCES,
        normalized_text,
        limit=req.match_limit,
        max_sources=req.max_sources_per_match,
    )

    return {
        "normalized_text": normalized_text,
        "settings": {
            "n": req.n,
            "num_candidates": req.num_candidates,
            "max_tokens": req.max_tokens,
            "temperature": req.temperature,
            "match_limit": req.match_limit,
            "max_sources_per_match": req.max_sources_per_match,
        },
        "primary_candidate": candidates[0] if candidates else None,
        "candidates": candidates,
        "matches": matches,
        "match_count": len(matches),
    }


@app.post("/api/suggest")
def api_suggest(req: SuggestRequest):
    if not nm.clean_text(req.text):
        return {"normalized_text": "", "used_context": 0, "suggestions": []}

    payload = nm.suggest_next_words(MODEL, req.text, n=req.n, limit=req.limit)
    suggestions = []
    for item in payload["suggestions"]:
        query = f"{payload['normalized_text']} {item['word']}".strip()
        suggestions.append(
            {
                "word": item["word"],
                "probability": item["probability"],
                "examples": nm.find_corpus_matches_with_sources(
                    SENTENCE_SOURCES,
                    query,
                    limit=req.example_limit,
                    max_sources=req.max_sources_per_example,
                ),
            }
        )

    return {
        "normalized_text": payload["normalized_text"],
        "used_context": payload["used_context"],
        "suggestions": suggestions,
    }


@app.post("/api/keyboard/suggest")
def api_keyboard_suggest(req: KeyboardSuggestRequest):
    if not nm.clean_text(req.text):
        return {"normalized_text": "", "used_context": 0, "suggestions": []}

    payload = nm.suggest_next_words(MODEL, req.text, n=req.n, limit=req.limit)
    prefix = nm.clean_text(req.prefix)
    words = payload["normalized_text"].split()
    characters = []
    if prefix and words and words[-1] == prefix:
        characters = nm.suggest_next_characters(
            CHARACTER_VOCABULARY, MODEL, " ".join(words[:-1]), prefix, n=req.n, limit=req.limit,
        )
    return {
        "normalized_text": payload["normalized_text"],
        "used_context": payload["used_context"],
        **({"characters": characters} if req.prefix else {}),
        "suggestions": [
            {
                "word": item["word"],
                "score": item["probability"],
            }
            for item in payload["suggestions"]
        ],
    }


@app.get("/api/date/nufi")
def api_date_nufi():
    _default_intro = "Zě'é mɑ́"
    today = date.today()

    def _lookup(offset: int, intro: str | None = None) -> str | None:
        d = today + timedelta(days=offset)
        base = NUFI_CALENDAR.get(d.strftime("%d-%m-%Y"))
        if base is None:
            return None
        if intro is None:
            return base
        if base.startswith(_default_intro + " "):
            return intro + base[len(_default_intro):]
        return f"{intro}, {base}"

    return {
        "yesterday": _lookup(-1, "Wāha kɑ̌'"),
        "today": _lookup(0),
        "tomorrow": _lookup(1, "Wāhá imbɑ̄"),
    }


@app.post("/api/clean-nufi/text")
def api_clean_nufi_text(req: CleanNufiTextRequest):
    return {
        "input_text": req.text,
        "cleaned_text": _clean_nufi_text(req.text),
    }


@app.post("/api/clean-nufi/file")
async def api_clean_nufi_file(file: UploadFile = File(...)):
    raw_bytes = await file.read()
    source_text = _extract_upload_text(file.filename, raw_bytes)
    cleaned_text = _clean_nufi_text(source_text)
    headers = {
        "Content-Disposition": f'attachment; filename="{_cleaned_download_name(file.filename)}"',
    }
    return Response(
        content=cleaned_text.encode("utf-8-sig"),
        media_type="text/plain; charset=utf-8",
        headers=headers,
    )


@app.head("/api/audio/{word:path}")
def api_audio_head(word: str, audio_id: str | None = None):
    audio_filename = _resolve_audio_filename(word, audio_id=audio_id)
    if not audio_filename:
        return Response(status_code=404)

    key = f"{audio_filename}.mp3"
    if _S3_CLIENT is not None:
        try:
            upstream = _S3_CLIENT.head_object(Bucket=S3_BUCKET_NAME, Key=key)
            return Response(status_code=200, headers=_s3_audio_headers(upstream))
        except NoCredentialsError:
            pass
        except ClientError as exc:
            if _is_not_found_s3_error(exc):
                return Response(status_code=404)
            raise HTTPException(status_code=502, detail="audio storage unavailable") from exc
        except BotoCoreError as exc:
            raise HTTPException(status_code=502, detail="audio storage unavailable") from exc

    url = _build_audio_s3_url(audio_filename)
    try:
        upstream = _AUDIO_HTTP.head(url, timeout=_AUDIO_TIMEOUT, allow_redirects=True)
    except requests.RequestException as exc:
        raise HTTPException(status_code=502, detail=f"audio storage unavailable: {exc}") from exc

    if upstream.status_code == 404:
        return Response(status_code=404)
    if not upstream.ok:
        raise HTTPException(
            status_code=502,
            detail=f"audio storage returned {upstream.status_code}",
        )

    return Response(status_code=200, headers=_audio_response_headers(upstream))


@app.get("/api/audio/{word:path}")
def api_audio_get(word: str, audio_id: str | None = None):
    audio_filename = _resolve_audio_filename(word, audio_id=audio_id)
    if not audio_filename:
        raise HTTPException(status_code=404, detail="audio not found")

    return RedirectResponse(
        url=_build_audio_redirect_url(audio_filename),
        status_code=302,
        headers=_audio_redirect_headers(),
    )


@app.get("/api/stats/frequent-words")
def api_stats_frequent_words(
    min_letters: int = Query(default=3, ge=1, le=32),
    max_letters: int | None = Query(default=None, ge=1, le=32),
    limit: int = Query(default=100, ge=1, le=500),
):
    if max_letters is not None and min_letters > max_letters:
        raise HTTPException(
            status_code=422,
            detail="min_letters must be less than or equal to max_letters",
        )

    alpha_counts = LEXICAL_STATS.get("alpha_counts")
    if not alpha_counts:
        raise HTTPException(status_code=503, detail="lexical stats not loaded")

    payload = tlr.frequent_alpha_words_by_min_letters(
        alpha_counts,
        min_letters=min_letters,
        max_letters=max_letters,
        limit=limit,
    )
    return {
        "total_alpha_tokens": LEXICAL_STATS["total_alpha_tokens"],
        "unique_alpha_word_count": len(LEXICAL_STATS["unique_alpha_words"]),
        **payload,
    }


@app.get("/api/stats/lexical")
def api_stats_lexical():
    top_words = []
    for item in LEXICAL_STATS["top_words"]:
        word, count = str(item).split("\t", 1)
        top_words.append({"word": word, "count": int(count)})

    top_alpha_words = []
    for item in LEXICAL_STATS["top_alpha_words"]:
        word, count = str(item).split("\t", 1)
        top_alpha_words.append({"word": word, "count": int(count)})

    preview_words = []
    for item in LEXICAL_STATS["top_alpha_preview"]:
        word, count = str(item).split("\t", 1)
        preview_words.append({"word": word, "count": int(count)})

    return {
        "total_tokens": LEXICAL_STATS["total_tokens"],
        "total_alpha_tokens": LEXICAL_STATS["total_alpha_tokens"],
        "unique_word_count": len(LEXICAL_STATS["unique_words"]),
        "unique_alpha_word_count": len(LEXICAL_STATS["unique_alpha_words"]),
        "wordcloud_image_url": "/api/stats/wordcloud-image",
        "top_words": top_words,
        "top_alpha_words": top_alpha_words,
        "top_alpha_preview": preview_words,
    }


@app.get("/api/stats/wordcloud-image")
def api_stats_wordcloud_image():
    image_path = _resolve_wordcloud_image_path()
    if image_path is None:
        raise HTTPException(status_code=404, detail="word cloud image not found")
    return FileResponse(image_path, media_type="image/png")


@app.get("/")
def index():
    html_path = BASE_DIR / "static" / "index.html"
    if html_path.exists():
        return HTMLResponse(html_path.read_text(encoding="utf-8"))
    return {"status": "ok", "message": "Put a static/index.html file to serve the frontend."}


@app.get("/frequent-words")
@app.get("/freq")
def frequent_words_page():
    html_path = BASE_DIR / "static" / "frequent-words.html"
    if html_path.exists():
        return HTMLResponse(html_path.read_text(encoding="utf-8"))
    raise HTTPException(status_code=404, detail="frequent words page not found")


@app.get("/stats")
def stats_page():
    html_path = BASE_DIR / "static" / "stats.html"
    if html_path.exists():
        return HTMLResponse(html_path.read_text(encoding="utf-8"))
    raise HTTPException(status_code=404, detail="stats page not found")


@app.get("/clean-nufi")
def clean_nufi_page():
    html_path = BASE_DIR / "static" / "clean-nufi.html"
    if html_path.exists():
        return HTMLResponse(html_path.read_text(encoding="utf-8"))
    raise HTTPException(status_code=404, detail="clean nufi page not found")


@app.get("/date")
def date_page():
    html_path = BASE_DIR / "static" / "date.html"
    if html_path.exists():
        return HTMLResponse(html_path.read_text(encoding="utf-8"))
    raise HTTPException(status_code=404, detail="date page not found")


if __name__ == "__main__":
    uvicorn.run("app:app", host="127.0.0.1", port=APP_PORT, reload=True)
