# Documents

For developers. `POST /v1/ocr` turns a document into text. It is metered per page and serves two backends: an OCR model at a provider (Mistral's shape, or [Eden AI's](routers.md#eden-ai-ocr-and-decision-models), translated) or this deployment's own [document reader](extractor-engines.md).

Each OCR model's entry in `GET /v1/models` carries `ocr.page_selection`: `true` when it honours `pages` (a list of indices or a range such as `"0-5"`). When `false` (the built-in reader, Eden AI), send the request without `pages` and keep the pages you want.

[Privacy rules](privacy-routing.md) can choose another extractor or block a file.

## Document extraction: which formats are read

The built-in reader accepts documents sent in the request as a base64 data URI; links are refused. It detects the format from the file's bytes, not its name.

| Format | Read? |
|---|---|
| Word `.docx`, `.doc` | yes |
| Excel `.xlsx`, `.xls` | yes |
| PowerPoint `.pptx` | yes |
| PDF with a text layer | yes |
| PowerPoint `.ppt`, password-protected Office files | no: save as `.pptx`, remove the password |
| Scans and images | only with [OCR](extractor-engines.md); otherwise `no_text_layer` |

A document that is not read returns a 422, never empty text. `error.code` is `unsupported_document`, `unreadable_document`, `no_text_layer` or `document_too_large`, and `error.message` says why.

### PDFs with scanned pages: page images

A client with a vision model can ask the built-in reader to draw the pages that have no text, by adding `"page_images": {"max_pages": 20, "long_side": 1280}` (at most 50 pages, 2048 pixels). A page with about 40 non-blank characters or fewer counts as an image.

```json
{"pages": [{"index": 0, "markdown": "typed cover sheet"}, {"index": 1, "markdown": ""}],
 "page_images": [{"page": 2, "mime": "image/jpeg", "data": "<base64>"}],
 "page_count": 2, "truncated": false, "usage_info": {"pages_processed": 2}}
```

`page_images[].page` counts from 1. `truncated` means more pages were images than were returned (the page limit, or about 15 MB). Without `page_images`, a scan is refused. A provider's OCR model never gets this field.

**Redaction cannot inspect images.** The pictures go back to the caller, who may send them to a vision model unscreened. If you rely on redaction, do not grant the built-in reader to callers who may send `page_images`.
