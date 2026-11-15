# Automation & Verification Scripts

This directory contains end-to-end verification tools and reproducible demo recording scripts for NLPForge.

---

## Verification Tools

These scripts run against a live running stack (e.g. after `docker compose up -d`).

### 1. `smoke_test.py`

End-to-end smoke test through the Next.js reverse proxy (`http://localhost:3000`).

- **Purpose**: Exercises the full user workflow from web entry point to data deletion:
  1. Validates the landing page renders with expected product messaging.
  2. Authenticates as the demo tenant (`demo@nlpforge.dev`).
  3. Tests API template listing without trailing slashes.
  4. Executes semantic routing and grounded extraction on sample queries.
  5. Creates a custom API template (`Track_Shipment`).
  6. Uploads utterance dataset with path-traversal safety checks (`../../evil.csv`).
  7. Polls for automatic vector embedding completion in pgvector.
  8. Routes a query to the newly created user template and validates parameter extraction.
  9. Confirms dashboard statistics reflect newly embedded vectors.
  10. Cleans up by deleting the test dataset and template.
- **Prerequisites**:
  ```bash
  pip install httpx
  ```
- **Usage**:
  ```bash
  python scripts/smoke_test.py [BASE_URL]
  # Defaults to http://localhost:3000
  ```

### 2. `tenancy_check.py`

Comprehensive multi-tenant isolation audit across 43 API endpoints.

- **Purpose**: Proves that one tenant cannot access, modify, or leak another tenant's resources:
  1. Registers two isolated users (`Alice` and `Bob`) via the zero-SMTP on-screen verification flow.
  2. Alice creates a private template (`Alice_Private_Booking`), uploads utterances, triggers background dataset generation, and configures an LLM connection (`alice-llm`).
  3. Bob probes all 43 endpoints attempting to read, update, trigger, or delete Alice's templates, datasets, embeddings, Celery jobs, CSV files, and LLM connections.
  4. Asserts that every attempt by Bob returns an error (`401`, `403`, `404`, or `422`), no response body contains Alice's identifiers, and Alice's data remains unmodified.
- **Prerequisites**:
  ```bash
  pip install httpx
  ```
- **Usage**:
  ```bash
  python scripts/tenancy_check.py [BASE_URL]
  # Defaults to http://localhost:8000
  ```

---

## Demo & Media Generation

Scripts used to generate the high-resolution demo assets in `docs/demo.gif`.

### 3. `record_demo.mjs`

Automated browser interaction script using Playwright.

- **Purpose**: Records a deterministic video walkthrough of the core product features:
  - Landing page navigation and demo account login.
  - Semantic routing and rules-first parameter extraction.
  - Grounding inspection showing missing fields reported rather than hallucinated.
  - Live model catalogue exploration across 20+ providers.
  - Switching embedding models and handling dataset model mismatches.
- **Prerequisites**:
  ```bash
  npm install playwright
  npx playwright install chromium
  ```
- **Usage**:
  ```bash
  node scripts/record_demo.mjs [TARGET_URL]
  # Outputs demo.webm
  ```

### 4. `video_to_gif.py`

Optimized video-to-GIF converter with noise filtering and palette deduplication.

- **Purpose**: Converts recorded video (`demo.webm`) into a compact, artifact-free GIF (`docs/demo.gif`):
  - Uses Playwright's bundled `ffmpeg` or system `ffmpeg` to extract frames.
  - Identifies static frames and collapses repeated durations to drastically reduce file size without motion stutter.
  - Applies a unified median-cut color palette across representative keyframes to avoid color shimmer.
- **Prerequisites**:
  ```bash
  pip install pillow
  ```
- **Usage**:
  ```bash
  python scripts/video_to_gif.py demo.webm docs/demo.gif [--fps 8] [--width 1000] [--colors 128]
  ```
