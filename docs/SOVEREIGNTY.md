# Data sovereignty: what may reach which model

Two controls, both enforced in code (not by asking the model nicely):

1. **Sensitivity routing.** Data is `public`, `internal` (the default) or `restricted`. Restricted data is only ever handled by the **local model**.
2. **Masking.** For anything that may go to a cloud model, personal and financial identifiers are replaced by placeholders and swapped back locally.

## Setting sensitivity
- **A connection**: every connection on the Connections page has *How sensitive is this data?* (database, ERP, documents/Drive/folder).
- **A kind of source**, for the whole organisation: Team > Rules & limits, `"sovereignty": {"sources": {"erp": "restricted"}}` (kinds: `documents`, `cloud`, `database`, `erp`, `email`, `social`).
- **A role**: `sensitivity` in its policy.yaml, or per organisation without editing the pack: `"skills": {"finance": {"sensitivity": "restricted"}}`.
- **Everything**: `"sovereignty": {"floor": "restricted"}`.
A kind of source is treated as a whole: one restricted database makes "database" restricted, because a tool call doesn't always say which connection it will use.

## What "restricted" does
- When the assistant **reads** restricted data, the conversation is **tainted**. From then on, until you clear the conversation (Clear), every reply, camera frame and tool call uses the local model only. The level never goes down by itself: a model can't un-read something.
- The tool call that reads the data is itself told to stay local (documents are searched by keyword only, with no outside embedding, rewriting or reranking).
- **Speech:** replies are only spoken with a *local* voice; without one they are shown as text and you are told. Spoken questions need a *local* speech-to-text server, otherwise you are asked to type.
- **Outside generation services** (image and video) are refused.
- **No local model? The turn is refused** with a clear message. It is never quietly sent to the cloud. The refusal and the moment a conversation became restricted are written to the audit trail.
- The lock badge ("Local only") shows when a conversation is restricted.

Set up the local model with `LOCAL_LLM_BASE_URL` + `LOCAL_LLM_MODEL` (and `LOCAL_VLM_MODEL` for images), the voice with `LOCAL_TTS_BASE_URL`, and speech recognition with `LOCAL_STT_BASE_URL` (+ `LOCAL_STT_MODEL`), any OpenAI-compatible server such as vLLM, Ollama or faster-whisper-server. Or enter the local provider in Settings.

## Masking
Team > Rules & limits: `"sovereignty": {"masking": {"enabled": true, "detectors": [...], "patterns": [{"name": "PO", "regex": "PO-[0-9]{6}"}]}}`. A role can also ask for it (`masking: true` or a list in its policy.yaml; the built-in Finance role does).

Detectors: `email`, `phone`, `iban` (checked with mod-97), `card` (Luhn), `ssn`, `nino`, `aadhaar`, and the group `national_id`. Amounts, dates, invoice and order numbers are left alone. Your own patterns become `[PO_1]`, `[PO_2]`, and so on; patterns with nested repetition or lookaround are refused because they can hang a server.

The same value always gets the same placeholder in a conversation, so the model can still reason about "the same account". What the model sends back, including streamed text and the arguments of tool calls, is un-masked locally, so people and tools only ever see real values. The stored conversation is never altered. Masking is skipped when the local model is used.

## Limits, stated plainly
- Detection is pattern-based. It does **not** recognise names, free-text addresses, or anything inside **images** (camera frames go to a cloud model as pixels unless the conversation is restricted).
- **Indexing documents** sends their text to OpenAI to build the search index. Marking a folder restricted keeps *searching and answering* local, but its content was already embedded by OpenAI when it was indexed. Don't index files that must never leave the building until local embeddings exist.
- **Voice audio** goes to the speech-to-text provider before the assistant knows what was said, so for restricted work either run a local speech server or type.
- Email and social **actions** you approve are your decision and still go out; sensitivity governs which *model* sees data, not what you choose to send.
- The cloud model decides to call a tool before it sees any result, so it learns *that* you asked about restricted data (the question), not the data.
- The level is per conversation held in memory by the server process.

## Verified
Unit tests assert exactly what a recording "cloud" model receives (no raw identifiers, no restricted data), that a local model receives it instead, the refusal without a local model, and mask/unmask round trips including placeholders split across streamed chunks. An end-to-end run against a real local model (vLLM, Qwen3-30B) behind a recording proxy confirmed the same on the wire: masked identifiers came back to the person intact; a restricted SQLite database made the conversation local, and none of its rows or names reached the stand-in cloud. That server has no tool-call parser, so the cloud model's tool call in that run was scripted, and a real SQLite file stood in for a restricted ERP/database. Not tested: a real local speech server, and a real cloud provider.
