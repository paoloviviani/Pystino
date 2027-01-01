// Sections that moved to another page of this site. A link to an old address
// keeps working: on the old page, a hash that names no element here is looked
// up below and sent to where the text is now.
//
// Shape: { "<old page>": { "<old heading id>": "<new page>/#<heading id>" } }.
// The site root is "index". "*" is where every other hash of a page that no
// longer has content goes. scripts/docs-check-moved.py checks that every target
// exists; run it after `mkdocs build`. Add an entry whenever a published
// heading moves to another page, and keep the old ones: links to them exist.
const MOVED_SECTIONS = {
	"accounting-and-quotas": {
		"accounting-and-quotas": "accounting-and-quotas/#accounting",
		"three-cost-figures-one-meaning-each": "prices/#three-cost-figures-one-meaning-each",
		"two-prompt-conventions-and-they-are-opposites": "prices/#what-is-billed",
		"images-a-price-per-image-and-per-extra-megapixel": "images/#price-of-an-image",
		"audio-a-price-per-minute": "speech/#price-of-audio",
		"web-search-a-price-per-request": "prices/#web-search-a-price-per-request",
		"abandoned-streams": "prices/#estimated-figures",
		"money-is-a-string-end-to-end": "accounting-and-quotas/#running-without-a-ledger",
		"usage-tags-a-sessions-own-cost": "your-usage/#usage-tags-a-sessions-own-cost",
		"quotas": "quotas/#quotas",
		"group-rules-the-total-or-each-member": "quotas/#group-rules-the-total-or-each-member",
		"everyones-own-ceiling-a-global-rule-per-user": "quotas/#everyones-own-ceiling-a-global-rule-per-user",
		"overriding-the-per-user-ceiling-for-one-person": "quotas/#overriding-the-per-user-ceiling-for-one-person",
		"quotas-users-set-on-themselves": "quotas/#quotas-users-set-on-themselves",
		"rebuilds-replace-they-never-add": "quotas/#quota-health-and-reconcile",
		"quota-health-and-reconcile": "quotas/#quota-health-and-reconcile",
		"stale-requests-are-closed-and-their-reservation-handed-back": "quotas/#quota-health-and-reconcile",
		"what-a-request-reserves-and-how-far-a-cap-can-be-passed": "quotas/#what-a-request-reserves-and-how-far-a-cap-can-be-passed",
		"what-the-comparison-covers": "accounting-and-quotas/#reconciliation",
	},
	"billing-groups": {
		"billing-groups-what-pays-what-is-admitted-what-shows": "billing-groups/",
	},
	"bundled-accounts": {
		"bundled-accounts-the-users-page": "bundled-accounts/",
	},
	"byok": {
		"bring-your-own-key": "byok/",
		"for-administrators": "byok-admin/",
		"the-capability": "byok-admin/#the-capability",
		"the-network-guard": "byok-admin/#the-network-guard",
		"what-a-member-may-add": "byok/",
		"what-is-excluded-and-where": "byok-admin/#what-is-recorded",
		"administrators-view": "byok-admin/#seeing-and-holding",
		"capability-and-errors": "byok-admin/#the-capability",
		"endpoints": "byok/",
		"administrators": "byok-admin/",
	},
	"coding-agents": {
		"coding-agents-what-the-gateway-provides": "coding-agents/",
		"where-the-rest-of-it-is-documented": "coding-agents/",
	},
	"decision-models": {
		"providers": "decision-models/",
	},
	"deployment": {
		"serving-chats-you-dont-deploy-here": "deployment/",
	},
	"extractor-engines": {
		"document-extractor-engines": "extractor-engines/",
		"measured-performance": "extractor-engines/",
		"tests": "extractor-engines/",
	},
	"gateway": {
		"gateway": "gateway/",
		"a-models-name-and-its-display-name": "models/#a-models-name-and-its-display-name",
		"providers-and-plugins": "providers/#providers-and-plugins",
		"a-provider-that-is-out-of-credit": "providers/#a-provider-that-is-out-of-credit",
		"the-provider-catalogue": "provider-catalogue/",
		"refreshing-prices-from-the-provider": "providers/#refreshing-prices-from-the-provider",
		"importing-models-from-a-providers-catalogue": "models/#adding-models",
		"anthropic-models-over-chat-completions": "chat/",
		"reranking-v1rerank": "embeddings/#reranking-v1rerank",
		"speech-to-text-v1audiotranscriptions": "speech/#speech-to-text-v1audiotranscriptions",
		"streaming-transcription-v1realtime": "speech/#streaming-transcription-v1realtime",
		"router-providers-and-routing-fields": "routers/#router-fields",
		"images-v1imagesgenerations": "images/",
		"document-extraction-which-formats-are-read": "documents/#document-extraction-which-formats-are-read",
		"pdfs-with-scanned-pages-page-images": "documents/#pdfs-with-scanned-pages-page-images",
		"things-that-are-easy-to-get-wrong-and-where-they-are-handled": "gateway/",
		"layout": "development/",
		"known-gaps": "operations/",
	},
	"getting-started": {
		"where-to-next": "getting-started/",
	},
	"identity": {
		"identity-who-users-are-and-who-administers": "identity/",
		"chat-only-people": "groups/#chat-only-people",
		"console-access": "groups/#console-access",
		"groups": "groups/",
		"mapping-the-providers-groups": "groups/#mapping-the-providers-groups",
		"the-default-group": "groups/#the-default-group",
		"merging-and-deleting-accounts": "accounts-recovery/#merging-and-deleting-accounts",
		"the-audit-trail": "accounts-recovery/#the-audit-trail",
		"break-glass": "accounts-recovery/#break-glass",
		"the-command-line": "accounts-recovery/#the-command-line",
	},
	"index": {
		"the-four-ideas-that-carry-the-design": "index/",
	},
	"metrics": {
		"how-active-callers-are-counted": "metrics/#active-callers-and-several-workers",
		"several-workers": "metrics/#active-callers-and-several-workers",
		"later-opentelemetry": "metrics/",
	},
	"model-aliases": {
		"3-fallback": "failover/#what-falls-back",
		"a-target-that-keeps-failing": "failover/#a-target-that-keeps-failing",
		"configuring-failover-and-the-breaker": "failover/#configuring-failover-and-the-breaker",
		"what-the-ledger-and-the-request-log-say": "model-aliases/#records",
		"where-routing-applies": "model-aliases/#routing-several-targets-per-alias",
		"rules-that-stay": "model-aliases/#routing-several-targets-per-alias",
		"in-the-console": "model-aliases/",
		"compatibility-notes": "model-aliases/#admin-api",
	},
	"oidc-generic-provider": {
		"identity-the-oidc-provider": "oidc-generic-provider/",
	},
	"operations": {
		"verifying-a-change": "development/",
		"the-per-request-database-budget": "development/",
		"performance-in-one-page": "performance/",
		"known-open-items": "operations/",
		"where-decisions-live": "development/",
	},
	"performance": {
		"what-the-gateway-costs-measured": "performance/",
		"method-and-why-it-is-cpu-rather-than-throughput": "performance/",
		"how-this-compares-and-to-what": "performance/",
		"how-these-were-taken": "performance/",
		"what-is-not-measured-here": "performance/",
		"does-the-worker-count-explain-it-measured-mostly-no": "performance/",
		"added-latency-and-where-it-goes": "performance/#added-latency",
		"round-trips-per-request": "performance/",
		"re-measured-on-5-cores-2026-09-08": "performance/",
		"moving-the-final-write-off-the-critical-path-2026-09-08": "performance/",
		"redaction-against-prompt-length-re-measured": "performance/#redaction-dominates-everything",
		"does-it-reach-a-few-thousand-users": "performance/#capacity",
		"reproducing": "performance/#measure-your-own",
	},
	"privacy": {
		"users": "your-privacy/",
		"seeing-it-before-choosing-it": "privacy/#the-console",
		"upgrading-from-scoped-rules": "privacy-routing/#upgrading",
		"read-pipelines-do-not-redact": "redaction/#reads",
	},
	"privacy-routing": {
		"a-rule-is-a-sentence": "privacy-routing/#the-two-objects",
		"the-other-conditions": "privacy-routing/#conditions",
		"the-ner-engine-of-a-policy": "redaction-service/#ner-engines-spacy-and-gliner",
		"migration": "privacy-routing/#upgrading",
		"what-it-does-not-do-yet": "privacy-routing/",
	},
	"provider-catalogue": {
		"what-it-is-and-what-it-is-not": "provider-catalogue/",
		"region-and-retention-in-routing": "provider-catalogue/#built-in-facts-what-they-claim",
		"self-hosted-servers-vllm-sglang-llamacpp": "self-hosted/#self-hosted-servers-vllm-sglang-llamacpp-ollama",
		"pystino-as-an-upstream": "routers/#pystino-as-an-upstream",
		"melious": "routers/#melious",
		"eden-ai": "routers/#eden-ai",
		"eden-ai-ocr-and-decision-models": "routers/#eden-ai-ocr-and-decision-models",
	},
	"redaction": {
		"policies-and-pipelines": "privacy/",
		"out-of-process-by-contract": "redaction-service/",
		"why-not-embed-presidio-in-the-gateway": "redaction-service/",
		"the-engine-is-a-decision-not-a-build-flag": "redaction-service/#detectors",
		"the-redaction-services-contract": "redaction-service/",
		"detection-families": "redaction-service/#detectors",
		"ner-engines-spacy-and-gliner": "redaction-service/#ner-engines-spacy-and-gliner",
		"custom-labels": "redaction-service/#ner-engines-spacy-and-gliner",
		"what-counts-as-a-pattern-format": "redaction/#items-two-groups-never-mixed",
		"detector-switches": "redaction-service/#detectors",
		"policy-templates": "redaction/#items-two-groups-never-mixed",
		"rerank-input": "redaction/#what-redaction-covers",
		"policies-not-a-deployment-policy": "redaction/#where-redaction-applies",
		"the-first-rule-to-hide-a-span-decides-how": "redaction/#which-rule-decides",
		"provenance": "redaction/#which-rule-decides",
		"user-policies-and-pipelines": "your-privacy/",
		"what-users-can-see": "redaction-log/#the-log",
		"the-per-response-summary": "redaction-log/#the-per-response-summary",
		"routing-attribution": "redaction-log/#routing-attribution",
		"operating-it": "redaction-service/",
		"screening-time-limit": "redaction-service/#screening-time-limit",
	},
	"search": {
		"capability-read-up-front": "search/",
		"metering-and-prices": "prices/#web-search-a-price-per-request",
	},
};

(function () {
	const path = location.pathname.replace(/index\.html$/, "").replace(/\/$/, "");
	let base = path.slice(0, path.lastIndexOf("/") + 1);
	let page = path.slice(path.lastIndexOf("/") + 1);
	// The site is served under /Pystino/: its root is the "index" page.
	if (page === "" || page === "Pystino") {
		base = path + "/";
		page = "index";
	}
	const moved = MOVED_SECTIONS[page];
	if (!moved || location.hash.length < 2) return;
	const id = decodeURIComponent(location.hash.slice(1));
	if (document.getElementById(id)) return;
	const target = moved[id] || moved["*"];
	if (target) location.replace(base + target);
})();
