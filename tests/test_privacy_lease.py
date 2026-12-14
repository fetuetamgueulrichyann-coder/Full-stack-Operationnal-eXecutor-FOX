"""C2, dernière vérification : bail de reprise renouvelé, un seul propriétaire à la fois, vraies garanties PostgreSQL,
et aucun contenu de message retenu dans les journaux.

Les durées sont réduites (bail d'une seconde et demie) pour simuler un traitement qui dépasse le bail sans attendre
5 minutes. Tous ces tests tournent sur un vrai serveur PostgreSQL (jamais SQLite), avec de vraies connexions distinctes.
"""
import ast
import inspect
import textwrap
import threading
import time
from datetime import timedelta

import pytest

from test_app_auth import say
from test_privacy_routes import SERVICE, audit_events, owner, tester  # noqa: F401
from test_app_auth import app_client, client  # noqa: F401
from test_privacy_grants import (SECRET, enforced, gemini, grant, held_rows, interrupted, new_chat,  # noqa: F401
                                 no_groq, user_id)
from test_privacy_resume_safety import (SimulatedCrash, dump, expire_lease, held_state, make_held, resume)  # noqa: F401


@pytest.fixture
def short_lease(monkeypatch):
    import privacy

    monkeypatch.setattr(privacy, "HELD_PROCESSING_LEASE", timedelta(seconds=1.5))
    monkeypatch.setattr(privacy, "HELD_LEASE_RENEW", timedelta(seconds=0.3))
    return privacy


@pytest.fixture
def no_heartbeat(short_lease, monkeypatch):
    monkeypatch.setattr(short_lease, "HELD_LEASE_RENEW", timedelta(seconds=1000))  # le renouvellement ne se produit pas
    monkeypatch.setattr(short_lease, "HELD_PROCESSING_LEASE", timedelta(seconds=1.0))


def count(db, table):
    with db.cursor() as cur:
        cur.execute(f"SELECT count(*) FROM {table}")
        return cur.fetchone()[0]


def lease_until(db):
    with db.cursor() as cur:
        cur.execute("SELECT (payload->>'lease_until')::timestamptz FROM held_messages")
        row = cur.fetchone()
        return row[0] if row else None


def background(fn, delay):
    result = {}

    def run():
        time.sleep(delay)
        result["value"] = fn()

    thread = threading.Thread(target=run)
    thread.start()
    return thread, result


# --- 1. Renouvellement du bail pendant un traitement long --------------------------------------------------------------
def test_un_traitement_plus_long_que_le_bail_le_conserve(owner, enforced, gemini, db, agent, short_lease, monkeypatch):
    import privacy_store as store

    op = make_held(owner, gemini, db)
    uid = user_id(db)
    calls, seen = [], {}

    def long_chat(*a, **k):
        calls.append(1)
        seen["start"] = lease_until(db)
        thread, takeover = background(lambda: store.claim_held(uid, op)[0], 2.6)  # bien après le bail initial (1,5 s)
        time.sleep(3.2)
        thread.join()
        seen["takeover"] = takeover["value"]
        seen["end"] = lease_until(db)
        return "Bonjour", 0, []

    monkeypatch.setattr(agent, "chat", long_chat)
    r = resume(owner, op)
    assert r.status_code == 200 and calls == [1]
    assert seen["takeover"] == "in_progress"  # le bail a été renouvelé : personne ne peut le reprendre
    assert seen["end"] > seen["start"]  # la date de fin du bail a réellement avancé
    assert held_rows(db) == []


def test_deux_reprises_concurrentes_pendant_un_long_traitement(owner, enforced, gemini, db, agent, short_lease, app_client, monkeypatch):
    op = make_held(owner, gemini, db)
    calls, results = [], {}

    def slow_chat(*a, **k):
        calls.append(1)
        time.sleep(3.0)
        return "Bonjour", 0, []

    monkeypatch.setattr(agent, "chat", slow_chat)
    cookie = owner.get_cookie("fox_session")

    def attempt(name, delay):
        time.sleep(delay)
        c = app_client.test_client()
        if cookie:
            c.set_cookie("fox_session", cookie.value)
        results[name] = c.post(f"/privacy/held/{op}/resume", json={}).status_code

    threads = [threading.Thread(target=attempt, args=(n, d)) for n, d in (("a", 0), ("b", 0.5), ("c", 2.4))]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results == {"a": 200, "b": 409, "c": 409}  # « c » arrive bien après l'expiration du bail initial
    assert calls == [1] and held_rows(db) == []


# --- 2. Un ancien traitement ne continue pas après perte du bail ----------------------------------------------------------
def takeover_during(db, op, delay=1.5):
    import privacy_store as store

    return background(lambda: store.claim_held(user_id(db), op), delay)


def test_ancien_traitement_arrete_avant_son_prochain_envoi(owner, enforced, gemini, helpers, db, no_heartbeat, agent, monkeypatch):
    op = make_held(owner, gemini, db)
    thread, takeover = takeover_during(db, op)

    def slow_first(model, contents, config):
        gemini.seen.append(model)
        time.sleep(1.8)  # bail (1 s) expiré ; un autre traitement a pris la reprise
        return helpers.response(calls=[helpers.call("lister_rdv")])

    monkeypatch.setattr(agent.transport.client.models, "generate_content", slow_first)
    r = resume(owner, op)
    thread.join()
    status, new = takeover["value"]
    assert status == "claimed"
    assert r.status_code == 409 and r.get_json()["code"] == "resume_lost"
    assert len(gemini.seen) == 1  # le second envoi n'a jamais eu lieu
    assert count(db, "conversations") == 0
    state = held_state(db)
    assert state["claim"] == new["claim"] and state["state"] == "processing"  # la ligne du nouveau propriétaire est intacte


def test_ancien_traitement_ne_lance_pas_un_outil_a_effet_de_bord(owner, enforced, gemini, helpers, db, no_heartbeat, agent, monkeypatch):
    op = make_held(owner, gemini, db)
    thread, takeover = takeover_during(db, op)

    def slow_first(model, contents, config):
        time.sleep(1.8)
        return helpers.response(calls=[helpers.call("creer_pdf", titre="Note", contenu="Bonjour")])

    monkeypatch.setattr(agent.transport.client.models, "generate_content", slow_first)
    r = resume(owner, op)
    thread.join()
    assert r.status_code == 409 and r.get_json()["code"] == "resume_lost"
    assert count(db, "files") == 0  # l'effet de bord n'a pas eu lieu


def test_ancien_traitement_n_enregistre_pas_la_reponse(owner, enforced, gemini, helpers, db, no_heartbeat, agent, monkeypatch):
    op = make_held(owner, gemini, db)
    thread, takeover = takeover_during(db, op)

    def slow_reply(model, contents, config):
        time.sleep(1.8)
        return helpers.response("Réponse tardive")

    monkeypatch.setattr(agent.transport.client.models, "generate_content", slow_reply)
    r = resume(owner, op)
    thread.join()
    assert r.status_code == 409 and r.get_json()["code"] == "resume_lost"
    assert count(db, "conversations") == 0  # pas de doublon d'échange


def test_le_nouveau_proprietaire_peut_terminer_normalement(owner, enforced, gemini, helpers, db, no_heartbeat, agent):
    import privacy_store as store

    op = make_held(owner, gemini, db)
    uid = user_id(db)
    _, first = store.claim_held(uid, op)
    time.sleep(1.2)
    status, second = store.claim_held(uid, op)
    assert status == "claimed" and second["claim"] != first["claim"]
    assert store.touch_lease(uid, op, first["claim"]) is False  # l'ancien n'a plus aucun droit
    assert store.touch_lease(uid, op, second["claim"]) is True
    assert store.finish_held(uid, op, first["claim"], "delete") is False
    assert store.finish_held(uid, op, second["claim"], "delete") is True


def test_un_effet_note_empeche_un_ancien_traitement_de_continuer(owner, enforced, gemini, db):
    import privacy_store as store

    op = make_held(owner, gemini, db)
    uid = user_id(db)
    _, first = store.claim_held(uid, op)
    store.record_effect(uid, op, first["claim"], "start", "creer_pdf", 0)
    expire_lease(db)
    status, _ = store.claim_held(uid, op)  # redémarrage : effet noté, donc incertain
    assert status == "uncertain"
    assert store.touch_lease(uid, op, first["claim"]) is False  # l'ancien traitement, s'il vit encore, est stoppé
    with pytest.raises(store.HeldGone):
        store.record_effect(uid, op, first["claim"], "start", "autre", 1)


# --- 3. Garanties PostgreSQL --------------------------------------------------------------------------------------------
def test_les_tests_tournent_sur_un_vrai_postgresql(db):
    with db.cursor() as cur:
        cur.execute("SELECT version(), current_setting('transaction_isolation')")
        version, isolation = cur.fetchone()
    assert version.startswith("PostgreSQL") and isolation == "read committed"


def test_le_verrou_de_ligne_postgresql_serialise_les_prises(owner, enforced, gemini, db):
    """Connexion A : verrou FOR UPDATE ouvert. Une prise concurrente (autre connexion) doit ATTENDRE, puis voir l'état
    écrit par A (et non un état périmé) : c'est la garantie transactionnelle de PostgreSQL, pas du code Python."""
    import privacy_store as store

    op = make_held(owner, gemini, db)
    uid = user_id(db)
    conn = db.pool.getconn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT payload FROM held_messages WHERE operation_id = %s FOR UPDATE", (op,))
        thread, other = background(lambda: store.claim_held(uid, op)[0], 0)
        time.sleep(0.8)
        assert "value" not in other  # bloquée par le verrou de A
        cur.execute("UPDATE held_messages SET payload = payload || jsonb_build_object('state', 'processing', 'claim', 'A', "
                    "'lease_until', (now() + interval '1 minute')::text)")
        conn.commit()
        thread.join(timeout=10)
        assert other["value"] == "in_progress"  # elle relit l'état validé par A
    finally:
        db.pool.putconn(conn)


def test_course_repetee_jamais_deux_prises(owner, db):
    import privacy_store as store

    uid = user_id(db)
    chat = new_chat(db, uid)
    for round_number in range(25):
        op = f"{round_number:032x}"
        store.hold_message(uid, chat, op, {"text": "x", "provider": "gemini", "missing": ["texte_libre"], "content_kept": True})
        results, barrier = [], threading.Barrier(4)

        def attempt():
            barrier.wait()
            results.append(store.claim_held(uid, op)[0])

        threads = [threading.Thread(target=attempt) for _ in range(4)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        assert sorted(results) == ["claimed", "in_progress", "in_progress", "in_progress"], (round_number, results)
        store.cancel_held(uid, op)


# --- 4. Confidentialité --------------------------------------------------------------------------------------------------
def test_message_text_n_est_jamais_ecrit_dans_les_journaux(owner, enforced, gemini, helpers, db, agent, monkeypatch, caplog):
    import tools

    caplog.set_level("DEBUG")
    op = make_held(owner, gemini, db)

    def crashing_chat(*a, **k):
        tools.REGISTRY["creer_pdf"].execute({"titre": "Note", "contenu": "Bonjour"}, user_id(db))
        raise SimulatedCrash()

    monkeypatch.setattr(agent, "chat", crashing_chat)
    with pytest.raises(SimulatedCrash):
        resume(owner, op)
    expire_lease(db)
    first = resume(owner, op)
    second = resume(owner, op)
    for r in (first, second):
        assert r.status_code == 409 and r.get_json()["message_text"] == SECRET  # rendu à l'utilisateur seulement
    assert SECRET not in caplog.text
    assert SECRET not in dump(db, "audit_log")


def test_aucun_journal_applicatif_ne_recoit_le_texte_dans_les_fonctions_de_reprise():
    import app

    names = {"text", "message_text", "kept_text", "payload", "resumed", "data", "claimed", "taken"}
    for fn in (app.privacy_held_resume, app.send_refused_response, app.uncertain_response, app.resume_response, app.lease_lost_response):
        tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name) and node.func.value.id == "log":
                used = {n.id for a in node.args + [k.value for k in node.keywords] for n in ast.walk(a) if isinstance(n, ast.Name)}
                assert not (used & names), (fn.__name__, used & names)


ALLOWED_KEYS = {"state", "provider", "missing", "private", "quota_reserved", "content_kept", "claim", "lease_until", "effects"}


def test_mode_prive_ne_garde_que_des_metadonnees_meme_pendant_la_reprise(owner, enforced, gemini, helpers, db, agent, monkeypatch):
    owner.post("/private", json={"on": True})
    op = interrupted(owner, gemini, SECRET)["operation_id"]
    assert set(held_state(db)) <= ALLOWED_KEYS
    grant(owner, provider="gemini", category="texte_libre", scope="message", operation_id=op)
    seen = {}

    def inspecting_chat(*a, **k):
        seen["state"] = held_state(db)
        seen["dump"] = dump(db, "held_messages")
        return "Bonjour", 0, []

    monkeypatch.setattr(agent, "chat", inspecting_chat)
    assert resume(owner, op, text=SECRET).status_code == 200
    assert set(seen["state"]) <= ALLOWED_KEYS and SECRET not in seen["dump"]  # le texte du client n'entre pas en base
    assert held_rows(db) == [] and SECRET not in dump(db, "held_messages")


def test_strict_ne_retient_rien_meme_si_une_autre_regle_mene_a_la_retenue(owner, enforced, gemini, db, agent, monkeypatch):
    import egress
    import privacy_store as store

    store.save_settings(user_id(db), level="strict")

    def refuse(*a, **k):
        raise agent.SendBlocked("x", egress.EgressRefused("grant_required", ["texte_libre"], "gemini"))

    monkeypatch.setattr(agent, "chat", refuse)
    r = say(owner, SECRET)
    assert r.status_code == 403 and r.get_json()["code"] == "privacy_blocked"
    assert held_rows(db) == [] and SECRET not in dump(db, "held_messages")
