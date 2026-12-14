"""Seul module autorisé à parler aux fournisseurs de modèles (Gemini, Groq).

Chaque appel sortant passe par `egress.gate()` dans la MÊME fonction, juste avant l'envoi. Les autres
modules (agent.py, app.py) n'importent ni httpx ni google.genai : ils réutilisent ce que ce module
réexporte (`types`, `errors`, `HTTPError`, `TransportError`). Aucune donnée n'est journalisée ici.
"""
import os
import urllib.request

import httpx
from google import genai
from google.genai import errors, types

import egress

HTTPError = httpx.HTTPError
TransportError = httpx.TransportError

__all__ = ["types", "errors", "HTTPError", "TransportError", "client", "gemini_generate", "groq_post_json", "tts_request"]

client = genai.Client(
    api_key=os.environ["GEMINI_API_KEY"],
    http_options=types.HttpOptions(timeout=int(float(os.environ.get("LLM_TIMEOUT_SECONDS", "20")) * 1000)),
)


def gemini_generate(model, contents, config):
    """Un appel Gemini, précédé de l'autorisation d'envoi (peut lever egress.EgressRefused)."""
    egress.gate("gemini")
    return client.models.generate_content(model=model, contents=contents, config=config)


def groq_post_json(url, api_key, payload, timeout):
    """Un appel Groq. Retourne le JSON de la réponse (peut lever egress.EgressRefused ou HTTPError)."""
    egress.gate("groq")
    response = httpx.post(
        url,
        headers={"Authorization": f"Bearer {api_key}"},
        json=payload,
        timeout=timeout,
    )
    response.raise_for_status()
    return response.json()


def tts_request(provider, url, data, headers, timeout, opener, segments=None):
    """Un appel de synthèse vocale (Gemini TTS ou ElevenLabs), précédé de l'autorisation d'envoi.

    `provider` : « gemini_tts » ou « elevenlabs ». Peut lever egress.EgressRefused ou les erreurs urllib.
    Retourne les octets de la réponse."""
    egress.gate(provider, segments)
    opener = opener or urllib.request.urlopen
    request = urllib.request.Request(url, data=data, method="POST", headers=headers)
    with opener(request, timeout=timeout) as response:
        return response.read()
