"""transport.py : point de sortie unique des modèles, mode observation (1c) et interrupteur d'urgence.

Aucun appel réseau réel : le client Gemini et httpx.post sont remplacés. On vérifie surtout trois choses :
1. PRIVACY_BLOCK_ALL=1 bloque réellement TOUT envoi, même en mode observation, avant toute autre règle ;
2. en observation, rien n'est refusé ni consommé, et ce qui aurait été refusé est journalisé ;
3. le journal ne contient jamais de contenu, de nom de fichier, de clé ou de donnée personnelle.
"""
import json

import pytest

USER = 701
SECRET = "SECRET-CONTENU-À-NE-JAMAIS-JOURNALISER"
FILE_NAME = "devis-confidentiel-Nguema.pdf"
EMAIL = "paul.nguema@exemple.cm"
API_KEY = "gsk-CLE-API-SECRETE"

ALLOWED_DETAIL_KEYS = {"provider", "categories", "operation_id", "grants", "segments", "size", "outcome", "chat_id", "file_ids"}

egress = privacy = store = transport = agent_mod = None
calls = []


class FakeResponse:
    def raise_for_status(self):
        return None

    def json(self):
        return {"choices": [{"message": {"content": "ok"}}], "usage": {"total_tokens": 3}}


@pytest.fixture(autouse=True)
def _setup(db, agent, monkeypatch):
    global egress, privacy, store, transport, agent_mod
    import egress as e
    import privacy as p
    import privacy_store as s
    import transport as t

    egress, privacy, store, transport, agent_mod = e, p, s, t, agent
    calls.clear()
    monkeypatch.delenv("PRIVACY_BLOCK_ALL", raising=False)
    monkeypatch.setattr(privacy, "ENFORCEMENT_ACTIVE", False)

    def fake_generate(model, contents, config):
        calls.append(("gemini", contents))
        return "réponse-gemini"

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append(("groq", json))
        return FakeResponse()

    monkeypatch.setattr(transport.client.models, "generate_content", fake_generate)
    monkeypatch.setattr(transport.httpx, "post", fake_post)


def gemini():
    return transport.gemini_generate("m", [SECRET], object())


def groq():
    return transport.groq_post_json("https://groq.invalid/x", API_KEY, {"messages": [{"content": SECRET}]}, 5)


def audit(db):
    with db.cursor() as cur:
        cur.execute("SELECT user_id, event, tool, details FROM audit_log WHERE event = 'egress' ORDER BY id")
        return cur.fetchall()


class Ctx:
    """Ouvre le contexte d'envoi et la boîte d'étiquetage comme le fait app.message()."""

    def __init__(self, role="owner", chat_id=None):
        self.role, self.chat_id = role, chat_id

    def __enter__(self):
        self.box = privacy.begin()
        self.token = egress.begin(USER, self.role, chat_id=self.chat_id)
        return self

    def __exit__(self, *exc):
        egress.end(self.token)
        privacy.end(self.box)


# --- l'enforcement reste inactif en 1c -----------------------------------------------------------------------------
def test_l_application_des_niveaux_n_est_pas_activee():
    """Lit la valeur écrite dans le code (le fixture la force déjà à False pendant les tests)."""
    import pathlib
    import re

    text = (pathlib.Path(privacy.__file__)).read_text(encoding="utf-8")
    assert re.search(r"^ENFORCEMENT_ACTIVE = False\b", text, re.M)


# --- interrupteur d'urgence ----------------------------------------------------------------------------------------
@pytest.mark.parametrize("enforcement", [False, True])
@pytest.mark.parametrize("with_context", [False, True])
def test_interrupteur_bloque_tout_envoi_meme_en_observation(db, monkeypatch, enforcement, with_context):
    monkeypatch.setattr(privacy, "ENFORCEMENT_ACTIVE", enforcement)
    monkeypatch.setenv("PRIVACY_BLOCK_ALL", "1")
    store.save_settings(USER, level="standard")
    for send in (gemini, groq):
        if with_context:
            with Ctx():
                with pytest.raises(egress.EgressRefused) as exc:
                    send()
        else:
            with pytest.raises(egress.EgressRefused) as exc:
                send()
        assert exc.value.code == "blocked"
    assert calls == []  # aucun appel externe n'est parti


def test_interrupteur_prioritaire_meme_avec_autorisation_en_cours(db, monkeypatch):
    chat = db.save_exchange(USER, "a", "b")
    store.create_grant(USER, "gemini", "texte_libre", "conversation", chat_id=chat)
    monkeypatch.setenv("PRIVACY_BLOCK_ALL", "1")
    with Ctx(chat_id=chat):
        with pytest.raises(egress.EgressRefused):
            gemini()
    assert calls == []


def test_interrupteur_via_agent_aucun_quota_consomme_ni_appel(db, monkeypatch):
    monkeypatch.setenv("PRIVACY_BLOCK_ALL", "1")
    reserved = []
    monkeypatch.setattr(agent_mod.db, "reserve_provider", lambda *a, **k: reserved.append(a) or True)
    with Ctx():
        with pytest.raises(agent_mod.SendBlocked):
            agent_mod.groq_post([{"role": "user", "content": SECRET}])
        with pytest.raises(agent_mod.SendBlocked):
            agent_mod._call_with_retry("m", [SECRET], object())
        assert issubclass(agent_mod.SendBlocked, agent_mod.LLMUnavailable)  # les appelants existants le traitent déjà
    assert calls == [] and reserved == []


def test_interrupteur_valeur_autre_que_un_ne_bloque_pas(db, monkeypatch):
    monkeypatch.setenv("PRIVACY_BLOCK_ALL", "0")
    with Ctx():
        assert gemini() == "réponse-gemini"
    assert len(calls) == 1


# --- mode observation ----------------------------------------------------------------------------------------------
def test_observation_ne_refuse_rien_et_journalise_ce_qui_aurait_manque(db):
    store.save_settings(USER, level="protege")
    with Ctx():
        assert gemini() == "réponse-gemini"
    assert [c[0] for c in calls] == ["gemini"]
    rows = audit(db)
    assert len(rows) == 1
    details = rows[0][3]
    assert details["outcome"] == "observed_would_need_grant"
    assert details["provider"] == "gemini" and "texte_libre" in details["categories"]


def test_observation_strict_signale_blocage_sans_bloquer(db):
    store.save_settings(USER, level="strict")
    with Ctx():
        groq()
    assert len(calls) == 1
    assert audit(db)[0][3]["outcome"] == "observed_would_block"


def test_observation_standard_consenti_est_autorise(db):
    store.save_settings(USER, level="standard")
    store.record_consent(USER, privacy.CONSENT_VERSION)
    assert store.get_settings(USER)["consented"] is True
    with Ctx():
        gemini()  # texte libre seul : ouvert en Standard une fois le consentement enregistré
    assert audit(db)[0][3]["outcome"] == "observed_allowed"


def test_observation_ne_consomme_aucune_autorisation(db):
    store.save_settings(USER, level="protege")
    chat = db.save_exchange(USER, "a", "b")
    store.create_grant(USER, "gemini", "texte_libre", "conversation", chat_id=chat)
    with Ctx(chat_id=chat):
        gemini()
        gemini()
        covered = store.covered_categories(USER, "gemini", operation_id=egress.current().operation_id, chat_id=chat)
    assert "texte_libre" in covered
    assert len(store.list_active(USER)) == 1
    assert [r[3]["outcome"] for r in audit(db)] == ["observed_allowed", "observed_allowed"]
    assert all(r[3]["grants"] == [] for r in audit(db))  # rien n'a été consommé ni attribué


def test_observation_fournisseur_non_autorise_pour_le_role_est_signale_pas_bloque(db):
    with Ctx(role="tester"):
        gemini()
    assert len(calls) == 1
    assert audit(db)[0][3]["outcome"] == "observed_would_block"


def test_observation_sans_contexte_laisse_passer_sans_journal(db, caplog):
    assert gemini() == "réponse-gemini"
    assert audit(db) == []
    assert egress.gate("groq") == "observed_no_context"


def test_observation_voit_les_categories_notees_avant_chaque_appel(db):
    store.save_settings(USER, level="protege")
    with Ctx():
        gemini()
        privacy.mark(privacy.PERSONNEL)  # un outil de profil est utilisé entre deux tours
        gemini()
    first, second = (r[3]["categories"] for r in audit(db))
    assert "personnel" not in first and "personnel" in second


def test_origine_inconnue_compte_toutes_les_categories(db):
    with Ctx():
        privacy.mark_unknown()
        gemini()
    assert set(audit(db)[0][3]["categories"]) == set(privacy.DATA_CATEGORIES)


def test_une_panne_du_journal_n_interrompt_pas_l_observation(db, monkeypatch):
    def broken(*a, **k):
        raise RuntimeError("journal en panne")

    monkeypatch.setattr(egress.db, "audit", broken)
    with Ctx():
        assert gemini() == "réponse-gemini"


# --- enforcement (prêt pour 1d, inactif aujourd'hui) -------------------------------------------------------------------
def test_enforcement_actif_sans_contexte_refuse(monkeypatch):
    monkeypatch.setattr(privacy, "ENFORCEMENT_ACTIVE", True)
    with pytest.raises(egress.EgressRefused) as exc:
        gemini()
    assert exc.value.code == "no_context" and calls == []


def test_enforcement_actif_refuse_sans_autorisation(db, monkeypatch):
    monkeypatch.setattr(privacy, "ENFORCEMENT_ACTIVE", True)
    store.save_settings(USER, level="protege")
    with Ctx():
        with pytest.raises(egress.EgressRefused) as exc:
            gemini()
    assert exc.value.code == "grant_required" and calls == []


# --- le journal ne contient jamais de contenu --------------------------------------------------------------------------
def test_le_journal_ne_contient_aucun_contenu_ni_nom_de_fichier_ni_cle(db, caplog):
    caplog.set_level("DEBUG")
    store.save_settings(USER, level="protege")
    with Ctx():
        privacy.mark(privacy.FICHIER)
        privacy.mark(privacy.PERSONNEL)
        transport.gemini_generate("m", [SECRET, FILE_NAME, EMAIL], object())
        transport.groq_post_json("https://groq.invalid/x", API_KEY, {"messages": [{"content": SECRET + FILE_NAME + EMAIL}]}, 5)
    with db.cursor() as cur:
        cur.execute("SELECT to_jsonb(a)::text FROM audit_log a")
        dump = " ".join(r[0] for r in cur.fetchall())
    for forbidden in (SECRET, FILE_NAME, EMAIL, API_KEY, "Nguema"):
        assert forbidden not in dump, forbidden
        assert forbidden not in caplog.text, forbidden
    rows = audit(db)
    assert len(rows) == 2
    for _, _, _, details in rows:
        assert set(details) <= ALLOWED_DETAIL_KEYS
        assert details["file_ids"] == []  # aucun identifiant ni nom de fichier tant que le fichier n'est pas segmenté
        assert isinstance(json.dumps(details), str)


def test_le_journal_de_l_interrupteur_ne_contient_aucun_contenu(db):
    import os
    os.environ["PRIVACY_BLOCK_ALL"] = "1"
    try:
        with Ctx():
            with pytest.raises(egress.EgressRefused):
                transport.gemini_generate("m", [SECRET], object())
    finally:
        del os.environ["PRIVACY_BLOCK_ALL"]
    with db.cursor() as cur:
        cur.execute("SELECT to_jsonb(a)::text FROM audit_log a")
        dump = " ".join(r[0] for r in cur.fetchall())
    assert SECRET not in dump and "blocked_kill_switch" in dump
