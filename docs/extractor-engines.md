# Document reader engines

The `extractor` service reads documents for [`/v1/ocr`](documents.md), for redaction of attachments and for the chat's knowledge bases. This page is for operators choosing how it reads them.

It runs with the `redaction` [profile](deployment.md) in `COMPOSE_PROFILES`, whether or not you use redaction. The published image has the default engine, which reads no scans; for scans or complex layouts, [build another image](#building-the-images).

## The engines

| Engine | Image | Reads | Does not read |
|---|---|---|---|
| `markitdown` (default) | `-pattern` (about 1.1 GB) | Word, Excel, PowerPoint, old `.xls` and `.doc`, PDFs with text | scans, pictures |
| markitdown + OCR | `-ocr` (about 1.5 GB) | also scanned PDF pages, PNG and JPEG (RapidOCR) | table structure in scans |
| `docling` | `-docling` (about 3.9 GB) | PDFs with layout and tables, scans, and `.docx`, `.pptx`, `.xlsx` | old `.doc`, `.xls`, `.ppt` |

With Docling, a PDF or Office file it cannot read falls back to markitdown. `.doc` goes to antiword and `.xls` to markitdown in every engine. `.ppt` and encrypted files are refused.

The answer's `extractor` says who read the document and `fallback_reason` why it was not the one asked for. Docling and OCR read **one document at a time** per container; after 60 seconds of waiting, another engine takes the document (`docling busy`).

## Engines as OCR models

Each engine the service can run is an OCR model that clients pick by name:

| Model | Reads with |
|---|---|
| `markitdown` | the plain reader, no OCR |
| `markitdown-ocr` | markitdown with OCR |
| `docling` | Docling |

Only engines the running image reports are offered. A call to another is a 400 `extractor_engine_unavailable`, never read by a different engine, and a privacy rule naming one blocks. You can deactivate, grant and price these models, but not delete them.

## Choosing the engine

A client's choice of model decides. `EXTRACTOR_ENGINE` and `EXTRACTOR_OCR` apply only to calls that name none.

| Setting | Meaning |
|---|---|
| `EXTRACTOR_ENGINE` | `markitdown` (default) or `docling` |
| `EXTRACTOR_OCR` | `rapidocr` or `none`; on by default in `-ocr` and `-docling` images |
| `EXTRACTOR_THREADS` | threads; set it explicitly if you limit CPUs with `cpus:` |
| `EXTRACTOR_MAX_PAGES` | pages OCR or Docling read per document (200); more are `truncated` |
| `EXTRACTOR_TIMEOUT_SECONDS` | time budget per document (300), checked between pages |
| `EXTRACTOR_MAX_BYTES` | largest document (32 MiB). Set it on the `extractor` service in [a `compose.override.yaml`](deployment.md#settings-that-envexample-does-not-list), and raise the 64 MiB [`/v1` body limit](gateway.md#request-size-limits) with it |

Text is capped at 2,000,000 characters. The gateway waits `GATEWAY_EXTRACTOR__TIMEOUT_SECONDS` (180); raise it for `docling` on a small CPU (`./configure --extractor docling` in the deploy kit sets 900). Nothing is downloaded at runtime.

## Building the images

The `-ocr` and `-docling` images are built locally, from the repository root:

```sh
docker build -f services/redaction/Dockerfile \
  --build-arg SPACY_MODELS= --build-arg EXTRACTOR=docling \
  --build-arg WEIGHTS_LICENCES="Apache-2.0; CDLA-Permissive-2.0 (TableFormer)" \
  -t pystino-redaction:docling .
```

Then set these in `deploy/.env` and run `docker compose up -d --wait`:

```sh
EXTRACTOR_IMAGE='pystino-redaction:docling'
EXTRACTOR_ENGINE='docling'
EXTRACTOR_MEM_LIMIT='4g'
GATEWAY_EXTRACTOR__TIMEOUT_SECONDS='900'
```

Rebuild the image when you upgrade Pystino, and run `docker compose pull --ignore-pull-failures` then, because a locally built image cannot be pulled.

`EXTRACTOR` is `none` (default), `ocr` or `docling`. In the deploy kit: `dev/build.sh --docling` (or `--ocr`), then `./configure --extractor docling`.

## Licences

The Python packages are under OSI-approved licences (MIT, Apache-2.0, BSD, MPL-2.0, PSF). The OpenCV wheel bundles FFmpeg libraries under LGPL-2.1. antiword is GPL-2.0 and runs as a separate program. The weights are Apache-2.0, except Docling's table model, offered under CDLA-Permissive-2.0, which allows redistribution but is not OSI-approved. The `-docling` image carries the licence text and a notice at `/opt/extractor-models/`. The `-ocr` image has only Apache-2.0 weights.

## What to expect

On 5 modern cores, Docling reads about 48 text-PDF pages a minute and 12 scanned pages; markitdown reads hundreds of text pages and, with OCR, 16 scanned pages a minute. A small CPU (such as a Celeron N5105) is estimated at two to three times slower, and the first document pays 30 to 60 seconds of model loading. Docling needs about 2 GB of memory; allow `EXTRACTOR_MEM_LIMIT` of 4 GB.
