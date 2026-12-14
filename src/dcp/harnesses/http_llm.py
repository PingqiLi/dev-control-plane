"""Read-only structured generation over JSON HTTP APIs."""

import json
import os
from urllib import request
from urllib.parse import quote

from .headless import PreparedReviewerInvocation


class HTTPReviewer:
    def __init__(self, name, config):
        self.name = name
        self.config = config

        wire = config.get("wire_format", "openai")
        defaults = {
            "openai": ("https://api.openai.com/v1", "OPENAI_API_KEY"),
            "anthropic": ("https://api.anthropic.com/v1", "ANTHROPIC_API_KEY"),
            "gemini": ("https://generativelanguage.googleapis.com/v1beta", "GEMINI_API_KEY"),
        }
        base, key_var = defaults[wire]
        self.api_key_env = config.get("api_key_env", key_var)
        self.base = config.get("api_base", base).rstrip("/")

    def prepare_invocation(self, profile, *, prompt, schema, workdir, **_):
        config = self.config
        wire = config.get("wire_format", "openai")
        base, key_var = self.base, self.api_key_env
        model = profile.model or config.get("model")
        if not model:
            raise ValueError("HTTP generation requires a model")
        timeout = (
            profile.timeout_sec
            if getattr(profile, "timeout_override", False)
            else min(profile.timeout_sec, config.get("timeout_sec", profile.timeout_sec))
        )
        schema = schema or config.get("json_schema")

        def generate(env):
            headers = {"Content-Type": "application/json"}
            key = env.get(key_var)
            messages = [{"role": "user", "content": prompt}]
            if wire == "openai":
                url = base + "/chat/completions"
                data = dict(model=model, messages=messages)
                if key:
                    headers["Authorization"] = f"Bearer {key}"
                if schema:
                    data["response_format"] = {"type": "json_schema", "json_schema": {
                        "name": "response", "schema": schema, "strict": True}}
            elif wire == "anthropic":
                url = base + "/messages"
                data = dict(model=model, messages=messages, max_tokens=8192)
                headers["anthropic-version"] = "2023-06-01"
                if key:
                    headers["x-api-key"] = key
                if schema:
                    data["tools"] = [{"name": "response", "description": "Submit the result", "input_schema": schema}]
                    data["tool_choice"] = {"type": "tool", "name": "response"}
            else:
                url = f"{base}/models/{quote(model, safe='')}:generateContent"
                data = {"contents": [{"parts": [{"text": prompt}]}]}
                if key:
                    headers["x-goog-api-key"] = key
                if schema:
                    data["generationConfig"] = {"responseMimeType": "application/json", "responseJsonSchema": schema}
            req = request.Request(url, data=json.dumps(data).encode(), method="POST", headers=headers)
            # Do not forward API credentials to a redirect destination.
            with request.build_opener(_NoRedirect()).open(req, timeout=timeout) as response:
                raw = response.read(8 * 1024 * 1024 + 1)
            if len(raw) > 8 * 1024 * 1024:
                raise ValueError("HTTP generation response exceeds 8 MiB")
            return _response_text(wire, json.loads(raw))

        return PreparedReviewerInvocation((), workdir, env={key_var: os.environ.get(key_var, "")},
                                          request=generate, terminate_after_sec=timeout)

    def extract_output(self, profile, *, stdout_text, **_):
        return stdout_text


def _response_text(wire, obj):
    try:
        if wire == "openai":
            text = obj["choices"][0]["message"]["content"]
        elif wire == "anthropic":
            blocks = obj["content"]
            for block in blocks:
                if block.get("type") == "tool_use" and block.get("name") == "response":
                    if not isinstance(block.get("input"), dict):
                        raise ValueError("anthropic response tool missing structured input")
                    return json.dumps(block["input"])
            text = "".join(b["text"] for b in blocks if b.get("type") == "text")
        else:
            feedback = obj.get("promptFeedback", {})
            if feedback.get("blockReason"):
                raise ValueError(f"gemini prompt blocked: {feedback['blockReason']}")
            candidate = obj["candidates"][0]
            if not candidate.get("content") and candidate.get("finishReason"):
                raise ValueError(f"gemini response missing content: {candidate['finishReason']}")
            parts = candidate["content"]["parts"]
            text = "".join(p["text"] for p in parts if "text" in p)
    except (AttributeError, IndexError, KeyError, TypeError) as exc:
        raise ValueError(f"{wire} response missing expected content") from exc
    if not isinstance(text, str) or not text.strip():
        raise ValueError(f"{wire} response contains no text")
    return text


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None
