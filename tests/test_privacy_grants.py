"""Phase 1c, C2 : routes des autorisations, message retenu, reprise sûre et atomique.

L'application des niveaux reste inactive en production (ENFORCEMENT_ACTIVE = False) : ces tests l'activent
localement pour exercer la mécanique, qui sera branchée à l'interface (C5) et à Telegram (1d).
"""
import threading

import pytest

from test_app_auth import say
from test_privacy_routes import SERVICE, audit_events, owner, tester  # noqa: F401
from test_app_auth import TOKEN, app_client, client, signup  # noqa: F401

SECRET = "SECRET-MESSAGE-RETENU-À-NE-JAMAIS-JOURNALISER"


@pytest.fixture
def enforced(agent, monkeypatch):
    import privacy

    monkeypatch.setattr(privacy, "ENFORCEMENT_ACTIVE", True)
    monkeypatch.delenv("PRIVACY_BLOCK_ALL", raising=False)


@pytest.fixture
def gemini(agent, monkeypatch):
    class Queue(list):
        seen = None

    queue, seen = Queue(), []

    def fake(model, contents, config):
        seen.append(model)
        return queue.pop(0)

    monkeypatch.setattr(agent.transport.client.models, "generate_content", fake)
    queue.seen = seen
    return queue


@pytest.fixture
def no_groq(agent, monkeypatch):
    calls = []
    monkeypatch.setattr(agent.transport.httpx, "post", lambda *a, **k: calls.append(a) or pytest.fail("Groq ne doit pas être appelé"))
    return calls


def user_id(db, name="chef"):
    with db.cursor() as cur:
        cur.execute("SELECT id FROM users WHERE username = %s", (name,))
        return cur.fetchone()[0]


def chat_of(owner):
    return owner.get("/chats").get_json().get("current") or owner.get("/chats").get_json()


def new_chat(db, uid):
    with db.cursor() as cur:
        cur.execute("INSERT INTO chats (user_id, title) VALUES (%s, 'test') RETURNING id", (uid,))
        return cur.fetchone()[0]


def held_rows(db):
    with db.cursor() as cur:
        cur.execute("SELECT operation_id, payload FROM held_messages ORDER BY id")
        return cur.fetchall()


def grant(c, **kw):
    return c.post("/privacy/grants", json=kw)


def interrupted(owner, gemini, text="Salut", **extra):
    response = say(owner, text, **extra)
    assert response.status_code == 409, response.get_json()
    return response.get_json()


# --- Accès et validation ------------------------------------------------------------------------------------
def test_sans_session_rien_n_est_accessible(client):
    for method, path in (("GET", "/privacy/grants"), ("POST", "/privacy/grants"), ("DELETE", "/privacy/grants/1"),
                         ("POST", "/privacy/grants/revoke-all"), ("POST", "/privacy/held/" + "a" * 32 + "/resume"),
                         ("POST", "/privacy/held/" + "a" * 32 + "/cancel")):
        assert client.open(path, method=method, json={}).status_code == 401, path


def test_le_bot_ne_peut_ni_creer_ni_revoquer_une_autorisation(client, make_owner):
    make_owner(telegram_id=4242)
    for method, path in (("POST", "/privacy/grants"), ("DELETE", "/privacy/grants/1"), ("POST", "/privacy/grants/revoke-all")):
        r = client.open(path, method=method, json={"telegram_id": 4242}, headers=SERVICE)
        assert r.status_code == 403 and "site" in r.get_json()["error"], path
    assert client.get("/privacy/grants?telegram_id=4242", headers=SERVICE).status_code == 403  # lecture aussi : site seulement
    for suffix in ("resume", "cancel"):
        r = client.post(f"/privacy/held/{'a' * 32}/{suffix}", json={"telegram_id": 4242}, headers=SERVICE)
        assert r.status_code == 403, suffix


def test_creation_d_une_autorisation_de_conversation(owner, db):
    chat = new_chat(db, user_id(db))
    r = grant(owner, provider="gemini", category="texte_libre", scope="conversation", chat_id=chat)
    assert r.status_code == 201
    body = r.get_json()["grant"]
    assert body["scope"] == "conversation" and body["chat_id"] == chat and body["file_id"] is None
    listed = owner.get("/privacy/grants").get_json()
    assert [g["id"] for g in listed["grants"]] == [body["id"]] and listed["held"] == []
    assert audit_events(db, "privacy_grant")[0]["category"] == "texte_libre"


@pytest.mark.parametrize("payload", [
    {}, {"provider": "gemini"}, {"provider": "x", "category": "texte_libre", "scope": "conversation"},
    {"provider": "gemini", "category": "secret", "scope": "conversation", "chat_id": 1},
    {"provider": "gemini", "category": "texte_libre", "scope": "toujours", "chat_id": 1},
    {"provider": "gemini", "category": "texte_libre", "scope": "conversation", "chat_id": "1"},
    {"provider": "gemini", "category": "texte_libre", "scope": "conversation", "chat_id": True},
    {"provider": "gemini", "category": "texte_libre", "scope": "conversation"},
    {"provider": "gemini", "category": "fichier", "scope": "conversation", "chat_id": 1, "file_id": "pas-un-uuid"},
    {"provider": "gemini", "category": "texte_libre", "scope": "message", "operation_id": "zz"},
])
def test_creation_refuse_les_corps_invalides(owner, db, payload):
    if type(payload.get("chat_id")) is int:
        payload = {**payload, "chat_id": new_chat(db, user_id(db))}
    assert grant(owner, **payload).status_code in (400, 404)
    assert owner.get("/privacy/grants").get_json()["grants"] == []


def test_on_ne_peut_pas_autoriser_la_conversation_d_un_autre(owner, tester, accounts, db):
    other_chat = new_chat(db, user_id(db, "marie"))
    r = grant(owner, provider="gemini", category="texte_libre", scope="conversation", chat_id=other_chat)
    assert r.status_code == 400 and owner.get("/privacy/grants").get_json()["grants"] == []


def test_un_testeur_ne_peut_pas_autoriser_gemini(tester, db):
    chat = new_chat(db, user_id(db, "marie"))
    assert grant(tester, provider="gemini", category="texte_libre", scope="conversation", chat_id=chat).status_code == 400
    assert grant(tester, provider="groq", category="texte_libre", scope="conversation", chat_id=chat).status_code == 201


def test_revocation_unitaire_et_totale_avec_isolation(owner, tester, db):
    chat = new_chat(db, user_id(db))
    ids = [grant(owner, provider="gemini", category=c, scope="conversation", chat_id=chat).get_json()["grant"]["id"]
           for c in ("texte_libre", "personnel", "metier")]
    assert tester.delete(f"/privacy/grants/{ids[0]}", json={}).status_code == 404  # pas la sienne
    assert owner.delete(f"/privacy/grants/{ids[0]}", json={}).status_code == 200
    assert owner.delete(f"/privacy/grants/{ids[0]}", json={}).status_code == 404  # déjà révoquée
    assert owner.post("/privacy/grants/revoke-all", json={}).get_json()["revoked"] == 2
    assert owner.get("/privacy/grants").get_json()["grants"] == []
    assert len(audit_events(db, "privacy_grant_revoked")) == 2


def test_plafond_d_autorisations_actives(owner, db, monkeypatch):
    import app

    monkeypatch.setattr(app, "MAX_ACTIVE_GRANTS", 2)
    chat = new_chat(db, user_id(db))
    for c in ("texte_libre", "personnel"):
        assert grant(owner, provider="gemini", category=c, scope="conversation", chat_id=chat).status_code == 201
    r = grant(owner, provider="gemini", category="metier", scope="conversation", chat_id=chat)
    assert r.status_code == 429 and r.get_json()["code"] == "too_many_grants"


# --- Message retenu : le message n'est pas envoyé, il est retenu ---------------------------------------------
def test_sans_enforcement_rien_n_est_retenu(owner, gemini, helpers, db, agent):
    gemini.append(helpers.response("Bonjour !"))
    r = say(owner, "Salut")
    assert r.status_code == 200 and r.get_json()["reply"] == "Bonjour !"
    assert held_rows(db) == []


def test_un_message_sans_autorisation_est_retenu_et_rien_n_est_envoye(owner, enforced, gemini, no_groq, db):
    body = interrupted(owner, gemini, SECRET)
    assert body["code"] == "grant_required" and body["resumable"] is True
    assert body["provider"] == "gemini" and body["missing"] == ["texte_libre"] and len(body["operation_id"]) == 32
    assert gemini.seen == [] and no_groq == []  # ni Gemini, ni bascule vers Groq
    rows = held_rows(db)
    assert len(rows) == 1 and rows[0][0] == body["operation_id"] and rows[0][1]["text"] == SECRET
    listed = owner.get("/privacy/grants").get_json()
    assert listed["held"][0]["operation_id"] == body["operation_id"] and listed["held"][0]["missing"] == ["texte_libre"]
    assert SECRET not in str(listed) and SECRET not in str(body)


def test_le_message_retenu_ne_se_retrouve_dans_aucun_journal(owner, enforced, gemini, db):
    body = interrupted(owner, gemini, SECRET)
    owner.post(f"/privacy/held/{body['operation_id']}/cancel", json={})
    with db.cursor() as cur:
        cur.execute("SELECT to_jsonb(a)::text FROM audit_log a")
        assert SECRET not in " ".join(r[0] for r in cur.fetchall())
        cur.execute("SELECT count(*) FROM conversations WHERE user_message LIKE %s OR bot_reply LIKE %s", (f"%{SECRET}%",) * 2)
        assert cur.fetchone()[0] == 0  # une opération interrompue n'entre pas dans l'historique


def test_niveau_strict_refuse_sans_retenir(owner, enforced, gemini, db):
    owner.post("/privacy/settings", json={"level": "strict"})
    r = say(owner, SECRET)
    assert r.status_code == 403 and r.get_json()["code"] == "privacy_blocked"
    assert held_rows(db) == [] and gemini.seen == []


def test_l_interrupteur_garde_la_reponse_modele_indisponible(owner, enforced, gemini, monkeypatch):
    monkeypatch.setenv("PRIVACY_BLOCK_ALL", "1")
    r = say(owner, SECRET)
    assert r.status_code == 503 and r.get_json()["code"] == "model_unavailable" and gemini.seen == []


# --- Reprise -------------------------------------------------------------------------------------------------
def test_reprise_apres_autorisation_envoie_une_seule_fois_et_ne_recompte_pas_le_quota(owner, enforced, gemini, helpers, db):
    body = interrupted(owner, gemini, "Salut")
    op = body["operation_id"]
    with db.cursor() as cur:
        cur.execute("SELECT calls FROM user_usage")
        calls_before = cur.fetchone()[0]
    # sans autorisation : toujours retenu, rien n'est consommé
    r = owner.post(f"/privacy/held/{op}/resume", json={})
    assert r.status_code == 409 and r.get_json()["missing"] == ["texte_libre"] and len(held_rows(db)) == 1
    assert grant(owner, provider="gemini", category="texte_libre", scope="message", operation_id=op).status_code == 201
    gemini.append(helpers.response("Bonjour !"))
    r = owner.post(f"/privacy/held/{op}/resume", json={})
    assert r.status_code == 200 and r.get_json()["reply"] == "Bonjour !"
    assert gemini.seen and held_rows(db) == []
    with db.cursor() as cur:
        cur.execute("SELECT calls FROM user_usage")
        assert cur.fetchone()[0] == calls_before
    assert [e["outcome"] for e in audit_events(db, "privacy_held")] == ["held", "resumed"]
    assert owner.post(f"/privacy/held/{op}/resume", json={}).status_code == 404  # déjà reprise


def test_la_reprise_double_simultanee_n_aboutit_qu_une_fois(owner, enforced, gemini, helpers, agent, db, app_client):
    body = interrupted(owner, gemini)
    op = body["operation_id"]
    grant(owner, provider="gemini", category="texte_libre", scope="message", operation_id=op)
    gemini.extend([helpers.response("Bonjour !"), helpers.response("DEUXIÈME")])
    results, barrier = [], threading.Barrier(4)

    def attempt():
        c = app_client.test_client()
        c.set_cookie("fox_session", owner.get_cookie("fox_session").value) if owner.get_cookie("fox_session") else None
        barrier.wait()
        results.append(c.post(f"/privacy/held/{op}/resume", json={}).status_code)

    threads = [threading.Thread(target=attempt) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results.count(200) == 1 and all(r in (404, 409) for r in results if r != 200), results  # 409 : « déjà en cours »
    assert len(gemini.seen) == 1


def test_reprise_apres_expiration_ou_annulation(owner, enforced, gemini, db):
    op = interrupted(owner, gemini)["operation_id"]
    with db.cursor() as cur:
        cur.execute("UPDATE held_messages SET created_at = now() - interval '1 hour', expires_at = now() - interval '55 minutes'")
    assert owner.post(f"/privacy/held/{op}/resume", json={}).status_code == 404
    assert grant(owner, provider="gemini", category="texte_libre", scope="message", operation_id=op).status_code == 404
    op2 = interrupted(owner, gemini)["operation_id"]
    assert owner.post(f"/privacy/held/{op2}/cancel", json={}).status_code == 200
    assert owner.post(f"/privacy/held/{op2}/resume", json={}).status_code == 404
    assert owner.post(f"/privacy/held/{op2}/cancel", json={}).status_code == 404


def test_un_autre_utilisateur_ne_peut_ni_reprendre_ni_annuler_ni_autoriser(owner, tester, enforced, gemini, db):
    op = interrupted(owner, gemini)["operation_id"]
    for path in (f"/privacy/held/{op}/resume", f"/privacy/held/{op}/cancel"):
        assert tester.post(path, json={}).status_code == 404
    assert grant(tester, provider="groq", category="texte_libre", scope="message", operation_id=op).status_code == 404
    assert len(held_rows(db)) == 1


def test_l_autorisation_de_message_doit_correspondre_a_la_demande(owner, enforced, gemini):
    op = interrupted(owner, gemini)["operation_id"]
    assert grant(owner, provider="gemini", category="metier", scope="message", operation_id=op).status_code == 400
    assert grant(owner, provider="groq", category="texte_libre", scope="message", operation_id=op).status_code == 400
    assert owner.get("/privacy/grants").get_json()["grants"] == []


def test_identifiant_d_operation_invalide(owner):
    assert owner.post("/privacy/held/pas-valide/resume", json={}).status_code == 400
    assert owner.post("/privacy/held/pas-valide/cancel", json={}).status_code == 400


# --- Interruption en cours d'opération : reprise sûre seulement si aucun effet de bord ------------------------
def with_conversation_grant(owner, db, category="texte_libre"):
    chat_id = new_chat(db, user_id(db))
    assert grant(owner, provider="gemini", category=category, scope="conversation", chat_id=chat_id).status_code == 201
    return chat_id


def test_outil_de_lecture_puis_autorisation_manquante_reprise_possible(owner, enforced, gemini, helpers, db):
    chat = with_conversation_grant(owner, db)
    gemini.extend([helpers.response(calls=[helpers.call("lister_rdv")])])  # tour 1 autorisé ; l'outil ajoute « personnel »
    body = interrupted(owner, gemini, chat_id=chat)
    assert body["missing"] == ["personnel"] and body["resumable"] is True and len(gemini.seen) == 1
    op = body["operation_id"]
    assert grant(owner, provider="gemini", category="personnel", scope="message", operation_id=op).status_code == 201
    gemini.extend([helpers.response(calls=[helpers.call("lister_rdv")]), helpers.response("Rien de prévu.")])
    r = owner.post(f"/privacy/held/{op}/resume", json={})
    assert r.status_code == 200 and r.get_json()["reply"] == "Rien de prévu."


def test_outil_a_effet_de_bord_deja_execute_aucune_reprise_automatique(owner, enforced, gemini, helpers, db):
    chat = with_conversation_grant(owner, db)
    gemini.append(helpers.response(calls=[
        helpers.call("creer_pdf", titre="Note", contenu="Bonjour"), helpers.call("lister_rdv"),
    ]))
    r = say(owner, "Fais un PDF et regarde mon agenda", chat_id=chat)
    body = r.get_json()
    assert r.status_code == 409 and body["code"] == "grant_required_not_resumable" and body["resumable"] is False
    assert body["tools"] == ["creer_pdf"] and "creer_pdf" in body["error"] and "vérifie" in body["error"].lower()
    assert held_rows(db) == []  # rien n'est retenu : pas de reprise possible
    assert owner.post(f"/privacy/held/{body['operation_id']}/resume", json={}).status_code == 404
    assert audit_events(db, "privacy_held")[-1]["outcome"] == "not_resumable"
    with db.cursor() as cur:
        cur.execute("SELECT count(*) FROM files")
        assert cur.fetchone()[0] == 1  # le PDF existe une seule fois


def test_resultat_d_outil_incertain_est_signale(owner, enforced, gemini, helpers, db):
    chat = with_conversation_grant(owner, db)
    gemini.append(helpers.response(calls=[helpers.call("creer_pdf", titre="Note", contenu=""), helpers.call("lister_rdv")]))
    body = say(owner, "Fais un PDF vide et regarde mon agenda", chat_id=chat).get_json()
    assert body["code"] == "operation_uncertain" and body["resumable"] is False
    assert "incertain" in body["error"] and "Vérifie" in body["error"] and body["tools"] == ["creer_pdf"]
    assert held_rows(db) == [] and audit_events(db, "privacy_held")[-1]["outcome"] == "uncertain"


def test_pas_de_bascule_vers_un_autre_fournisseur_apres_un_refus(owner, enforced, gemini, no_groq, agent, monkeypatch):
    monkeypatch.setattr(agent, "GROQ_API_KEY", "g")  # un secours existerait, mais il ne doit pas servir
    monkeypatch.setattr(agent, "GEMINI_FALLBACK_MODEL", "autre-modele")
    body = interrupted(owner, gemini)
    assert body["provider"] == "gemini" and no_groq == [] and gemini.seen == []


# --- Registre des outils rejouables --------------------------------------------------------------------------------
REPLAYABLE = {"lire_agenda", "lister_rdv", "lister_clients", "lister_devis", "lister_chantiers", "lister_ecritures", "bilan", "lister_taches"}


def test_seuls_des_outils_de_pure_lecture_declares_sont_rejouables(agent, monkeypatch):
    import tools

    monkeypatch.setattr(tools, "REGISTRY", dict(tools.REGISTRY))  # lire_agenda n'existe que si Google est configuré
    tools.register_calendar_tools()
    registry = tools.REGISTRY
    assert {n for n, t in registry.items() if t.replayable} == REPLAYABLE
    assert all(not registry[n].needs_confirmation for n in REPLAYABLE)
    # les outils de création de fichiers sont classés « lecture » mais ont un effet : jamais rejouables
    for name in ("creer_pdf", "creer_word", "creer_excel", "creer_archive"):
        assert registry[name].replayable is False


def test_suivi_des_effets():
    import operation

    assert operation.resumable() and operation.summary() == {"started": [], "uncertain": []}
    token = operation.begin()
    try:
        assert operation.resumable()
        a = operation.start("a")
        operation.finish(a)
        operation.start("b")
        assert not operation.resumable()
        assert operation.summary() == {"started": ["a", "b"], "uncertain": ["b"]}
    finally:
        operation.end(token)
    assert operation.resumable()
