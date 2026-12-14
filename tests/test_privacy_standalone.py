"""Phase 1c, C4 : courrier et voix derrière la passerelle (demandes sans conversation).

Application des niveaux inactive en production : ces tests l'activent localement. Observation : rien ne change.
"""
import json

import pytest

from test_privacy_routes import audit_events, owner, tester  # noqa: F401
from test_app_auth import app_client, client  # noqa: F401
from test_privacy_grants import enforced, gemini, grant, held_rows, user_id  # noqa: F401
from test_voice import FakeResponse, reply

SECRET = "TEXTE-SECRET-A-NE-JAMAIS-JOURNALISER"
OP = "a" * 32
OP2 = "b" * 32
REPLY_TEXT = "Voici la réponse enregistrée à lire."


def mail(c, path="draft", **extra):
    body = {"instruction": SECRET} if path == "draft" else {"text": SECRET}
    return c.post(f"/mail/{path}", json={**body, **extra})


@pytest.fixture
def voice(monkeypatch):
    import urllib.request

    import speech

    calls = []
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=None: calls.append(req.full_url) or reply())
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.delenv("VOICE_ENABLED", raising=False)
    monkeypatch.delenv("VOICE_PROVIDERS", raising=False)
    speech.reset()
    return calls


def speak(c, text=REPLY_TEXT, **extra):
    return c.post("/voice/speak", json={"text": text, **extra})


def store_reply(db, classes, text=REPLY_TEXT, attachments=None):
    db.save_exchange(user_id(db), "question", text, attachments=attachments, data_classes=classes)


def set_level(owner, level):
    assert owner.post("/privacy/settings", json={"level": level}).status_code == 200


# --- Courrier -----------------------------------------------------------------------------------------------
def test_courrier_observation_inchange(owner, gemini, helpers, db):
    gemini.append(helpers.response("Bonjour."))
    r = mail(owner)
    assert r.status_code == 200, r.get_json()
    events = audit_events(db, "egress")
    assert events and SECRET not in json.dumps(events)


def test_courrier_sans_autorisation_est_retenu_sans_contenu_et_n_appelle_pas_le_modele(owner, enforced, gemini, db):
    r = mail(owner)
    assert r.status_code == 409
    body = r.get_json()
    assert body["code"] == "grant_required" and body["missing"] == ["texte_libre"] and body["provider"] == "gemini"
    assert body["resumable"] is False and body["content_kept"] is False and body["retry_with_operation_id"] is True
    assert gemini.seen == []
    (op, payload), = held_rows(db)
    assert op == body["operation_id"] and payload["kind"] == "mail" and "text" not in payload
    assert SECRET not in json.dumps(payload) and SECRET not in json.dumps(audit_events(db, "privacy_held"))


def test_courrier_autorisation_de_message_puis_renvoi_avec_l_identifiant(owner, enforced, gemini, helpers, db):
    op = mail(owner).get_json()["operation_id"]
    assert grant(owner, provider="gemini", category="texte_libre", scope="message", operation_id=op).status_code == 201
    gemini.append(helpers.response("Bonjour."))
    assert mail(owner, operation_id=op).status_code == 200
    assert held_rows(db) == []  # opération soldée
    assert mail(owner, operation_id=op).status_code == 409  # l'autorisation « message » est consommée


@pytest.mark.parametrize("path", ["draft", "improve", "summary"])
def test_courrier_les_trois_operations_passent_par_la_passerelle(owner, enforced, gemini, path):
    assert mail(owner, path).status_code == 409 and gemini.seen == []


def test_courrier_strict_refuse(owner, enforced, gemini, db):
    set_level(owner, "strict")
    r = mail(owner)
    assert r.status_code == 403 and r.get_json()["code"] == "privacy_blocked" and gemini.seen == [] and held_rows(db) == []


def test_courrier_testeur_utilise_groq(tester, enforced, monkeypatch):
    monkeypatch.setattr(tester.application.view_functions["mail_draft"].__globals__["agent"], "GROQ_API_KEY", "k")
    r = mail(tester)
    assert r.status_code == 409 and r.get_json()["provider"] == "groq"


def test_courrier_interrupteur_d_urgence_comme_avant(owner, enforced, gemini, monkeypatch):
    monkeypatch.setenv("PRIVACY_BLOCK_ALL", "1")
    r = mail(owner)
    assert r.status_code == 503 and r.get_json()["code"] == "model_unavailable" and gemini.seen == []


def test_courrier_identifiant_invalide(owner, enforced):
    assert mail(owner, operation_id="pas-un-id").status_code == 400


def test_une_operation_de_courrier_ne_se_reprend_pas_comme_un_message(owner, enforced, gemini):
    op = mail(owner).get_json()["operation_id"]
    r = owner.post(f"/privacy/held/{op}/resume", json={})
    assert r.status_code == 400 and r.get_json()["code"] == "not_resumable_kind" and gemini.seen == []
    assert owner.get("/privacy/grants").get_json()["held"][0]["kind"] == "mail"
    assert owner.post(f"/privacy/held/{op}/cancel", json={}).status_code == 200


# --- Voix ---------------------------------------------------------------------------------------------------
def test_voix_observation_inchange(owner, voice, db):
    store_reply(db, ["texte_libre"])
    assert speak(owner).status_code == 200 and len(voice) == 1
    assert held_rows(db) == []


def test_voix_exige_voix_et_les_categories_du_texte_lu(owner, enforced, voice, db):
    store_reply(db, ["texte_libre", "metier"])
    r = speak(owner)
    body = r.get_json()
    assert r.status_code == 409 and body["provider"] == "gemini_tts"
    assert set(body["missing"]) == {"voix", "texte_libre", "metier"} and voice == []
    (op, payload), = held_rows(db)
    assert payload["kind"] == "voice" and REPLY_TEXT not in json.dumps(payload)


def test_voix_autorisations_de_message_puis_lecture(owner, enforced, voice, db):
    store_reply(db, ["texte_libre"])
    op = speak(owner).get_json()["operation_id"]
    for category in ("voix", "texte_libre"):
        assert grant(owner, provider="gemini_tts", category=category, scope="message", operation_id=op).status_code == 201
    r = speak(owner, operation_id=op)
    assert r.status_code == 200 and r.headers["X-Voice-Provider"] == "gemini" and len(voice) == 1
    assert held_rows(db) == []
    assert speak(owner, operation_id=op).status_code == 409  # consommées


def test_voix_ne_demande_pas_les_categories_absentes_du_texte(owner, enforced, voice, db):
    store_reply(db, ["personnel"])
    assert set(speak(owner).get_json()["missing"]) == {"voix", "personnel"}


def test_voix_texte_introuvable_est_sensible_partout_et_jamais_autorisable(owner, enforced, voice, db):
    body = speak(owner, "Un texte qui ne vient d'aucune réponse enregistrée.").get_json()
    assert set(body["missing"]) == {"voix", "texte_libre", "personnel", "metier", "fichier"}
    op = body["operation_id"]
    for category in ("voix", "texte_libre", "personnel", "metier"):
        grant(owner, provider="gemini_tts", category=category, scope="message", operation_id=op)
    r = speak(owner, "Un texte qui ne vient d'aucune réponse enregistrée.", operation_id=op)
    assert r.status_code == 409 and r.get_json()["missing"] == ["fichier"] and voice == []


def test_voix_reponse_tiree_d_un_fichier_exige_l_autorisation_du_fichier(owner, enforced, voice, db):
    uid = user_id(db)
    fid = db.add_file(uid, "a.txt", "text/plain", "text", b"x", 10**6)
    store_reply(db, ["texte_libre", "fichier"], attachments=[{"id": fid, "name": "a.txt"}])
    body = speak(owner).get_json()
    assert set(body["missing"]) == {"voix", "texte_libre", "fichier"}
    op = body["operation_id"]
    for category in ("voix", "texte_libre"):
        grant(owner, provider="gemini_tts", category=category, scope="message", operation_id=op)
    assert speak(owner, operation_id=op).status_code == 409 and voice == []  # il manque le fichier
    assert grant(owner, provider="gemini_tts", category="fichier", scope="message", operation_id=op, file_id=fid).status_code == 201
    assert speak(owner, operation_id=op).status_code == 200 and len(voice) == 1


def test_voix_la_reponse_la_plus_sensible_l_emporte(owner, enforced, voice, db):
    store_reply(db, ["texte_libre"])
    store_reply(db, ["metier"])  # même texte, étiqueté métier
    assert "metier" in speak(owner).get_json()["missing"]


def test_voix_strict_refuse(owner, enforced, voice, db):
    store_reply(db, ["texte_libre"])
    set_level(owner, "strict")
    r = speak(owner)
    assert r.status_code == 403 and r.get_json()["code"] == "privacy_blocked" and voice == []


def test_voix_interrupteur_d_urgence_comme_avant(owner, enforced, voice, db, monkeypatch):
    store_reply(db, ["texte_libre"])
    monkeypatch.setenv("PRIVACY_BLOCK_ALL", "1")
    r = speak(owner)
    assert r.status_code == 502 and r.get_json()["code"] == "voice_unavailable" and voice == []


def test_voix_aucun_repli_vers_un_autre_service_apres_un_refus(owner, enforced, voice, db, monkeypatch):
    store_reply(db, ["texte_libre"])
    monkeypatch.setenv("VOICE_PROVIDERS", "gemini,elevenlabs")
    monkeypatch.setenv("ELEVENLABS_API_KEY", "k")
    monkeypatch.setenv("ELEVENLABS_VOICE_ID", "v")
    op = speak(owner).get_json()["operation_id"]
    for category in ("voix", "texte_libre"):
        grant(owner, provider="gemini_tts", category=category, scope="message", operation_id=op)
    import egress, privacy_store
    # l'autorisation disparaît entre le contrôle préalable et l'envoi : refus au point de sortie, pas de repli
    monkeypatch.setattr(egress, "preflight", lambda *a, **k: None)
    with db.cursor() as cur:
        cur.execute("UPDATE data_grants SET revoked_at = now()")
    r = speak(owner, operation_id=op)
    assert r.status_code == 409 and voice == []


def test_voix_identifiant_invalide(owner, enforced, voice, db):
    store_reply(db, ["texte_libre"])
    assert speak(owner, operation_id="x").status_code == 400


def test_speech_porte_le_refus_de_la_passerelle(enforced, db, monkeypatch):
    import egress, speech
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    token = egress.begin(1, "owner", operation_id=OP)
    try:
        with pytest.raises(speech.SpeechError) as exc:
            speech.synthesize_audio("Bonjour", segments=[egress.Segment("voix")], opener=lambda *a, **k: pytest.fail("envoi"))
    finally:
        egress.end(token)
    assert exc.value.code == "blocked" and exc.value.refusal.code in ("grant_required", "no_context", "provider")


def test_voix_autorisation_de_conversation_couvre_plusieurs_lectures(owner, enforced, voice, db):
    store_reply(db, ["texte_libre"])
    chat = db.recent_replies(user_id(db))[0][3]
    for category in ("voix", "texte_libre"):
        assert grant(owner, provider="gemini_tts", category=category, scope="conversation", chat_id=chat).status_code == 201
    assert speak(owner).status_code == 200 and speak(owner).status_code == 200 and len(voice) == 2


def test_voix_autorisation_d_une_autre_conversation_ne_couvre_pas(owner, enforced, voice, db):
    from test_privacy_grants import new_chat
    store_reply(db, ["texte_libre"])
    other = new_chat(db, user_id(db))
    for category in ("voix", "texte_libre"):
        grant(owner, provider="gemini_tts", category=category, scope="conversation", chat_id=other)
    assert speak(owner).status_code == 409 and voice == []


# --- Une autorisation « message » vaut pour UNE demande, pour CE texte -------------------------------------------
def granted_mail_operation(owner):
    op = mail(owner).get_json()["operation_id"]
    assert grant(owner, provider="gemini", category="texte_libre", scope="message", operation_id=op).status_code == 201
    return op


def test_courrier_meme_identifiant_autre_texte_refuse_et_rien_n_est_envoye(owner, enforced, gemini, helpers, db):
    op = granted_mail_operation(owner)
    r = owner.post("/mail/draft", json={"instruction": "UN AUTRE TEXTE", "operation_id": op})
    assert r.status_code == 409 and r.get_json()["code"] == "operation_text_changed" and gemini.seen == []
    assert held_rows(db)  # l'opération et son autorisation restent valables pour le texte d'origine
    gemini.append(helpers.response("Bonjour."))
    assert mail(owner, operation_id=op).status_code == 200


def test_courrier_apres_succes_un_autre_texte_demande_une_nouvelle_autorisation(owner, enforced, gemini, helpers):
    op = granted_mail_operation(owner)
    gemini.append(helpers.response("Bonjour."))
    assert mail(owner, operation_id=op).status_code == 200
    for text in (SECRET, "UN AUTRE TEXTE"):
        r = owner.post("/mail/draft", json={"instruction": text, "operation_id": op})
        body = r.get_json()
        assert r.status_code == 409 and body["code"] == "grant_required" and body["operation_id"] != op
    assert len(gemini.seen) == 1


def test_courrier_echec_du_modele_laisse_l_operation_disponible_pour_le_meme_texte(owner, enforced, gemini, helpers, db):
    op = granted_mail_operation(owner)
    assert mail(owner, operation_id=op).status_code in (500, 502, 503)  # file vide : le « modèle » échoue
    (row_op, payload), = held_rows(db)
    assert row_op == op and payload["state"] == "held"
    gemini.append(helpers.response("Bonjour."))
    assert mail(owner, operation_id=op).status_code == 200


def test_courrier_autorisation_expiree_refusee(owner, enforced, gemini, db):
    op = granted_mail_operation(owner)
    with db.cursor() as cur:
        cur.execute("UPDATE data_grants SET created_at = now() - interval '1 hour', expires_at = now() - interval '1 second'")
    r = mail(owner, operation_id=op)
    assert r.status_code == 409 and r.get_json()["code"] == "grant_required" and gemini.seen == []


def test_prise_unique_de_l_operation(owner, enforced, db):
    import privacy_store as store
    op = mail(owner).get_json()["operation_id"]
    fp = store.fingerprint("mail", SECRET)
    assert store.claim_operation(user_id(db), op, fp) is True
    assert store.claim_operation(user_id(db), op, fp) is False  # un seul envoi à la fois
    assert store.claim_operation(user_id(db), op, "autre") is False
    with db.cursor() as cur:
        cur.execute("UPDATE held_messages SET payload = jsonb_set(payload, '{lease_until}', to_jsonb((now() - interval '1 minute')::text))")
    assert store.claim_operation(user_id(db), op, fp) is True  # bail expiré : envoi interrompu
    store.release_operation(user_id(db), op)
    assert store.claim_operation(user_id(db), op, fp) is True


def test_courrier_envoi_en_cours_refuse_un_second_envoi(owner, enforced, gemini, db):
    import privacy_store as store
    op = granted_mail_operation(owner)
    assert store.claim_operation(user_id(db), op, store.fingerprint("mail", SECRET))
    r = mail(owner, operation_id=op)
    assert r.status_code == 409 and r.get_json()["code"] == "resume_in_progress" and gemini.seen == []


def test_empreinte_ne_contient_pas_le_texte(owner, enforced, db):
    mail(owner)
    (op, payload), = held_rows(db)
    assert SECRET not in json.dumps(payload) and len(payload["fp"]) == 64


def test_voix_meme_identifiant_autre_morceau_refuse(owner, enforced, voice, db):
    store_reply(db, ["texte_libre"], text="Première phrase. Deuxième phrase.")
    op = speak(owner, "Première phrase.").get_json()["operation_id"]
    for category in ("voix", "texte_libre"):
        grant(owner, provider="gemini_tts", category=category, scope="message", operation_id=op)
    r = speak(owner, "Deuxième phrase.", operation_id=op)
    assert r.status_code == 409 and r.get_json()["code"] == "operation_text_changed" and voice == []
    assert speak(owner, "Première phrase.", operation_id=op).status_code == 200


# --- Voix : morceaux produits par l'interface (splitSpeech) -------------------------------------------------------
def split_speech(text):
    """Même découpage que web/src/lib/voice.ts."""
    import re
    t = text.strip()
    if len(t) <= 260:
        return [t] if t else []
    cut = -1
    for m in re.finditer(r"[.!?…]\s|\n", t):
        if 40 <= m.start() <= 220:
            cut = m.start() + 1
            break
    if cut < 0:
        cut = t.rfind(" ", 0, 201)
        if cut < 40:
            cut = 200
    first, rest = t[:cut].strip(), t[cut:].strip()[:900]
    return [first, rest] if rest else [first]


UI_REPLIES = [
    "## Résumé du jour\n\nVoici vos **rendez-vous** :\n- 09h00 : Réunion chantier Dupont à Douala, apporter les plans\n"
    "- 11h30 : Devis cuisine pour M. Kamga, relancer par mail\n- 15h00 : Livraison matériaux, vérifier le bon de commande\n\n"
    "Vous avez aussi 3 factures en attente de paiement, dont une de 450 000 FCFA. Souhaitez-vous que je prépare les relances ? " * 2,
    "Bonjour ! Voici le devis n° 2024-17 pour le client Dupont. Total : 1 250 000 FCFA TTC (TVA 19,25 %). "
    "Je peux l'envoyer par mail ou le convertir en PDF si vous préférez. " * 3,
    "Une phrase très longue sans ponctuation finale qui continue encore et encore pour dépasser la limite afin de tester "
    "la coupure au milieu des mots dans le découpage de l'interface utilisateur de FOX " * 3,
]


@pytest.mark.parametrize("reply_text", UI_REPLIES)
def test_voix_chaque_morceau_de_l_interface_est_rattache_a_sa_reponse(owner, enforced, voice, db, reply_text):
    store_reply(db, ["texte_libre"], text=reply_text)
    chunks = split_speech(reply_text)
    assert chunks
    for chunk in chunks:
        body = speak(owner, chunk).get_json()
        assert set(body["missing"]) == {"voix", "texte_libre"}, chunk[:60]  # rattaché : ni « fichier » ni catégories en trop


def test_voix_texte_modifie_par_l_interface_est_introuvable_donc_bloque(owner, enforced, voice, db):
    store_reply(db, ["texte_libre"], text="Votre devis est prêt pour le client Dupont.")
    for altered in ("Votre devis est prêt pour le client Durand.", "Votre devis est prêt pour le client Dupont. Et en plus.", "devis est prêt"):
        body = speak(owner, altered).get_json()
        if altered == "devis est prêt":
            assert "fichier" not in body["missing"]  # simple extrait d'une réponse enregistrée : rattaché
        else:
            assert "fichier" in body["missing"], altered
    assert voice == []


# --- C5 : suivi des envois ---------------------------------------------------------------------------------------
def test_suivi_des_envois_liste_les_metadonnees_sans_contenu(owner, gemini, helpers):
    gemini.append(helpers.response("Bonjour."))
    assert mail(owner).status_code == 200
    r = owner.get("/privacy/sends")
    assert r.status_code == 200
    body = r.get_json()
    assert body["enforcement_active"] is False and body["sends"]
    send = body["sends"][0]
    assert send["provider"] == "gemini" and send["label"] and "texte_libre" in send["categories"] and send["applied"] is False
    assert send["outcome_label"].startswith("envoyé")
    assert SECRET not in json.dumps(body)


def test_suivi_des_envois_reserve_a_la_session_web_et_a_son_proprietaire(client, owner, tester, gemini, helpers):
    gemini.append(helpers.response("Bonjour."))
    mail(owner)
    assert tester.get("/privacy/sends").get_json()["sends"] == []  # chacun ne voit que ses envois
    assert client.get("/privacy/sends", headers=__import__("test_app_commercial").HEADERS).status_code == 403  # jeton de service


def test_strict_dit_la_verite_sur_ce_qui_continue_de_marcher(owner):
    strict = next(level for level in owner.get("/privacy/settings").get_json()["levels"] if level["id"] == "strict")
    assert "règles locales" not in strict["summary"]
    assert "ne répondra" in strict["summary"] and "Agenda" in strict["summary"]
