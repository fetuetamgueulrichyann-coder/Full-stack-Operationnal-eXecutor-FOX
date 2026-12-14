"""Nettoyage du contexte privé : transaction indépendante, minuteur, essai après échec, démarrage, deux processus."""
import inspect
import logging
import threading

import pytest

from test_app_chats import HEADERS, OWNER_TELEGRAM, client, owner, say, seen  # noqa: F401

SECRET = "SECRET-PRIVE-à-ne-jamais-journaliser"


@pytest.fixture(autouse=True)
def fresh_timer(db):
    import private_purge

    private_purge.reset()
    yield private_purge
    private_purge.reset()


def rows(db):
    with db.cursor() as cur:
        cur.execute("SELECT user_message, data_classes FROM private_context ORDER BY id")
        return cur.fetchall()


def age(db, message, minutes):
    with db.cursor() as cur:
        cur.execute(
            "UPDATE private_context SET created_at = now() - make_interval(mins => %s) WHERE user_message = %s",
            (minutes, message),
        )


# --- 1. La ligne entière part, étiquettes comprises -------------------------------------------------------------------
def test_la_purge_supprime_la_ligne_et_ses_etiquettes(db):
    db.save_private_exchange(1, "vieux", "x", data_classes=["metier", "personnel"])
    db.save_private_exchange(1, "neuf", "y", data_classes=["metier"])
    age(db, "vieux", 31)
    assert db.purge_private_context() == 1
    assert rows(db) == [("neuf", ["metier"])]
    with db.cursor() as cur:  # plus aucune trace des étiquettes de l'échange supprimé
        cur.execute("SELECT count(*) FROM private_context WHERE 'personnel' = ANY(data_classes)")
        assert cur.fetchone()[0] == 0


# --- 4. Jamais de suppression prématurée -------------------------------------------------------------------------------
def test_un_echange_encore_dans_ses_30_minutes_n_est_jamais_supprime(db):
    for minutes, name in ((0, "maintenant"), (10, "dix"), (29, "vingt-neuf")):
        db.save_private_exchange(1, name, "r", data_classes=["metier"])
        age(db, name, minutes)
    db.save_private_exchange(1, "expire", "r")
    age(db, "expire", 31)
    assert db.purge_private_context() == 1
    assert sorted(r[0] for r in rows(db)) == ["dix", "maintenant", "vingt-neuf"]
    # et tout ce qui reste est exactement ce que la lecture rend encore
    assert sorted(m for m, _, _ in db.load_private_rows(1, 10)) == sorted(r[0] for r in rows(db))


def test_la_purge_et_la_lecture_utilisent_le_meme_seuil(db, monkeypatch):
    monkeypatch.setattr(db, "PRIVATE_CONTEXT_MINUTES", 5)
    db.save_private_exchange(1, "a", "r")
    db.save_private_exchange(1, "b", "r")
    age(db, "a", 6)
    age(db, "b", 4)
    assert [m for m, _, _ in db.load_private_rows(1, 10)] == ["b"]
    assert db.purge_private_context() == 1 and [r[0] for r in rows(db)] == ["b"]


# --- 5a. Indépendance vis-à-vis de la purge des conversations ----------------------------------------------------------
def test_la_purge_des_conversations_ne_touche_plus_au_contexte_prive(db):
    db.save_private_exchange(1, "vieux", "x")
    age(db, "vieux", 120)
    db.purge_history(0, 0)
    assert [r[0] for r in rows(db)] == ["vieux"]  # seule purge_private_context s'en charge


def test_la_purge_privee_survit_a_l_echec_de_la_purge_des_conversations(db, monkeypatch, client, app_module):
    db.save_private_exchange(1, "vieux", "x")
    age(db, "vieux", 120)

    def boom(*a, **k):
        raise RuntimeError("conversations indisponibles")

    monkeypatch.setattr(db, "purge_history", boom)
    monkeypatch.setattr(app_module, "_last_purge", 0.0)
    monkeypatch.setattr(app_module, "_purge_retry_at", 0.0)
    assert say(client, "bonjour").status_code == 200  # la purge des conversations échoue, le message passe
    assert rows(db) == []  # et le contexte privé expiré a bien été supprimé


def test_l_echec_de_la_purge_privee_ne_bloque_pas_la_purge_des_conversations(db, monkeypatch, client, app_module):
    calls = []
    real = db.purge_history
    monkeypatch.setattr(db, "purge_history", lambda: calls.append(1) or real())
    monkeypatch.setattr(db, "purge_private_context", lambda: (_ for _ in ()).throw(RuntimeError("x")))
    monkeypatch.setattr(app_module, "_last_purge", 0.0)
    monkeypatch.setattr(app_module, "_purge_retry_at", 0.0)
    assert say(client, "bonjour").status_code == 200
    assert calls == [1]


# --- 5b. Purge sans message entrant : démarrage, service d'arrière-plan -------------------------------------------------
def test_le_service_d_arriere_plan_purge_sans_aucun_message(db, monkeypatch):
    import push_worker

    db.save_private_exchange(1, "vieux", "x", data_classes=["metier"])
    age(db, "vieux", 45)

    class Stop(Exception):
        pass

    def stop(_):
        raise Stop

    monkeypatch.setattr(push_worker.time, "sleep", stop)
    with pytest.raises(Stop):
        push_worker.main()  # un tour de boucle, sans requête HTTP, sans message
    assert rows(db) == []


def test_le_service_d_arriere_plan_appelle_la_purge_privee_a_chaque_tour(db):
    import push_worker

    assert "private_purge.run_if_due()" in inspect.getsource(push_worker.main)


def test_la_purge_au_demarrage_du_conteneur(db):
    import bootstrap

    db.save_private_exchange(1, "vieux", "x")
    db.save_private_exchange(1, "neuf", "y")
    age(db, "vieux", 31)
    bootstrap.purge_private_at_startup()
    assert [r[0] for r in rows(db)] == ["neuf"]
    # le démarrage est exécuté même si ALLOWED_USER_ID est absent (main() retourne tôt)
    assert "purge_private_at_startup()" in inspect.getsource(bootstrap).split('if __name__ == "__main__":')[1]


def test_un_echec_au_demarrage_ne_bloque_pas_le_conteneur(db, monkeypatch, caplog):
    import bootstrap

    monkeypatch.setattr(db, "purge_private_context", lambda: (_ for _ in ()).throw(RuntimeError(SECRET)))
    with caplog.at_level(logging.WARNING):
        bootstrap.purge_private_at_startup()  # ne lève pas


# --- 3 et 5c. Minuteur : n'avance qu'après un succès, nouvel essai après un échec --------------------------------------
def test_le_minuteur_n_avance_qu_apres_un_succes(fresh_timer, db, monkeypatch):
    pp = fresh_timer
    calls = []
    monkeypatch.setattr(db, "purge_private_context", lambda: calls.append(1) or 0)
    assert pp.run_if_due(now=1000.0) == 0  # premier appel : fait (démarrage)
    assert pp.run_if_due(now=1000.0 + pp.INTERVAL_SECONDS - 1) is None  # pas encore l'heure
    assert pp.run_if_due(now=1000.0 + pp.INTERVAL_SECONDS) == 0
    assert len(calls) == 2


def test_apres_un_echec_nouvel_essai_rapide_puis_cadence_normale(fresh_timer, db, monkeypatch):
    pp = fresh_timer
    state = {"fail": True, "calls": 0}

    def flaky():
        state["calls"] += 1
        if state["fail"]:
            raise RuntimeError("base occupée")
        return 2

    monkeypatch.setattr(db, "purge_private_context", flaky)
    assert pp.run_if_due(now=100.0) is None  # échec
    assert pp.run_if_due(now=100.0 + pp.RETRY_SECONDS - 1) is None  # on n'insiste pas à chaque message
    assert state["calls"] == 1
    state["fail"] = False
    assert pp.run_if_due(now=100.0 + pp.RETRY_SECONDS) == 2  # nouvel essai bien avant 5 minutes, réussi
    assert pp.run_if_due(now=100.0 + pp.RETRY_SECONDS + 1) is None  # puis cadence normale
    assert state["calls"] == 2


def test_un_echec_ne_decale_pas_le_prochain_essai_de_5_minutes(fresh_timer, db, monkeypatch):
    pp = fresh_timer
    monkeypatch.setattr(db, "purge_private_context", lambda: 0)
    pp.run_if_due(now=0.0)  # succès à t=0
    monkeypatch.setattr(db, "purge_private_context", lambda: (_ for _ in ()).throw(RuntimeError("x")))
    assert pp.run_if_due(now=pp.INTERVAL_SECONDS) is None  # échoue à l'échéance
    monkeypatch.setattr(db, "purge_private_context", lambda: 1)
    assert pp.run_if_due(now=pp.INTERVAL_SECONDS + pp.RETRY_SECONDS) == 1  # réessayé 30 s après, pas 5 minutes


def test_la_purge_de_l_app_reessaie_apres_un_echec(db, monkeypatch, client, app_module):
    state = {"fail": True, "calls": 0}
    real = db.purge_history

    def flaky():
        state["calls"] += 1
        if state["fail"]:
            raise RuntimeError("base occupée")
        return real()

    monkeypatch.setattr(db, "purge_history", flaky)
    monkeypatch.setattr(app_module, "_last_purge", 0.0)
    monkeypatch.setattr(app_module, "_purge_retry_at", 0.0)
    assert say(client, "un").status_code == 200
    assert app_module._last_purge == 0.0  # pas marqué comme réussi
    assert say(client, "deux").status_code == 200
    assert state["calls"] == 1  # délai de reprise : pas de martèlement
    state["fail"] = False
    monkeypatch.setattr(app_module, "_purge_retry_at", 0.0)
    assert say(client, "trois").status_code == 200
    assert state["calls"] == 2 and app_module._last_purge > 0.0


# --- 4 (journal). Jamais de contenu privé dans les logs ---------------------------------------------------------------
def test_l_echec_est_journalise_sans_contenu_prive(fresh_timer, db, monkeypatch, caplog):
    db.save_private_exchange(1, SECRET, SECRET)

    def boom():
        raise RuntimeError(f"valeur en échec : {SECRET}")

    monkeypatch.setattr(db, "purge_private_context", boom)
    with caplog.at_level(logging.INFO):
        assert fresh_timer.run_if_due(now=5.0) is None
    texte = caplog.text
    assert "ECHEC du nettoyage du contexte privé" in texte and "RuntimeError" in texte
    assert SECRET not in texte and "valeur en échec" not in texte
    assert all(r.exc_info is None for r in caplog.records)  # pas de trace d'appel qui citerait la valeur


def test_le_succes_est_journalise_sans_contenu(fresh_timer, db, caplog):
    db.save_private_exchange(1, SECRET, SECRET)
    age(db, SECRET, 40)
    with caplog.at_level(logging.INFO):
        assert fresh_timer.run_if_due(now=5.0) == 1
    assert "1 échange(s)" in caplog.text and SECRET not in caplog.text


# --- 2. Deux processus (gunicorn -w 2) : concurrence, une seule boucle de fond -----------------------------------------
def test_deux_processus_purgent_en_meme_temps_sans_erreur_ni_doublon(db):
    for i in range(60):
        db.save_private_exchange(1, f"vieux{i}", "x", data_classes=["metier"])
    db.save_private_exchange(1, "neuf", "y")
    with db.cursor() as cur:
        cur.execute("UPDATE private_context SET created_at = now() - interval '2 hours' WHERE user_message LIKE 'vieux%'")
    results, errors = [], []
    barrier = threading.Barrier(2)

    def worker():
        try:
            barrier.wait()
            results.append(db.purge_private_context())
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == [] and sum(results) == 60  # chaque ligne supprimée exactement une fois
    assert [r[0] for r in rows(db)] == ["neuf"]


def test_aucune_boucle_de_fond_n_est_creee_par_le_nettoyage():
    import private_purge

    source = inspect.getsource(private_purge)
    assert "Timer" not in source and "while True" not in source and "fork" not in source
    assert source.count("threading.Thread(") == 1  # le seul fil : le lancement ponctuel depuis /health, un à la fois


def test_le_nettoyage_n_est_appele_que_par_trois_points_connus():
    from conftest import ORCHESTRATOR_DIR  # /srv dans le conteneur de tests, orchestrator/ en local

    root = ORCHESTRATOR_DIR
    callers = sorted(
        p.name for p in root.glob("*.py") if p.name != "private_purge.py" and "private_purge.run_if_due" in p.read_text(encoding="utf-8")
    )
    assert callers == ["app.py", "bootstrap.py", "push_worker.py"]


# =====================================================================================================================
# GET /health : battement de cœur du nettoyage, sans jamais dépendre de lui
# =====================================================================================================================
import socket
import time


def wait_idle(pp, timeout=5.0):
    """Attend la fin du fil de purge lancé par /health."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pp._running.acquire(blocking=False):
            pp._running.release()
            return True
        time.sleep(0.01)
    return False


def test_health_purge_les_echanges_expires_sans_aucun_message(client, db, fresh_timer):
    db.save_private_exchange(1, "vieux", "x", data_classes=["metier"])
    db.save_private_exchange(1, "neuf", "y")
    age(db, "vieux", 31)
    r = client.get("/health")
    assert r.status_code == 200 and r.get_json() == {"status": "ok"}
    assert wait_idle(fresh_timer)
    assert [r[0] for r in rows(db)] == ["neuf"]  # purgé, sans message ni push_worker


def test_health_respecte_la_cadence_de_5_minutes(client, db, fresh_timer, monkeypatch):
    calls = []
    monkeypatch.setattr(db, "purge_private_context", lambda: calls.append(1) or 0)
    for _ in range(30):  # 30 appels du healthcheck = 5 minutes de battements
        assert client.get("/health").status_code == 200
        assert wait_idle(fresh_timer)
    assert calls == [1]  # un seul passage tant que l'échéance n'est pas atteinte
    fresh_timer._last_ok -= fresh_timer.INTERVAL_SECONDS
    client.get("/health")
    assert wait_idle(fresh_timer) and calls == [1, 1]


def test_health_ne_purge_pas_avant_l_echeance_et_ne_touche_pas_aux_echanges_recents(client, db, fresh_timer):
    db.save_private_exchange(1, "recent", "x")
    age(db, "recent", 29)
    client.get("/health")
    assert wait_idle(fresh_timer)
    assert [r[0] for r in rows(db)] == ["recent"]


def test_health_reste_200_ok_meme_si_la_purge_echoue(client, db, fresh_timer, monkeypatch, caplog):
    monkeypatch.setattr(db, "purge_private_context", lambda: (_ for _ in ()).throw(RuntimeError(SECRET)))
    with caplog.at_level(logging.INFO):
        r = client.get("/health")
        assert wait_idle(fresh_timer)
    assert r.status_code == 200 and r.get_json() == {"status": "ok"}
    assert "ECHEC du nettoyage du contexte privé" in caplog.text and SECRET not in caplog.text
    assert client.get("/health").status_code == 200  # et pendant le délai de reprise aussi


def test_health_reste_200_ok_meme_si_le_lancement_du_fil_echoue(client, db, fresh_timer, monkeypatch):
    import private_purge

    monkeypatch.setattr(private_purge.threading, "Thread", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("plus de fil")))
    r = client.get("/health")
    assert r.status_code == 200 and r.get_json() == {"status": "ok"}
    assert fresh_timer._running.acquire(blocking=False)  # le verrou a été rendu
    fresh_timer._running.release()


def test_health_repond_aussitot_meme_si_la_purge_est_bloquee(client, db, fresh_timer, monkeypatch):
    gate = threading.Event()
    monkeypatch.setattr(db, "purge_private_context", lambda: gate.wait(10) and 0)
    start = time.monotonic()
    r = client.get("/health")
    elapsed = time.monotonic() - start
    assert r.status_code == 200 and r.get_json() == {"status": "ok"}
    assert elapsed < 0.5  # très en dessous des 3 s du healthcheck, quelle que soit la durée de la purge
    gate.set()
    assert wait_idle(fresh_timer)


def test_des_appels_simultanes_a_health_ne_lancent_qu_un_seul_fil(client, db, fresh_timer, monkeypatch):
    started, gate = [], threading.Event()

    def slow():
        started.append(1)
        gate.wait(10)
        return 0

    monkeypatch.setattr(db, "purge_private_context", slow)
    before = {t.name for t in threading.enumerate()}
    launched = [fresh_timer.run_in_background_if_due() for _ in range(50)]
    time.sleep(0.2)
    assert launched.count(True) == 1 and started == [1]  # un seul fil, malgré 50 appels
    assert sum(1 for t in threading.enumerate() if t.name == "private-purge") == 1
    gate.set()
    assert wait_idle(fresh_timer)
    assert sum(1 for t in threading.enumerate() if t.name == "private-purge") == 0  # le fil se termine, rien ne s'accumule
    assert before is not None


def test_health_n_attend_pas_une_purge_deja_en_cours_dans_un_autre_appel(client, db, fresh_timer, monkeypatch):
    gate = threading.Event()
    monkeypatch.setattr(db, "purge_private_context", lambda: gate.wait(10) and 0)
    client.get("/health")  # lance le fil, qui reste bloqué
    start = time.monotonic()
    for _ in range(20):
        assert client.get("/health").status_code == 200
    assert time.monotonic() - start < 1.0
    gate.set()
    assert wait_idle(fresh_timer)


def test_deux_processus_simules_n_entrent_pas_en_conflit_sur_la_base(client, db, fresh_timer):
    """Deux « workers » (deux minuteurs indépendants) appelés en même temps : aucune erreur, chaque ligne supprimée une fois."""
    for i in range(40):
        db.save_private_exchange(1, f"vieux{i}", "x", data_classes=["metier"])
    with db.cursor() as cur:
        cur.execute("UPDATE private_context SET created_at = now() - interval '2 hours'")
    out, barrier = [], threading.Barrier(2)

    def worker():
        barrier.wait()
        out.append(db.purge_private_context())

    ts = [threading.Thread(target=worker) for _ in range(2)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sum(out) == 40 and rows(db) == []


# --- 3 et 6. Délais : connexion, verrou, requête ----------------------------------------------------------------------
def bounded(fn, limit=6.0):
    """Exécute fn dans un fil ; échoue proprement (au lieu de bloquer la suite) s'il dépasse `limit` secondes."""
    out = {}

    def run():
        try:
            out["value"] = fn()
        except Exception as exc:  # noqa: BLE001
            out["error"] = exc

    t = threading.Thread(target=run, daemon=True)
    start = time.monotonic()
    t.start()
    t.join(limit)
    assert not t.is_alive(), f"toujours bloqué après {limit} s"
    return out, time.monotonic() - start


def test_la_connexion_de_purge_est_bornee_a_2_secondes(db, monkeypatch):
    seen = {}
    import psycopg2

    real = psycopg2.connect

    def spy(dsn, **kw):
        seen.update(kw)
        return real(dsn, **kw)

    monkeypatch.setattr(db.psycopg2, "connect", spy)
    db.purge_private_context()
    assert seen["connect_timeout"] <= 2 and seen["tcp_user_timeout"] <= 2000
    assert "statement_timeout=2000" in seen["options"] and "lock_timeout=2000" in seen["options"]


def test_la_requete_de_purge_a_reellement_un_statement_timeout_de_2s(db, monkeypatch):
    import psycopg2

    real = psycopg2.connect
    shown = []

    def spy(dsn, **kw):
        conn = real(dsn, **kw)
        with conn.cursor() as cur:
            cur.execute("SHOW statement_timeout")
            shown.append(cur.fetchone()[0])
            cur.execute("SHOW lock_timeout")
            shown.append(cur.fetchone()[0])
        conn.rollback()
        return conn

    monkeypatch.setattr(db.psycopg2, "connect", spy)
    db.purge_private_context()
    assert shown == ["2s", "2s"]


def test_une_ligne_verrouillee_ne_bloque_pas_la_purge_plus_de_2_secondes(db, fresh_timer):
    db.save_private_exchange(1, "vieux", "x")
    age(db, "vieux", 60)
    import psycopg2

    holder = psycopg2.connect(__import__("os").environ["DATABASE_URL"])
    try:
        with holder.cursor() as cur:
            cur.execute("SELECT 1 FROM private_context WHERE user_message = 'vieux' FOR UPDATE")  # verrou tenu
        out, elapsed = bounded(lambda: fresh_timer.run_if_due(now=1.0))
        assert out["value"] is None  # échec journalisé, pas de blocage
        assert elapsed < 3.5
    finally:
        holder.rollback()
        holder.close()
    assert fresh_timer.run_if_due(now=100.0) == 1  # verrou levé : la ligne part au nouvel essai


def test_un_serveur_qui_ne_repond_pas_ne_bloque_pas_la_connexion_au_dela_du_delai(db, monkeypatch):
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)  # accepte la connexion TCP mais ne parle jamais (PostgreSQL « figé »)
    port = srv.getsockname()[1]
    monkeypatch.setenv("DATABASE_URL", f"postgresql://fox@127.0.0.1:{port}/rien")
    try:
        out, elapsed = bounded(db.purge_private_context)
        assert "error" in out and elapsed < 3.5
    finally:
        srv.close()


def test_un_serveur_injoignable_donne_un_echec_journalise_sans_contenu(db, fresh_timer, monkeypatch, caplog):
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    port = srv.getsockname()[1]
    srv.close()  # plus rien n'écoute : connexion refusée
    monkeypatch.setenv("DATABASE_URL", f"postgresql://fox:{SECRET}@127.0.0.1:{port}/rien")
    with caplog.at_level(logging.INFO):
        assert fresh_timer.run_if_due(now=1.0) is None
    assert "ECHEC du nettoyage" in caplog.text and SECRET not in caplog.text  # ni mot de passe ni contenu


def test_health_est_appele_par_le_code_de_la_route(app_module):
    assert "private_purge.run_in_background_if_due()" in inspect.getsource(app_module.health)


def test_health_reste_200_ok_meme_si_le_declencheur_leve_une_erreur_inattendue(client, monkeypatch):
    import private_purge

    monkeypatch.setattr(private_purge, "run_in_background_if_due", lambda: (_ for _ in ()).throw(RuntimeError(SECRET)))
    r = client.get("/health")
    assert r.status_code == 200 and r.get_json() == {"status": "ok"}


def test_le_service_push_worker_recoit_les_memes_durees_que_l_orchestrateur():
    """Sans cela, une durée personnalisée (PRIVATE_CONTEXT_MINUTES=60) serait purgée à 30 minutes par le service."""
    import pathlib
    import re

    from conftest import ORCHESTRATOR_DIR

    root = ORCHESTRATOR_DIR.parent
    compose, example = root / "docker-compose.yml", root / ".env.example"
    if not compose.exists() or not example.exists():
        pytest.skip("docker-compose.yml non monté dans cet environnement")
    text = compose.read_text(encoding="utf-8")
    services = re.split(r"^  (?=[a-z_]+:\n)", text, flags=re.M)
    block = {re.match(r"([a-z_]+):", sv).group(1): sv for sv in services if re.match(r"([a-z_]+):", sv)}
    for service in ("orchestrator", "push_worker"):
        for key, default in (("PRIVATE_CONTEXT_MINUTES", "30"), ("PRIVATE_PURGE_SECONDS", "300")):
            assert f"{key}: ${{{key}:-{default}}}" in block[service], (service, key)
    assert re.search(r"^PRIVATE_PURGE_SECONDS=300$", example.read_text(encoding="utf-8"), re.M)
