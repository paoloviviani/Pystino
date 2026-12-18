"""Live transcription: ``GET /v1/realtime?intent=transcription`` (ADR 0146).

The public contract is OpenAI's Realtime transcription session. Behind it, one
adapter per upstream that has a *native* live mode (no emulation: owner
decision, 2026-12-17): ``mistral`` translates Mistral's live WebSocket,
``pystino`` passes the session to another Pystino (ADR 0145), ``openai``
passes it to OpenAI, and ``vllm`` translates vLLM's own live dialect. ``session`` is the
protocol-agnostic core (limits, back-pressure, metering); ``events`` the wire
shapes; ``upstream`` the interface an adapter implements.
"""
