# Job Flyer Generator API — Render

A single FastAPI service that runs the complete recruitment-flyer pipeline:

1. Accepts raw job-offer text.
2. Extracts structured job data with Gemini (`gemini-3.8-flash` by default) using a JSON response schema.
3. Chooses the theme palette and person, then builds the photo prompt.
4. Generates the photo with `@cf/black-forest-labs/flux-1-schnell`.
5. Composes the 1200×1200 PNG with Pillow, preserving the original flyer layout logic.
6. Returns the PNG as Base64 inside JSON.

No n8n instance and no separate Pillow service are required. n8n can call this API as a normal HTTP endpoint if desired.

## Deploy to Render

### Option A — Blueprint (recommended)

1. Push this folder to a GitHub/GitLab repository.
2. In Render, choose **New → Blueprint** and connect the repository.
3. Render detects `render.yaml` and creates the web service.
4. Enter `GEMINI_API_KEY`, `CLOUDFLARE_ACCOUNT_ID` and `CLOUDFLARE_API_TOKEN` when prompted.
5. `API_KEY` is generated automatically by the Blueprint. Copy it from the service's Environment page after creation.
6. Deploy.

### Option B — Create a Web Service manually

- Runtime: Python 3
- Build command: `pip install -r requirements.txt`
- Start command: `uvicorn main:app --host 0.0.0.0 --port $PORT`
- Health check path: `/health`

Add these environment variables in Render:

| Key | Value |
|---|---|
| `GEMINI_API_KEY` | Gemini API key from Google AI Studio |
| `GEMINI_MODEL` | `gemini-3.8-flash` |
| `GEMINI_FALLBACK_MODELS` | `gemini-3.5-flash-lite` (comma-separated; tried when `GEMINI_MODEL` is overloaded) |
| `GEMINI_TIMEOUT` | `60` |
| `GEMINI_RETRIES` | `4` |
| `CLOUDFLARE_ACCOUNT_ID` | Your Cloudflare account ID |
| `CLOUDFLARE_API_TOKEN` | Cloudflare API token with Workers AI permissions |
| `API_KEY` | A long random secret used by API clients |
| `CF_IMAGE_MODEL` | `@cf/black-forest-labs/flux-1-schnell` |
| `CF_IMAGE_STEPS` | `4` |
| `CF_TIMEOUT` | `180` |
| `CF_RETRIES` | `3` |

Never commit `.env` or hardcode Gemini/Cloudflare credentials in source code.

## API

### Health check

`GET https://YOUR-SERVICE.onrender.com/health`

### Generate a flyer

`POST https://YOUR-SERVICE.onrender.com/generate-job-flyer`

Headers:

```http
Authorization: Bearer YOUR_API_KEY
Content-Type: application/json
```

Body:

```json
{
  "job_text": "OPTISERV MADAGASCAR recrute : TÉLÉSECRÉTAIRE MÉDICALE BILINGUE FRANÇAIS-ANGLAIS – CDI"
}
```

Successful response (shortened):

```json
{
  "success": true,
  "data": {
    "filename": "offre_20261201_173000.png",
    "mime_type": "image/png",
    "width": 1200,
    "height": 1200,
    "image_base64": "iVBORw0KGgo...",
    "job": {
      "company": "OPTISERV MADAGASCAR",
      "title": "Télésecrétaire Médicale Bilingue",
      "theme": "teal"
    }
  },
  "meta": {
    "model_text": "gemini-3.8-flash",
    "model_image": "@cf/black-forest-labs/flux-1-schnell",
    "duration_seconds": 35.2
  }
}
```

### JavaScript example

```js
const response = await fetch(
  "https://YOUR-SERVICE.onrender.com/generate-job-flyer",
  {
    method: "POST",
    headers: {
      "Authorization": `Bearer ${process.env.JOB_FLYER_API_KEY}`,
      "Content-Type": "application/json"
    },
    body: JSON.stringify({ job_text: "Your complete job offer text..." })
  }
);

const result = await response.json();
if (!response.ok) throw new Error(result.detail || "Flyer generation failed");

const imageDataUrl = `data:${result.data.mime_type};base64,${result.data.image_base64}`;
```

### cURL example

```bash
curl -X POST "https://YOUR-SERVICE.onrender.com/generate-job-flyer" \
  -H "Authorization: Bearer YOUR_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"job_text":"Your complete job offer text..."}'
```

## Notes

- API key authentication uses the `Authorization: Bearer ...` header and constant-time comparison.
- The Cloudflare token is only used server-side and is never returned to callers.
- The generated image is returned as Base64 in JSON. Base64 increases payload size by roughly one third; clients should avoid logging the response body.
- Generation can take longer than an ordinary API request because it includes two AI inference calls. Use a paid Render instance for reliable production workloads and test the end-to-end request duration with your Cloudflare account. Render free web services spin down after inactivity, so the first request may be delayed while the service wakes.
- Gemini `429`/`503` ("high demand") responses are retried with exponential backoff, then the models in `GEMINI_FALLBACK_MODELS` are tried in order. If every model is still overloaded the API answers `503` with a `Retry-After` header instead of a generic `502`.
- If your Render plan/proxy imposes a request duration limit shorter than the generation time, use an asynchronous job pattern (`POST` returns a job ID, then poll a status endpoint) rather than keeping the HTTP request open.
- The service is synchronous by design; avoid setting multiple Uvicorn workers on a small instance until memory and concurrency are measured.
- Optional fonts: place `Poppins-ExtraBold.ttf`, `Poppins-Regular.ttf`, `Montserrat-ExtraBold.ttf`, or `Montserrat-Regular.ttf` in a `fonts/` folder. Otherwise the renderer falls back to DejaVu Sans.
