import base64
import hmac
import json
import os
import random
import re
import time
import urllib.error
import urllib.request
import zlib
from datetime import datetime
from typing import Any
from dotenv import load_dotenv

from fastapi import Depends, FastAPI, HTTPException
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials

from pydantic import BaseModel, Field

from flyer_renderer import PALETTES, build_flyer


# Load environment variables from .env
load_dotenv()

# ---------------------------------------------------------------------------
# Configuration (set these as Render environment variables)
# ---------------------------------------------------------------------------
CLOUDFLARE_ACCOUNT_ID = os.getenv("CLOUDFLARE_ACCOUNT_ID", "").strip()
CLOUDFLARE_API_TOKEN = os.getenv("CLOUDFLARE_API_TOKEN", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
API_KEY = os.getenv("API_KEY", "").strip()

GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.8-flash").strip()
GEMINI_FALLBACK_MODELS = [
    name.strip()
    for name in os.getenv("GEMINI_FALLBACK_MODELS", "gemini-3.5-flash-lite").split(",")
    if name.strip()
]
GEMINI_API_BASE = os.getenv("GEMINI_API_BASE", "https://generativelanguage.googleapis.com/v1beta")
GEMINI_TIMEOUT = int(os.getenv("GEMINI_TIMEOUT", "60"))
GEMINI_RETRIES = int(os.getenv("GEMINI_RETRIES", "4"))
GEMINI_MAX_BACKOFF = 30
GEMINI_RETRY_STATUSES = (408, 429, 500, 502, 503, 504)
GEMINI_OVERLOAD_STATUSES = (429, 503)
CF_IMAGE_MODEL = os.getenv("CF_IMAGE_MODEL", "@cf/black-forest-labs/flux-1-schnell")
CF_IMAGE_STEPS = int(os.getenv("CF_IMAGE_STEPS", "4"))
CF_API_BASE = "https://api.cloudflare.com/client/v4/accounts"
CF_TIMEOUT = int(os.getenv("CF_TIMEOUT", "180"))
CF_RETRIES = int(os.getenv("CF_RETRIES", "3"))
MAX_JOB_TEXT_CHARS = int(os.getenv("MAX_JOB_TEXT_CHARS", "20000"))

PERSON_HINT = os.getenv("PERSON_HINT", "").strip() or None
PERSON_OPTIONS = [
    "smiling woman not more than 30s",
    "smiling man not more than 30s",
]

SCENES = {
    "blue": "in a bright modern office near a window, simple static professional portrait",
    "green": "in a bright community center office near a window",
    "teal": "in a clean modern clinic hallway",
    "purple": "in a modern co-working space with a laptop in the background",
    "orange": "in a stylish hotel lobby",
    "red": "in a tidy site office",
    "yellow": "in a bright minimalist conference room with glass walls",
    "pink": "in a cozy modern office with soft natural lighting",
    "brown": "in a professional university office with bookshelves in the background",
    "black": "in an elegant corporate office with a dark modern interior",
    "white": "in a clean minimalist studio with a neutral background",
    "gray": "in a contemporary business lounge with comfortable seating",
    "navy": "in a high-end executive office with a city view",
    "cyan": "in a bright reception area with modern furniture",
    "lime": "in a welcoming nonprofit organization office",
    "gold": "in a luxury conference room with warm lighting",
    "silver": "in a modern technology office with glass partitions",
    "maroon": "in a professional legal office with wooden bookshelves",
    "coral": "in a creative design studio with colorful details",
    "indigo": "in a modern training room with a presentation screen",
    "olive": "in a peaceful garden office with greenery visible through the window",
    "mint": "in a fresh and bright wellness center reception",
    "violet": "in a sophisticated business meeting room",
    "beige": "in a warm, elegant office with neutral decor",
    "sky": "on a modern rooftop terrace overlooking the city",
    "rose": "in a stylish boutique office with soft natural light",
    "copper": "in an industrial-style office with exposed brick walls",
    "aqua": "in a bright modern workspace with plants and natural light",
    "charcoal": "in a premium corporate boardroom",
    "lavender": "in a calm consultation room with minimalist furniture",
    "emerald": "in a modern financial advisory office",
}

SMALL_WORDS = {"de", "du", "des", "la", "le", "les", "et", "en", "à", "au", "aux", "pour", "sur"}

app = FastAPI(
    title="Job Flyer Generator API",
    description="Generate 1200x1200 recruitment flyers with Cloudflare Workers AI and Pillow.",
    version="1.0.0",
)

security = HTTPBearer()


class GenerateRequest(BaseModel):
    job_text: str = Field(..., min_length=10, max_length=MAX_JOB_TEXT_CHARS)


def require_api_key(
    credentials: HTTPAuthorizationCredentials = Depends(security)
) -> None:
    if not API_KEY:
        raise HTTPException(
            status_code=503,
            detail="API_KEY is not configured on the server."
        )

    if not hmac.compare_digest(credentials.credentials, API_KEY):
        raise HTTPException(
            status_code=401,
            detail="Invalid API key."
        )


def cloudflare_request(model: str, payload: dict[str, Any]) -> dict[str, Any]:
    if not CLOUDFLARE_ACCOUNT_ID:
        raise RuntimeError("Missing CLOUDFLARE_ACCOUNT_ID environment variable.")
    if not CLOUDFLARE_API_TOKEN:
        raise RuntimeError("Missing CLOUDFLARE_API_TOKEN environment variable.")

    url = f"{CF_API_BASE}/{CLOUDFLARE_ACCOUNT_ID}/ai/run/{model}"
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    last_error: Exception | None = None

    for attempt in range(CF_RETRIES + 1):
        req = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={
                "Authorization": f"Bearer {CLOUDFLARE_API_TOKEN}",
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "job-flyer-generator/1.0",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=CF_TIMEOUT) as response:
                raw = response.read()
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise RuntimeError("Cloudflare returned invalid JSON.") from exc

            if data.get("success") is False:
                errors = data.get("errors") or []
                detail = "; ".join(
                    str(item.get("message", item)) if isinstance(item, dict) else str(item)
                    for item in errors
                )
                raise RuntimeError(f"Cloudflare API error: {detail or str(data)[:500]}")

            result = data.get("result")
            if not isinstance(result, dict):
                raise RuntimeError(f"Unexpected Cloudflare response: {str(data)[:500]}")
            return result

        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:1000]
            last_error = RuntimeError(f"Cloudflare HTTP {exc.code}: {detail}")
            if exc.code not in (408, 429, 500, 502, 503, 504) or attempt >= CF_RETRIES:
                raise last_error from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            last_error = RuntimeError(f"Cloudflare network/timeout error: {exc}")
            if attempt >= CF_RETRIES:
                raise last_error from exc

        delay = min(20, 2 ** attempt) + random.uniform(0, 0.5)
        time.sleep(delay)

    raise last_error or RuntimeError("Cloudflare request failed.")


def extract_json_object(raw_output: str) -> dict[str, Any]:
    if not raw_output or not raw_output.strip():
        raise ValueError("The AI returned an empty response.")
    cleaned = re.sub(r"```(?:json)?\s*|\s*```", "", raw_output, flags=re.IGNORECASE).strip()
    decoder = json.JSONDecoder()
    start = cleaned.find("{")
    while start != -1:
        try:
            data, _ = decoder.raw_decode(cleaned[start:])
            if isinstance(data, dict):
                return data
        except json.JSONDecodeError:
            pass
        start = cleaned.find("{", start + 1)
    raise ValueError(f"The AI did not return a valid JSON object. Raw output: {raw_output[:1500]}")


class GeminiError(RuntimeError):
    """Gemini call failure, keeping the upstream HTTP status when there is one."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def gemini_backoff(attempt: int, headers: Any = None) -> float:
    delay = min(GEMINI_MAX_BACKOFF, 2 ** attempt) + random.uniform(0, 0.5)
    retry_after = headers.get("Retry-After") if headers else None
    try:
        delay = max(delay, min(GEMINI_MAX_BACKOFF, float(retry_after)))
    except (TypeError, ValueError):
        pass
    return delay


def gemini_request(payload: dict[str, Any]) -> dict[str, Any]:
    if not GEMINI_API_KEY:
        raise GeminiError("Missing GEMINI_API_KEY environment variable.")

    models = list(dict.fromkeys([GEMINI_MODEL, *GEMINI_FALLBACK_MODELS]))
    last_error: GeminiError | None = None
    for model in models:
        try:
            return gemini_generate(model, payload)
        except GeminiError as exc:
            last_error = exc
            # A model that is out of capacity should not fail the whole request
            # while another configured model can still answer.
            if exc.status_code not in GEMINI_OVERLOAD_STATUSES:
                raise
    raise last_error or GeminiError("Gemini request failed.")


def gemini_generate(model: str, payload: dict[str, Any]) -> dict[str, Any]:
    url = f"{GEMINI_API_BASE.rstrip('/')}/models/{model}:generateContent"
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    last_error: GeminiError | None = None

    for attempt in range(GEMINI_RETRIES + 1):
        req = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={
                "x-goog-api-key": GEMINI_API_KEY,
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "job-flyer-generator/1.0",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=GEMINI_TIMEOUT) as response:
                raw = response.read()
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise GeminiError("Gemini returned invalid JSON.") from exc
            if not isinstance(data, dict):
                raise GeminiError(f"Unexpected Gemini response: {str(data)[:500]}")
            return data

        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:1000]
            last_error = GeminiError(
                f"Gemini HTTP {exc.code} ({model}): {detail}", exc.code
            )
            if exc.code not in GEMINI_RETRY_STATUSES or attempt >= GEMINI_RETRIES:
                raise last_error from exc
            delay = gemini_backoff(attempt, exc.headers)
        except (urllib.error.URLError, TimeoutError) as exc:
            last_error = GeminiError(f"Gemini network/timeout error ({model}): {exc}")
            if attempt >= GEMINI_RETRIES:
                raise last_error from exc
            delay = gemini_backoff(attempt)

        time.sleep(delay)

    raise last_error or GeminiError("Gemini request failed.")


def gemini_text_from_response(data: dict[str, Any]) -> str:
    feedback = data.get("promptFeedback") or {}
    block_reason = feedback.get("blockReason")
    if block_reason:
        raise RuntimeError(f"Gemini blocked the prompt: {block_reason}")

    candidates = data.get("candidates") or []
    if not candidates:
        raise RuntimeError(f"Gemini returned no candidates: {str(data)[:800]}")

    candidate = candidates[0] or {}
    parts = (candidate.get("content") or {}).get("parts") or []
    text = "".join(
        str(part.get("text"))
        for part in parts
        if isinstance(part, dict) and part.get("text") and not part.get("thought")
    ).strip()
    if not text:
        finish_reason = candidate.get("finishReason")
        raise RuntimeError(f"Gemini returned no usable text (finishReason={finish_reason}).")
    return text


def generate_job_json(prompt: str) -> dict[str, Any]:
    generation_config: dict[str, Any] = {
        "temperature": 0.1,
        "maxOutputTokens": 2048,
        "responseMimeType": "application/json",
        "responseFormat": {"text": {"mimeType": "APPLICATION_JSON", "schema": JOB_SCHEMA}},
    }
    payload = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": generation_config,
    }
    try:
        data = gemini_request(payload)
    except GeminiError as exc:
        # Some models reject the schema field; keep plain JSON mode as a fallback.
        if exc.status_code != 400:
            raise
        generation_config.pop("responseFormat", None)
        data = gemini_request(payload)
    return extract_json_object(gemini_text_from_response(data))


def clean_text(value: Any) -> str:
    value = str(value or "").strip().rstrip(".;").strip()
    return re.sub(r"(?<=\w)'(?=\w)", "’", value)


def as_list(value: Any) -> list[str]:
    if not value:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [str(item) for item in value if item]
    return [str(value)]


def clean_list(value: Any, limit: int) -> list[str]:
    return [clean_text(item) for item in as_list(value)[:limit] if clean_text(item)]


def title_case_fr(title: str) -> str:
    words = title.split()
    return " ".join(
        word if index > 0 and word.lower() in SMALL_WORDS else word[:1].upper() + word[1:]
        for index, word in enumerate(words)
    )


def pick_palette(data: dict[str, Any]) -> str:
    theme = str(data.get("theme") or "").strip().lower()
    if theme in PALETTES:
        return theme
    seed = str(data.get("company") or data.get("title") or "x")
    keys = sorted(PALETTES)
    return keys[zlib.crc32(seed.encode("utf-8")) % len(keys)]


def build_photo_prompt(base: str, person: str, palette_name: str) -> str:
    palette_word = PALETTES[palette_name]["word"]
    return (
        f"Photorealistic editorial portrait of a {person}, wearing a plain {palette_word} polo shirt, "
        f"relaxed open shoulders, {SCENES[palette_name]}. {base}. "
        "Bright natural daylight, shallow depth of field, 50mm lens, crisp focus, portrait orientation. "
        "Position the person on the right side of the photo, leaving clean negative space on the left. "
        "Frame the person from the waist up. Both hands must remain completely outside the frame or fully hidden. "
        "Do not show hands, fingers, palms, or hand gestures. One person, exactly two arms, natural static pose. "
        "No object manipulation, no duplicated limbs, no extra hands."
    )


JOB_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "company": {
            "type": "string",
            "description": "Hiring company name exactly as written. Empty string if absent.",
        },
        "title": {
            "type": "string",
            "description": "Job title only, without reference codes, contract type or location.",
        },
        "location": {
            "type": "string",
            "description": "Workplace city or area. Empty string if absent.",
        },
        "level": {
            "type": "array",
            "maxItems": 2,
            "items": {"type": "string"},
            "description": "ONLY the diploma/education explicitly written in the text; [] if none.",
        },
        "profile": {
            "type": "array",
            "maxItems": 3,
            "items": {"type": "string"},
            "description": "Required profile/skills explicitly written in the text; [] if none.",
        },
        "experience": {
            "type": "array",
            "maxItems": 2,
            "items": {"type": "string"},
            "description": "ONLY explicit experience requirements; [] if none.",
        },
        "missions": {
            "type": "array",
            "maxItems": 3,
            "items": {"type": "string"},
            "description": "Short action phrases summarising the main tasks; [] if none.",
        },
        "contract": {
            "type": "string",
            "description": "Contract type such as CDI, CDD or Stage. Empty string if absent.",
        },
        "deadline": {
            "type": "string",
            "description": "Application deadline as written. Empty string if absent.",
        },
        "contact": {
            "type": "string",
            "description": "Contact details or application instructions as written. Empty string if absent.",
        },
        "theme": {
            "type": "string",
            "enum": sorted(PALETTES),
            "description": (
                "blue=commerce/finance/banque/assurance, green=ONG/social/environnement/agriculture, "
                "teal=sante/medical, purple=tech/IT/creatif, orange=restauration/hotellerie/evenementiel, "
                "red=industrie/BTP/securite"
            ),
        },
        "image_prompt": {
            "type": "string",
            "description": (
                "English: photorealistic editorial photo of a person professionally working in this exact role, "
                "bright natural daylight, shallow depth of field, 50mm lens, crisp focus, portrait orientation. "
                "Position the person on the right side of the photo, leaving clean negative space on the left. "
                "Show one simple, natural and static working pose. Frame the person from the waist up. "
                "Both hands must be completely outside the frame or naturally hidden. Do not show hands, fingers, "
                "palms, or detailed hand gestures. The person must have exactly two arms, with no duplicated or extra "
                "limbs. Avoid complex interactions or object manipulation. Do not mention gender, clothing color, "
                "or country."
            ),
        },
    },
    "required": [
        "company",
        "title",
        "location",
        "level",
        "profile",
        "experience",
        "missions",
        "contract",
        "deadline",
        "contact",
        "theme",
        "image_prompt",
    ],
    "propertyOrdering": [
        "company",
        "title",
        "location",
        "level",
        "profile",
        "experience",
        "missions",
        "contract",
        "deadline",
        "contact",
        "theme",
        "image_prompt",
    ],
}


def parse_job_and_build_prompt(raw_job_text: str) -> dict[str, Any]:
    compact_job = " | ".join(line.strip() for line in raw_job_text.strip().splitlines() if line.strip())
    prompt = (
        "Extract this job offer into ONE valid JSON object that follows the response schema. "
        "Use ONLY information present in the text. Never invent diplomas, years of experience, skills, "
        'deadlines or contacts; use "" or [] when a value is absent. Keep every value short. '
        f"Job text: {compact_job}"
    )
    data = generate_job_json(prompt)

    data["level"] = clean_list(data.get("level"), 2)
    data["profile"] = clean_list(data.get("profile"), 3)
    data["experience"] = clean_list(data.get("experience"), 2)
    data["missions"] = clean_list(data.get("missions"), 3)
    data["title"] = title_case_fr(clean_text(data.get("title") or "Offre d'emploi"))
    data["company"] = clean_text(data.get("company"))
    data["location"] = clean_text(data.get("location"))
    data["contract"] = clean_text(data.get("contract"))
    data["deadline"] = clean_text(data.get("deadline"))
    data["contact"] = clean_text(data.get("contact"))

    palette_name = pick_palette(data)
    person = PERSON_HINT or random.choice(PERSON_OPTIONS)
    base = clean_text(data.get("image_prompt")) or (
        f"A person professionally working as {data['title']}, authentic expression"
    )
    data["theme"] = palette_name
    data["person"] = person
    data["image_prompt"] = build_photo_prompt(base, person, palette_name)
    return data


def generate_image_cloudflare(prompt: str) -> bytes:
    result = cloudflare_request(
        CF_IMAGE_MODEL,
        {"prompt": prompt[:2048], "steps": max(1, min(CF_IMAGE_STEPS, 8))},
    )
    image_b64 = result.get("image")
    if not isinstance(image_b64, str) or not image_b64:
        raise RuntimeError(f"Cloudflare Flux returned no image: {str(result)[:1000]}")
    try:
        image_bytes = base64.b64decode(image_b64, validate=True)
    except (ValueError, base64.binascii.Error) as exc:
        raise RuntimeError("Cloudflare returned invalid Base64 image data.") from exc

    # Verify image bytes before handing them to Pillow.
    from io import BytesIO
    from PIL import Image
    try:
        with Image.open(BytesIO(image_bytes)) as image:
            image.verify()
        with Image.open(BytesIO(image_bytes)) as image:
            if image.format not in ("JPEG", "PNG", "WEBP"):
                raise RuntimeError(f"Unsupported generated image format: {image.format}")
    except Exception as exc:
        raise RuntimeError("Cloudflare returned an invalid image file.") from exc
    return image_bytes


@app.get("/")
def root():
    return {"service": "job-flyer-generator", "status": "online", "docs": "/docs"}


@app.get("/health")
def health():
    return {"ok": True, "service": "job-flyer-generator"}


@app.post("/generate-job-flyer", dependencies=[Depends(require_api_key)])
def generate_job_flyer(request: GenerateRequest):
    started = time.time()
    try:
        job_data = parse_job_and_build_prompt(request.job_text)
        photo_bytes = generate_image_cloudflare(job_data["image_prompt"])
        png_bytes = build_flyer(job_data, photo_bytes)
        filename = f"offre_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
        return {
            "success": True,
            "data": {
                "filename": filename,
                "mime_type": "image/png",
                "width": 1200,
                "height": 1200,
                "image_base64": base64.b64encode(png_bytes).decode("ascii"),
                "job": job_data,
            },
            "meta": {
                "model_text": GEMINI_MODEL,
                "model_image": CF_IMAGE_MODEL,
                "duration_seconds": round(time.time() - started, 2),
            },
        }
    except HTTPException:
        raise
    except GeminiError as exc:
        if exc.status_code in GEMINI_OVERLOAD_STATUSES:
            raise HTTPException(
                status_code=503,
                detail=f"Gemini is temporarily overloaded, please retry shortly. {exc}",
                headers={"Retry-After": "20"},
            ) from exc
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except Exception as exc:
        # Keep API responses useful without exposing credentials.
        raise HTTPException(status_code=502, detail=str(exc)) from exc
