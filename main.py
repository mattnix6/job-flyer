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
API_KEY = os.getenv("API_KEY", "").strip()

CF_TEXT_MODEL = os.getenv("CF_TEXT_MODEL", "@cf/zai-org/glm-4.7-flash")
CF_IMAGE_MODEL = os.getenv("CF_IMAGE_MODEL", "@cf/black-forest-labs/flux-1-schnell")
CF_IMAGE_STEPS = int(os.getenv("CF_IMAGE_STEPS", "4"))
CF_API_BASE = "https://api.cloudflare.com/client/v4/accounts"
CF_TIMEOUT = int(os.getenv("CF_TIMEOUT", "180"))
CF_RETRIES = int(os.getenv("CF_RETRIES", "3"))
MAX_JOB_TEXT_CHARS = int(os.getenv("MAX_JOB_TEXT_CHARS", "20000"))

PERSON_HINT = os.getenv("PERSON_HINT", "").strip() or None
PERSON_OPTIONS = [
    "smiling Malagasy woman not more than 30s",
    "smiling Malagasy man not more than 30s",
]

SCENES = {
    "blue": "in a bright modern office near a window, simple static professional portrait",
    "green": "in a bright community center office near a window",
    "teal": "in a clean modern clinic hallway",
    "purple": "in a modern co-working space with a laptop in the background",
    "orange": "in a stylish hotel lobby",
    "red": "in a tidy site office",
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


def generate_text_cloudflare(prompt: str) -> str:
    result = cloudflare_request(
        CF_TEXT_MODEL,
        {"prompt": prompt, "max_tokens": 1400, "temperature": 0.1, "top_p": 0.9},
    )
    response = result.get("response")
    if not response and isinstance(result.get("choices"), list) and result["choices"]:
        choice = result["choices"][0]
        if isinstance(choice, dict):
            response = (choice.get("message") or {}).get("content") or choice.get("text")
    if not isinstance(response, str) or not response.strip():
        raise RuntimeError(f"The text model returned no usable response: {str(result)[:800]}")
    return response.strip()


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


def parse_job_and_build_prompt(raw_job_text: str) -> dict[str, Any]:
    compact_job = " | ".join(line.strip() for line in raw_job_text.strip().splitlines() if line.strip())
    prompt = (
        "Extract this job offer into ONE valid JSON object with exactly these keys: "
        '"company" (string), "title" (string, job title only, without reference codes), '
        '"location" (string), '
        '"level" (array of MAX 2 short sentences: ONLY the diploma/education explicitly written in the text, otherwise []), '
        '"profile" (array of MAX 3 short sentences from the required profile/skills, else []), '
        '"experience" (array of MAX 2 short sentences: ONLY explicit experience requirements, else []), '
        '"missions" (array of MAX 3 short action phrases summarising the main tasks, else []), '
        '"contract" (string, e.g. CDI/CDD/Stage), "deadline" (string, empty if none), "contact" (string, empty if none), '
        '"theme" (one of: blue, green, orange, purple, teal, red. '
        "blue=commerce/finance/banque/assurance, green=ONG/social/environnement/agriculture, "
        "teal=sante/medical, purple=tech/IT/creatif, orange=restauration/hotellerie/evenementiel, "
        "red=industrie/BTP/securite), "
        '"image_prompt" (English: photorealistic editorial photo of a person professionally working in this exact role, '
        "bright natural daylight, shallow depth of field, 50mm lens, crisp focus, portrait orientation. "
        "Position the person on the right side of the photo, leaving clean negative space on the left. "
        "Show one simple, natural and static working pose. Frame the person from the waist up. "
        "Both hands must be completely outside the frame or naturally hidden. Do not show hands, fingers, palms, "
        "or detailed hand gestures. The person must have exactly two arms, with no duplicated or extra limbs. "
        "Avoid complex interactions or object manipulation. Do not mention gender, clothing color, or country.) "
        "Use ONLY information present in the text. Never invent diplomas, years of experience or skills; use [] when absent. "
        f"Return ONLY raw JSON. Job text: {compact_job}"
    )
    data = extract_json_object(generate_text_cloudflare(prompt))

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
                "model_text": CF_TEXT_MODEL,
                "model_image": CF_IMAGE_MODEL,
                "duration_seconds": round(time.time() - started, 2),
            },
        }
    except HTTPException:
        raise
    except Exception as exc:
        # Keep API responses useful without exposing credentials.
        raise HTTPException(status_code=502, detail=str(exc)) from exc
