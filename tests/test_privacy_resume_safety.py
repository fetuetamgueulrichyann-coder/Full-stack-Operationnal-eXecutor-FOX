"""C2, corrections : aucun contenu gardé en mode privé ni en Strict, expiration réelle, reprise sans perte silencieuse
ni double exécution (y compris après un arrêt brutal du serveur)."""
import threading

import pytest

from test_app_auth import say
from test_privacy_routes import SERVICE, audit_events, owner, tester  # noqa: F401
from test_app_auth import app_client, client  # noqa: F401
from test_privacy_grants import (SECRET, enforced, gemini, grant, held_rows, interrupted, new_chat,  # noqa: F401
                                 no_groq, user_id, with_conversation_grant)


class SimulatedCrash(BaseException):
    """Arrêt brutal du processus : n'est pas une Exception, donc aucun nettoyage « normal » ne s'exécute."""


def held_state(db):
    with db.cursor() as cur:
        cur.execute("SELECT payload FROM held_messages")
        rows = cur.fetchall()
    return rows[0][0] if rows else None


def make_held(owner, gemini, db, text=SECRET):
    """Message retenu (texte libre manquant), avec autorisation « message » accordée : prêt à être repris."""
    op = interrupted(owner, gemini, text)["operation_id"]
    assert grant(owner, provider="gemini", category="texte_libre", scope="message", operation_id=op).status_code == 201
    return op


def resume(owner, op, **body):
    return owner.post(f"/privacy/held/{op}/resume", json=body)


def expire_lease(db):
    with db.cursor() as cur:
        cur.execute("UPDATE held_messages SET payload = jsonb_set(payload, '{lease_until}', to_jsonb((now() - interval '1 minute')::text))")


def dump(db, table):
    with db.cursor() as cur:
        cur.execute(f"SELECT to_jsonb(t)::text FROM {table} t")
        return " ".join(r[0] for r in cur.fetchall())


# --- 1. Mode privé et Strict : aucun contenu conservé ------------------------------------------------------------
def test_mode_prive_aucun_contenu_retenu_cote_serveur(owner, enforced, gemini, helpers, db):
    owner.post("/private", json={"on": True})
    body = interrupted(owner, gemini, SECRET)
    assert body["code"] == "grant_required" and body["content_kept"] is False
    state = held_state(db)
    assert "text" not in state and "files" not in state and state["content_kept"] is False
    assert SECRET not in dump(db, "held_messages") and SECRET not in dump(db, "audit_log")
    assert SECRET not in str(owner.get("/privacy/grants").get_json())
    op = body["operation_id"]
    assert grant(owner, provider="gemini", category="texte_libre", scope="message", operation_id=op).status_code == 201
    r = resume(owner, op)  # sans le texte : refusé, rien n'est pris
    assert r.status_code == 400 and r.get_json()["code"] == "message_required" and held_state(db)["state"] == "held"
    gemini.append(helpers.response("Reçu."))
    r = resume(owner, op, text=SECRET)  # le navigateur renvoie le texte
    assert r.status_code == 200 and r.get_json()["reply"] == "Reçu."
    assert held_rows(db) == []


def test_activer_le_mode_prive_efface_le_texte_deja_retenu(owner, enforced, gemini, db):
    op = interrupted(owner, gemini, SECRET)["operation_id"]
    assert held_state(db)["text"] == SECRET
    owner.post("/private", json={"on": True})
    state = held_state(db)
    assert "text" not in state and state["content_kept"] is False and SECRET not in dump(db, "held_messages")
    assert resume(owner, op).status_code in (400, 409)  # il faut renvoyer le texte (ou l'autorisation manque encore)


def test_strict_ne_garde_aucun_message(owner, enforced, gemini, db):
    owner.post("/privacy/settings", json={"level": "strict"})
    assert say(owner, SECRET).status_code == 403
    assert held_rows(db) == [] and SECRET not in dump(db, "held_messages")


def test_passer_en_strict_supprime_les_messages_retenus(owner, enforced, gemini, db):
    interrupted(owner, gemini, SECRET)
    assert len(held_rows(db)) == 1
    owner.post("/privacy/settings", json={"level": "strict"})
    assert held_rows(db) == []


def test_reprise_en_strict_refuse_et_supprime(owner, enforced, gemini, db):
    import privacy_store as store

    op = make_held(owner, gemini, db)
    store.save_settings(user_id(db), level="strict")  # changé hors de la route : la reprise doit quand même refuser
    r = resume(owner, op)
    assert r.status_code == 403 and r.get_json()["code"] == "privacy_blocked"
    assert held_rows(db) == [] and gemini.seen == []


# --- 2. Expiration : suppression réelle ------------------------------------------------------------------------------
def age(db):
    with db.cursor() as cur:
        cur.execute("UPDATE held_messages SET created_at = now() - interval '1 hour', expires_at = now() - interval '55 minutes'")


def test_le_contenu_expire_est_supprime_physiquement(owner, enforced, gemini, db, agent):
    import push_worker

    interrupted(owner, gemini, SECRET)
    age(db)
    assert SECRET in dump(db, "held_messages")  # encore là physiquement, mais plus lisible
    assert push_worker.housekeeping() == 1  # le service d'arrière-plan nettoie sans attendre une requête
    assert held_rows(db) == [] and SECRET not in dump(db, "held_messages")


@pytest.mark.parametrize("trigger", ["liste", "nouvelle_retenue", "reprise"])
def test_l_expiration_est_aussi_purgee_a_l_usage(owner, enforced, gemini, db, trigger):
    op = interrupted(owner, gemini, SECRET)["operation_id"]
    age(db)
    if trigger == "liste":
        owner.get("/privacy/grants")
    elif trigger == "nouvelle_retenue":
        interrupted(owner, gemini, "autre")
        assert SECRET not in dump(db, "held_messages")
    else:
        assert resume(owner, op).status_code == 404
    assert SECRET not in dump(db, "held_messages")


def test_le_worker_nettoie_a_chaque_tour(agent):
    import inspect
    import push_worker

    assert "housekeeping()" in inspect.getsource(push_worker.main)


# --- 3. Reprise : arrêt du serveur, état intermédiaire, atomicité ------------------------------------------------------
def test_pendant_la_reprise_le_message_reste_en_base(owner, enforced, gemini, helpers, db, agent, monkeypatch):
    op = make_held(owner, gemini, db)
    seen = {}

    def spy(*a, **k):
        seen["state"] = held_state(db)
        return "ok", None

    monkeypatch.setattr(agent, "chat", lambda *a, **k: (seen.__setitem__("state", held_state(db)) or ("Bonjour", 0, [])))
    assert resume(owner, op).status_code == 200
    assert seen["state"]["state"] == "processing" and seen["state"]["text"] == SECRET  # jamais « retiré avant traitement »
    assert held_rows(db) == []


def test_arret_apres_la_prise_la_reprise_simultanee_est_refusee_puis_reprise_sure(owner, enforced, gemini, helpers, db, agent):
    import privacy_store as store

    op = make_held(owner, gemini, db)
    uid = user_id(db)
    status, claimed = store.claim_held(uid, op)  # le serveur « s'arrête » ici : ni traitement ni fin
    assert status == "claimed" and held_state(db)["text"] == SECRET
    r = resume(owner, op)
    assert r.status_code == 409 and r.get_json()["code"] == "resume_in_progress"  # bail encore valide
    assert held_state(db)["state"] == "processing" and gemini.seen == []
    expire_lease(db)  # le serveur a redémarré, le bail est expiré, aucun effet de bord noté
    gemini.append(helpers.response("Bonjour !"))
    r = resume(owner, op)
    assert r.status_code == 200 and r.get_json()["reply"] == "Bonjour !" and len(gemini.seen) == 1
    assert held_rows(db) == []


def test_arret_brutal_apres_un_effet_de_bord_jamais_relance(owner, enforced, gemini, helpers, db, agent, monkeypatch):
    import tools

    op = make_held(owner, gemini, db)
    calls = []

    def crashing_chat(*a, **k):
        calls.append(1)
        tools.REGISTRY["creer_pdf"].execute({"titre": "Note", "contenu": "Bonjour"}, user_id(db))  # effet de bord terminé
        raise SimulatedCrash()

    monkeypatch.setattr(agent, "chat", crashing_chat)
    with pytest.raises(SimulatedCrash):
        resume(owner, op)
    state = held_state(db)
    assert state["state"] == "processing" and state["effects"] == [{"tool": "creer_pdf", "done": True}]
    expire_lease(db)
    r = resume(owner, op)  # redémarrage : l'effet est noté, rien n'est relancé
    body = r.get_json()
    assert r.status_code == 409 and body["code"] == "grant_required_not_resumable" and body["message_text"] == SECRET
    assert calls == [1] and held_state(db)["state"] == "uncertain"
    again = resume(owner, op)  # le texte reste disponible jusqu'à l'expiration : pas de perte silencieuse
    assert again.status_code == 409 and again.get_json()["message_text"] == SECRET and calls == [1]
    with db.cursor() as cur:
        cur.execute("SELECT count(*) FROM files")
        assert cur.fetchone()[0] == 1


def test_arret_brutal_pendant_un_outil_resultat_incertain(owner, enforced, gemini, helpers, db, agent, monkeypatch):
    import tools

    op = make_held(owner, gemini, db)
    tool = tools.REGISTRY["creer_pdf"]

    def dying(**k):
        raise SimulatedCrash()

    monkeypatch.setattr(agent, "chat", lambda *a, **k: tool.execute({"titre": "Note", "contenu": "Bonjour"}, user_id(db)))
    monkeypatch.setattr(type(tool), "run", property(lambda self: dying), raising=False) if False else None
    monkeypatch.setitem(tools.REGISTRY, "creer_pdf", __import__("dataclasses").replace(tool, run=dying))
    monkeypatch.setattr(agent, "chat", lambda *a, **k: tools.REGISTRY["creer_pdf"].execute({"titre": "Note", "contenu": "x"}, user_id(db)))
    with pytest.raises(SimulatedCrash):
        resume(owner, op)
    assert held_state(db)["effects"] == [{"tool": "creer_pdf", "done": False}]  # noté AVANT le lancement
    expire_lease(db)
    r = resume(owner, op)
    body = r.get_json()
    assert r.status_code == 409 and body["code"] == "operation_uncertain" and "incertain" in body["error"]
    assert "Vérifie" in body["error"] and body["message_text"] == SECRET


def test_si_l_effet_ne_peut_pas_etre_note_l_outil_n_est_pas_lance(owner, enforced, gemini, helpers, db, agent, monkeypatch):
    import privacy_store as store

    op = make_held(owner, gemini, db, "Fais un PDF")
    # l'état ne peut plus être écrit en base : l'outil à effet de bord ne doit pas tourner
    monkeypatch.setattr(store, "record_effect", lambda *a, **k: (_ for _ in ()).throw(store.HeldGone()))
    gemini.extend([helpers.response(calls=[helpers.call("creer_pdf", titre="Note", contenu="Bonjour")]), helpers.response("fini")])
    resume(owner, op)
    with db.cursor() as cur:
        cur.execute("SELECT count(*) FROM files")
        assert cur.fetchone()[0] == 0


def test_panne_sans_effet_le_message_reste_reessayable(owner, enforced, gemini, helpers, db, agent, monkeypatch):
    op = make_held(owner, gemini, db)
    real_chat = agent.chat
    monkeypatch.setattr(agent, "chat", lambda *a, **k: (_ for _ in ()).throw(agent.LLMUnavailable("panne")))
    r = resume(owner, op)
    assert r.status_code == 503 and r.get_json()["message_text"] == SECRET  # texte rendu, rien de perdu
    state = held_state(db)
    assert state["state"] == "held" and "claim" not in state
    monkeypatch.setattr(agent, "chat", real_chat)
    gemini.append(helpers.response("Bonjour !"))
    assert resume(owner, op).status_code == 200 and held_rows(db) == []


def test_panne_apres_un_effet_est_incertaine_et_jamais_relancee(owner, enforced, gemini, helpers, db, agent, monkeypatch):
    import tools

    op = make_held(owner, gemini, db)
    calls = []

    def chat(*a, **k):
        calls.append(1)
        tools.REGISTRY["creer_pdf"].execute({"titre": "Note", "contenu": "Bonjour"}, user_id(db))
        raise agent.LLMUnavailable("panne")

    monkeypatch.setattr(agent, "chat", chat)
    r = resume(owner, op)
    assert r.status_code == 409 and r.get_json()["code"] == "grant_required_not_resumable" and r.get_json()["message_text"] == SECRET
    assert resume(owner, op).status_code == 409 and calls == [1]


def test_nouvelle_autorisation_manquante_pendant_la_reprise_retient_de_nouveau(owner, enforced, gemini, helpers, db):
    with_conv = with_conversation_grant(owner, db)  # texte libre accordé pour la conversation
    gemini.append(helpers.response(calls=[helpers.call("lister_rdv")]))
    body = interrupted(owner, gemini, "Mon agenda et mes clients", chat_id=with_conv)
    op = body["operation_id"]
    assert body["missing"] == ["personnel"]
    assert grant(owner, provider="gemini", category="personnel", scope="message", operation_id=op).status_code == 201
    gemini.extend([helpers.response(calls=[helpers.call("lister_rdv")]), helpers.response(calls=[helpers.call("lister_clients")])])
    r = resume(owner, op)
    assert r.status_code == 409 and r.get_json()["operation_id"] == op and r.get_json()["missing"] == ["metier"]
    state = held_state(db)
    assert state["state"] == "held" and "claim" not in state and state["text"] == "Mon agenda et mes clients"
    assert grant(owner, provider="gemini", category="metier", scope="message", operation_id=op).status_code == 201
    gemini.extend([helpers.response(calls=[helpers.call("lister_rdv")]), helpers.response(calls=[helpers.call("lister_clients")]), helpers.response("Voilà.")])
    r = resume(owner, op)
    assert r.status_code == 200 and r.get_json()["reply"] == "Voilà." and held_rows(db) == []


def test_une_seule_prise_possible_meme_en_concurrence(owner, enforced, gemini, db):
    import privacy_store as store

    op = make_held(owner, gemini, db)
    uid = user_id(db)
    results, errors, barrier = [], [], threading.Barrier(4)

    def attempt():
        barrier.wait()
        try:
            results.append(store.claim_held(uid, op)[0])
        except Exception as exc:  # noqa: BLE001
            errors.append(repr(exc))

    threads = [threading.Thread(target=attempt) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == [], errors
    assert sorted(results) == ["claimed"] + ["in_progress"] * 3


def test_la_fin_d_une_reprise_ne_touche_pas_une_autre_prise(owner, enforced, gemini, db):
    import privacy_store as store

    op = make_held(owner, gemini, db)
    uid = user_id(db)
    _, first = store.claim_held(uid, op)
    expire_lease(db)
    _, second = store.claim_held(uid, op)  # reprise après arrêt
    assert second["claim"] != first["claim"]
    assert store.finish_held(uid, op, first["claim"], "delete") is False  # l'ancienne prise ne supprime rien
    assert held_state(db)["claim"] == second["claim"]


# --- 4. GET /privacy/grants : site seulement, isolation ------------------------------------------------------------------
def test_lecture_des_autorisations_isolee_entre_utilisateurs(owner, tester, enforced, gemini, db):
    chat = new_chat(db, user_id(db))
    grant(owner, provider="gemini", category="texte_libre", scope="conversation", chat_id=chat)
    new_chat(db, user_id(db))  # conversation plus récente, non autorisée : le message sera retenu
    op = interrupted(owner, gemini, SECRET)["operation_id"]
    mine = owner.get("/privacy/grants").get_json()
    assert len(mine["grants"]) == 1 and mine["held"][0]["operation_id"] == op
    theirs = tester.get("/privacy/grants").get_json()
    assert theirs == {"grants": [], "held": []}
