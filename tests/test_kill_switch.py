"""PRIVACY_BLOCK_ALL=1 : aucun envoi externe ne peut partir, par AUCUN point de sortie de FOX.

Points de sortie vérifiés : Gemini et Groq (transport.py, donc aussi le courrier), voix Gemini et ElevenLabs
(speech.py), Web Push (webpush.py), Google Calendar (tools.py), script check_models.py. Le canal Telegram n'est pas un
fournisseur de données : voir docs/CONFIDENTIALITE.md. Un garde-fou réseau fait échouer le test si quoi que ce soit
tente de sortir, et les mêmes appels fonctionnent normalement quand la variable vaut 0 ou est absente.
"""
import socket
import subprocess
import sys
import urllib.request

import pytest

from test_app_commercial import HEADERS, OWNER, alice, call, client  # noqa: F401

USER = 801
SECRET = "SECRET-CONTENU-À-NE-JAMAIS-ENVOYER"
ENV = {
    "GEMINI_API_KEY": "k", "ELEVENLABS_API_KEY": "k", "ELEVENLABS_VOICE_ID": "v",
    "VOICE_PROVIDERS": "gemini,elevenlabs", "VAPID_PUBLIC_KEY": "p", "VAPID_PRIVATE_KEY": "q",
}


@pytest.fixture(autouse=True)
def network_guard(agent, monkeypatch):
    """Tout accès réseau est une faute pendant ces tests (sauf demande explicite d'un test)."""
    import transport

    attempts = []

    def forbid(name):
        def _f(*a, **k):
            attempts.append(name)
            raise AssertionError(f"tentative d'accès réseau : {name}")
        return _f

    monkeypatch.setattr(urllib.request, "urlopen", forbid("urlopen"))
    monkeypatch.setattr(socket.socket, "connect", forbid("socket.connect"))
    monkeypatch.setattr(transport.httpx, "post", forbid("httpx.post"))
    monkeypatch.setattr(transport.httpx, "get", forbid("httpx.get"))
    monkeypatch.setattr(transport.client.models, "generate_content", forbid("gemini"))
    monkeypatch.delenv("PRIVACY_BLOCK_ALL", raising=False)
    yield attempts
    assert attempts == [], attempts


def opener(*a, **k):
    pytest.fail("l'opener réseau ne doit pas être appelé")


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv("PRIVACY_BLOCK_ALL", "1")


# --- Gemini, Groq, courrier -------------------------------------------------------------------------------------------
def test_gemini_et_groq_sans_contexte(on, agent):
    with pytest.raises(agent.SendBlocked):
        agent._call_with_retry("m", [SECRET], object())
    with pytest.raises(agent.SendBlocked):
        agent.groq_post([{"role": "user", "content": SECRET}])


@pytest.mark.parametrize("role", ["owner", "tester"])
def test_complete_et_chat_ne_partent_pas(on, agent, db, role):
    with pytest.raises(agent.LLMUnavailable):
        agent.complete(role, "système", SECRET)


def test_le_courrier_ne_part_pas(on, agent, db):
    import mail

    for call in (lambda: mail.draft("owner", SECRET), lambda: mail.improve("owner", SECRET),
                 lambda: mail.summarize("owner", SECRET)):
        with pytest.raises(agent.LLMUnavailable):
            call()


def test_routes_courrier_repondent_indisponible_sans_envoi(on, client):
    for path, field in (("/mail/draft", "instruction"), ("/mail/improve", "text"), ("/mail/summary", "text")):
        response = call(client, "POST", path, **{field: SECRET})
        assert response.status_code == 503, (path, response.status_code)
        assert response.get_json()["code"] == "model_unavailable"


def test_route_message_repond_indisponible_sans_envoi(on, client):
    response = call(client, "POST", "/message", text=SECRET)
    assert response.status_code == 503 and response.get_json()["code"] == "model_unavailable"


# --- voix ----------------------------------------------------------------------------------------------------------------
def test_voix_gemini_et_elevenlabs(on):
    import speech

    for chain in ("gemini", "elevenlabs", "gemini,elevenlabs"):
        with pytest.raises(speech.SpeechError) as exc:
            speech.synthesize_audio(SECRET, env={**ENV, "VOICE_PROVIDERS": chain}, opener=opener)
        assert exc.value.code == "blocked"


def test_voix_fonctions_internes_directes(on):
    import speech

    with pytest.raises(speech.SpeechError):
        speech._post("https://x.invalid", {"t": SECRET}, "k", opener)
    with pytest.raises(speech.SpeechError):
        speech._elevenlabs(SECRET, ENV, opener)


def test_route_voix_repond_indisponible_sans_envoi(on, client):
    response = call(client, "POST", "/voice/speak", text=SECRET)
    assert response.status_code == 502 and response.get_json()["code"] == "voice_unavailable"


# --- Web Push --------------------------------------------------------------------------------------------------------------
def test_web_push_est_bloque_sans_penaliser_l_abonnement(on, monkeypatch):
    import push_delivery
    import push_store
    import webpush

    sub = {"endpoint": "https://fcm.googleapis.com/x", "p256dh": "a", "auth": "b"}
    with pytest.raises(webpush.Blocked):
        webpush.send(sub, {"title": SECRET}, env=ENV, opener=opener)
    failed = []
    monkeypatch.setattr(push_store, "for_user", lambda uid: [sub])
    monkeypatch.setattr(push_store, "mark_failed", lambda e: failed.append(e))
    monkeypatch.setattr(push_store, "mark_ok", lambda e: failed.append("ok"))
    assert push_delivery.deliver(USER, {"title": SECRET}, sender=lambda s, p: webpush.send(s, p, env=ENV, opener=opener)) == 0
    assert failed == []  # ni échec compté, ni « envoyé » : l'appareil n'est pas supprimé


def test_les_rappels_push_ne_sont_pas_reclames_pendant_le_blocage(on, monkeypatch):
    import db
    import push_delivery

    monkeypatch.setattr(db, "claim_due_reminders", lambda **k: pytest.fail("rappel réclamé"))
    monkeypatch.setattr(db, "claim_due_event_reminders", lambda *a, **k: pytest.fail("rappel réclamé"))
    assert push_delivery.run_once(sender=lambda *a: pytest.fail("envoi")) == 0


# --- Google Calendar -----------------------------------------------------------------------------------------------------------
def test_google_calendar_est_bloque(on, tools):
    with pytest.raises(RuntimeError, match="PRIVACY_BLOCK_ALL"):
        tools.calendar_service()
    with pytest.raises(RuntimeError):
        tools.lire_agenda("2026-12-02")


# --- script d'administration -----------------------------------------------------------------------------------------------------
def test_check_models_ne_fait_aucun_appel(on, tmp_path):
    import os
    import pathlib

    script = pathlib.Path(__import__("agent").__file__).parent / "check_models.py"
    env = {**os.environ, "PRIVACY_BLOCK_ALL": "1", "GEMINI_API_KEY": "k", "HTTPS_PROXY": "http://127.0.0.1:9", "https_proxy": "http://127.0.0.1:9"}
    out = subprocess.run([sys.executable, "-I", str(script)], capture_output=True, text=True, env=env, timeout=60, cwd=tmp_path)
    assert out.returncode == 0 and "aucun appel externe" in out.stdout


# --- fonctionnement normal quand la variable vaut 0 ou est absente ------------------------------------------------------------
@pytest.mark.parametrize("value", [None, "0", ""])
def test_sans_interrupteur_tout_fonctionne_comme_avant(monkeypatch, agent, value):
    import speech
    import webpush

    if value is not None:
        monkeypatch.setenv("PRIVACY_BLOCK_ALL", value)

    class Response:
        status = 201

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b"audio"

    # voix ElevenLabs : l'opener factice est appelé, donc le garde-fou ne bloque pas
    audio, mime, engine = speech.synthesize_audio("bonjour", env={**ENV, "VOICE_PROVIDERS": "elevenlabs"}, opener=lambda *a, **k: Response())
    assert audio == b"audio" and engine == "elevenlabs"
    import privacy

    assert privacy.block_all() is False
    assert webpush.Blocked.__mro__[1] is webpush.PushError


# --- garde-fou d'architecture : tout module qui sort du réseau doit connaître l'interrupteur -----------------------------------
def test_chaque_module_d_envoi_consulte_l_interrupteur():
    import ast
    import pathlib

    root = pathlib.Path(__import__("agent").__file__).parent
    names = {"block_all", "refuse_if_killed", "gate"}
    for module in ("transport", "speech", "webpush", "tools", "push_delivery", "check_models"):
        text = (root / f"{module}.py").read_text(encoding="utf-8")
        found = {n.attr if isinstance(n, ast.Attribute) else getattr(n, "id", "") for n in ast.walk(ast.parse(text))}
        assert found & names or "PRIVACY_BLOCK_ALL" in text, f"{module}.py ne consulte pas l'interrupteur d'urgence"
