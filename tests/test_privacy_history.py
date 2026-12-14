"""Phase 1c, C3 : masquage de l'ancien historique envoyé aux fournisseurs (seulement quand l'application est active)."""
import pytest

from test_privacy_routes import owner, tester  # noqa: F401
from test_app_auth import app_client, client  # noqa: F401
from test_privacy_grants import enforced, gemini, grant, new_chat, user_id  # noqa: F401

OLD = "ANCIEN-MESSAGE-CONFIDENTIEL"
OLD_REPLY = "ANCIENNE-REPONSE-CONFIDENTIELLE"
FILE_NAME = "secret-devis-client.pdf"


@pytest.fixture
def env(agent, db, owner):
    import egress
    import history_gate
    import privacy
    import privacy_store

    uid = user_id(db)

    class Env:
        pass

    e = Env()
    e.agent, e.db, e.egress, e.gate, e.privacy, e.store = agent, db, egress, history_gate, privacy, privacy_store
    e.uid, e.chat = uid, new_chat(db, uid)
    return e


def exchange(env, classes, text=OLD, reply=OLD_REPLY, attachments=None):
    env.db.save_exchange(env.uid, text, reply, chat_id=env.chat, attachments=attachments, data_classes=classes)


def history(env, level="standard", consent=True, provider="gemini", op="op1", private=False):
    env.store.save_settings(env.uid, level=level)
    if consent:
        env.store.record_consent(env.uid, 1)
    token = env.egress.begin(env.uid, "owner", chat_id=env.chat, operation_id=op)
    box = env.privacy.begin()
    try:
        turns = env.agent.history_turns(env.uid, 10, env.chat, private=private, provider=provider)
        return turns, env.privacy.collect(), env.privacy.history_masked()
    finally:
        env.privacy.end(box)
        env.egress.end(token)


def flat(turns):
    return " ".join(t[0] + " " + t[1] for t in turns)


def test_observation_historique_inchange(env):
    exchange(env, ["metier"])
    exchange(env, None, text="legacy", reply="legacy-r")
    turns, (classes, _), masked = history(env)
    assert masked == 0 and OLD in flat(turns) and "legacy" in flat(turns)
    assert classes is None  # l'échange d'avant la confidentialité est inscrit comme « inconnu »


def test_application_active_masque_ce_qui_n_est_pas_couvert(env, enforced):
    exchange(env, ["metier"])
    turns, (classes, _), masked = history(env)
    assert masked == 1 and OLD not in flat(turns) and OLD_REPLY not in flat(turns)
    assert "metier" not in classes  # un échange masqué n'est pas inscrit


def test_texte_libre_standard_consenti_passe(env, enforced):
    exchange(env, ["texte_libre"])
    turns, _, masked = history(env)
    assert masked == 0 and OLD in flat(turns)


def test_sans_consentement_masque(env, enforced):
    exchange(env, ["texte_libre"])
    assert history(env, consent=False)[2] == 1


def test_strict_masque_tout(env, enforced):
    exchange(env, ["texte_libre"])
    exchange(env, [])
    turns, _, masked = history(env, level="strict")
    assert OLD not in flat(turns)
    assert masked >= 1


def test_ancien_historique_sans_etiquette_masque(env, enforced):
    exchange(env, None)
    turns, (classes, _), masked = history(env)
    assert masked == 1 and OLD not in flat(turns) and classes is not None  # masqué : rien d'inconnu n'est entré


def test_ancien_historique_sans_etiquette_demasque_seulement_par_toutes_les_categories(env, enforced):
    exchange(env, None)
    for cat in ("texte_libre", "personnel"):
        env.store.create_grant(env.uid, "gemini", cat, "conversation", chat_id=env.chat)
    assert history(env, level="protege")[2] == 1  # il manque « metier »
    env.store.create_grant(env.uid, "gemini", "metier", "conversation", chat_id=env.chat)
    turns, (classes, _), masked = history(env, level="protege")
    assert masked == 0 and OLD in flat(turns) and classes is None


def test_ancien_historique_sans_etiquette_avec_fichier_exige_le_fichier(env, enforced):
    fid = env.db.add_file(env.uid, "a.txt", "text/plain", "text", b"x", 10**6)
    exchange(env, None, attachments=[{"id": fid, "name": FILE_NAME}])
    for cat in ("texte_libre", "personnel", "metier"):
        env.store.create_grant(env.uid, "gemini", cat, "conversation", chat_id=env.chat)
    assert history(env, level="protege")[2] == 1
    env.store.create_grant(env.uid, "gemini", "fichier", "conversation", chat_id=env.chat, file_id=fid)
    assert history(env, level="protege")[2] == 0


def test_autorisation_de_conversation_demasque(env, enforced):
    exchange(env, ["metier"])
    env.store.create_grant(env.uid, "gemini", "metier", "conversation", chat_id=env.chat)
    turns, (classes, _), masked = history(env, level="protege")
    assert masked == 0 and OLD in flat(turns) and "metier" in classes


def test_autorisation_d_un_autre_fournisseur_ne_compte_pas(env, enforced):
    exchange(env, ["metier"])
    env.store.create_grant(env.uid, "groq", "metier", "conversation", chat_id=env.chat)
    assert history(env, level="protege", provider="gemini")[2] == 1
    assert history(env, level="protege", provider="groq")[2] == 0


def test_autorisation_de_message_liee_a_l_operation_et_non_consommee(env, enforced):
    exchange(env, ["metier"])
    env.store.create_grant(env.uid, "gemini", "metier", "message", operation_id="op1")
    assert history(env, level="protege", op="op1")[2] == 0
    assert history(env, level="protege", op="op1")[2] == 0  # lecture : rien n'est consommé
    assert history(env, level="protege", op="op2")[2] == 1


def test_fichier_exige_l_autorisation_de_chaque_fichier(env, enforced):
    ids = [env.db.add_file(env.uid, f"f{i}.txt", "text/plain", "text", b"contenu", 10**6) for i in range(2)]
    exchange(env, ["fichier"], attachments=[{"id": i, "name": FILE_NAME} for i in ids])
    env.store.create_grant(env.uid, "gemini", "fichier", "conversation", chat_id=env.chat, file_id=ids[0])
    turns, _, masked = history(env, level="protege")
    assert masked == 1 and FILE_NAME not in flat(turns)
    env.store.create_grant(env.uid, "gemini", "fichier", "conversation", chat_id=env.chat, file_id=ids[1])
    turns, _, masked = history(env, level="protege")
    assert masked == 0 and OLD in flat(turns)


def test_echange_masque_ne_relit_pas_ses_fichiers(env, enforced, monkeypatch):
    fid = env.db.add_file(env.uid, "a.txt", "text/plain", "text", b"x", 10**6)
    exchange(env, ["fichier"], attachments=[{"id": fid, "name": FILE_NAME}])
    monkeypatch.setattr(env.agent.db, "get_files", lambda *a, **k: pytest.fail("fichier relu"))
    turns, _, masked = history(env, level="protege")
    assert masked == 1 and FILE_NAME not in flat(turns)


def test_note_unique_pour_une_suite_masquee_sans_contenu(env, enforced):
    for _ in range(3):
        exchange(env, ["metier"], attachments=[{"id": "x", "name": FILE_NAME}])
    turns, _, masked = history(env, level="protege")
    assert masked == 3 and len(turns) == 1
    assert turns[0][0] == env.gate.PLACEHOLDER_USER and FILE_NAME not in flat(turns)


def test_ordre_conserve_autour_des_echanges_masques(env, enforced):
    exchange(env, ["texte_libre"], text="A", reply="a")
    exchange(env, ["metier"], text="B", reply="b")
    exchange(env, ["texte_libre"], text="C", reply="c")
    turns, _, masked = history(env)
    assert [t[0] for t in turns] == ["A", env.gate.PLACEHOLDER_USER, "C"] and masked == 1


def test_sans_contexte_tout_est_masque(env, enforced):
    exchange(env, ["texte_libre"])
    box = env.privacy.begin()
    try:
        turns = env.agent.history_turns(env.uid, 10, env.chat)
    finally:
        env.privacy.end(box)
    assert OLD not in flat(turns)


def test_kill_switch_masque_tout(env, enforced, monkeypatch):
    exchange(env, ["texte_libre"])
    monkeypatch.setenv("PRIVACY_BLOCK_ALL", "1")
    assert OLD not in flat(history(env)[0])


def test_mode_prive_masque_sous_application(env, enforced):
    env.db.save_private_exchange(env.uid, OLD, OLD_REPLY)
    turns, (classes, _), masked = history(env, private=True)
    assert OLD not in flat(turns) and masked == 1 and classes is not None


def test_load_history_reste_compatible(env):
    exchange(env, ["metier"], attachments=[{"id": "x", "name": "n.pdf"}])
    pairs = env.db.load_history(env.uid, 5, env.chat)
    triples = env.db.load_history(env.uid, 5, env.chat, with_files=True)
    assert pairs[0][0].startswith(OLD) and "n.pdf" in pairs[0][0] and pairs[0][1] == OLD_REPLY
    assert triples == [(OLD, OLD_REPLY, [{"id": "x", "name": "n.pdf"}])]


def test_groq_et_gemini_passent_par_le_masquage(env, enforced):
    exchange(env, ["metier"])
    token = env.egress.begin(env.uid, "owner", chat_id=env.chat, operation_id="o")
    try:
        env.store.save_settings(env.uid, level="protege")
        assert OLD not in str(env.agent.groq_history(env.uid, env.chat))
        assert OLD not in str(env.agent.build_contents(env.uid, "salut", env.chat))
        assert OLD not in str(env.agent.useful_history(env.uid, 10, env.chat))
    finally:
        env.egress.end(token)


def test_reponse_message_indique_history_masked(owner, db, enforced, gemini, helpers):
    uid = user_id(db)
    chat = new_chat(db, uid)
    db.save_exchange(uid, OLD, OLD_REPLY, chat_id=chat, data_classes=["metier"])
    assert grant(owner, provider="gemini", category="texte_libre", scope="conversation", chat_id=chat).status_code == 201
    gemini.append(helpers.response("Ok."))
    r = owner.post("/message", json={"text": "salut", "chat_id": chat})
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["history_masked"] == 1


# --- Ce qui part réellement vers les fournisseurs (au niveau de l'appel transport) ---------------------------
OK_TEXT, OK_REPLY = "ECHANGE-AUTORISE-VISIBLE", "REPONSE-AUTORISEE-VISIBLE"


class FakeGroqResponse:
    def raise_for_status(self):
        pass

    def json(self):
        return {"choices": [{"message": {"role": "assistant", "content": "ok"}}], "usage": {"total_tokens": 1}}


def seed_mixed(env):
    """Un échange autorisé, puis un échange métier masqué, puis un échange avec un fichier non autorisé."""
    fid = env.db.add_file(env.uid, "a.txt", "text/plain", "text", b"CONTENU-DU-FICHIER-NON-AUTORISE", 10**6)
    exchange(env, ["texte_libre"], text=OK_TEXT, reply=OK_REPLY)
    exchange(env, ["metier"])
    exchange(env, ["fichier"], text="AVEC-FICHIER", reply="r-fichier", attachments=[{"id": fid, "name": FILE_NAME}])
    env.store.create_grant(env.uid, "gemini", "texte_libre", "conversation", chat_id=env.chat)
    env.store.create_grant(env.uid, "groq", "texte_libre", "conversation", chat_id=env.chat)
    env.store.save_settings(env.uid, level="protege")


def run_chat(env, role):
    token = env.egress.begin(env.uid, role, chat_id=env.chat, operation_id="wire")
    box = env.privacy.begin()
    try:
        return env.agent.chat(env.uid, "nouvelle question", role, env.chat)
    finally:
        env.privacy.end(box)
        env.egress.end(token)


def assert_clean(wire):
    for forbidden in (OLD, OLD_REPLY, FILE_NAME, "AVEC-FICHIER", "r-fichier", "CONTENU-DU-FICHIER-NON-AUTORISE"):
        assert forbidden not in wire, forbidden
    assert OK_TEXT in wire and OK_REPLY in wire  # témoin : l'échange autorisé, lui, part bien
    assert wire.count(PLACEHOLDER) >= 1


PLACEHOLDER = "Échanges plus anciens masqués"


def test_gemini_ne_recoit_ni_echange_masque_ni_fichier_non_autorise(env, enforced, helpers, monkeypatch):
    env.store.record_consent(env.uid, 1)
    seed_mixed(env)
    sent = []
    monkeypatch.setattr(env.agent.transport.client.models, "generate_content",
                        lambda model, contents, config: sent.append(str(contents)) or helpers.response("ok"))
    run_chat(env, "owner")
    assert sent
    for wire in sent:
        assert_clean(wire)


def test_groq_ne_recoit_ni_echange_masque_ni_fichier_non_autorise(env, enforced, monkeypatch):
    import json
    env.store.record_consent(env.uid, 1)
    seed_mixed(env)
    sent = []
    monkeypatch.setattr(env.agent, "GROQ_API_KEY", "cle-de-test")
    monkeypatch.setattr(env.agent.transport.httpx, "post",
                        lambda url, headers=None, json=None, timeout=None: sent.append(__import__("json").dumps(json, ensure_ascii=False)) or FakeGroqResponse())
    run_chat(env, "tester")
    assert sent
    for wire in sent:
        assert_clean(wire)


def test_groq_sans_autorisation_n_envoie_aucun_historique(env, enforced, monkeypatch):
    env.store.record_consent(env.uid, 1)
    seed_mixed(env)
    with env.db.cursor() as cur:
        cur.execute("UPDATE data_grants SET revoked_at = now()")
    sent = []
    monkeypatch.setattr(env.agent, "GROQ_API_KEY", "cle-de-test")
    monkeypatch.setattr(env.agent.transport.httpx, "post",
                        lambda url, headers=None, json=None, timeout=None: sent.append(__import__("json").dumps(json, ensure_ascii=False)) or FakeGroqResponse())
    try:
        run_chat(env, "tester")
    except env.agent.SendBlocked:
        pass  # la question elle-même est refusée faute d'autorisation : encore mieux
    for wire in sent:
        for forbidden in (OLD, OK_TEXT, OK_REPLY, FILE_NAME):
            assert forbidden not in wire


# --- Régression : aucun fichier sensible sans autorisation explicite, quelle que soit l'étiquette ---------------
def all_category_grants(env):
    for cat in ("texte_libre", "personnel", "metier"):
        env.store.create_grant(env.uid, "gemini", cat, "conversation", chat_id=env.chat)


@pytest.mark.parametrize("classes", [None, ["texte_libre"], ["fichier"], []])
def test_fichier_joint_jamais_transmis_sans_son_autorisation(env, enforced, classes):
    fid = env.db.add_file(env.uid, "a.txt", "text/plain", "text", b"SENSIBLE", 10**6)
    exchange(env, classes, attachments=[{"id": fid, "name": FILE_NAME}])
    all_category_grants(env)
    turns, _, masked = history(env, level="protege")
    assert masked == 1 and FILE_NAME not in flat(turns) and OLD not in flat(turns)
    env.store.create_grant(env.uid, "gemini", "fichier", "conversation", chat_id=env.chat, file_id=fid)
    assert history(env, level="protege")[2] == 0


@pytest.mark.parametrize("attachments", [[{"name": FILE_NAME}], ["n.pdf"], [{"id": "", "name": FILE_NAME}]])
def test_fichier_joint_sans_identifiant_valide_est_masque(env, enforced, attachments):
    exchange(env, ["texte_libre"], attachments=attachments)
    all_category_grants(env)
    turns, _, masked = history(env, level="protege")
    assert masked == 1 and FILE_NAME not in flat(turns)


def test_autorisation_d_un_autre_fichier_ne_couvre_pas(env, enforced):
    a = env.db.add_file(env.uid, "a.txt", "text/plain", "text", b"A", 10**6)
    b = env.db.add_file(env.uid, "b.txt", "text/plain", "text", b"B", 10**6)
    exchange(env, None, attachments=[{"id": a, "name": FILE_NAME}])
    all_category_grants(env)
    env.store.create_grant(env.uid, "gemini", "fichier", "conversation", chat_id=env.chat, file_id=b)
    assert history(env, level="protege")[2] == 1


def test_privacy_history_included_fichiers_sans_etiquette_fichier():
    import privacy
    cov = {"texte_libre", "personnel", "metier"}
    assert not privacy.history_included("protege", ["texte_libre"], cov, file_ids=["f"], granted_files=[])
    assert privacy.history_included("protege", ["texte_libre"], cov, file_ids=["f"], granted_files=["f"])
    assert not privacy.history_included("protege", None, cov, file_ids=["f"], granted_files=["g"])
    assert not privacy.history_included("strict", None, cov, file_ids=["f"], granted_files=["f"])
    assert privacy.history_included("protege", None, cov)  # étiquette inconnue, aucun fichier : comme avant


# --- Mode privé : la mémoire courte garde ses étiquettes (migration 023) ---------------------------------------------
def private_exchange(env, classes, text=OLD, reply=OLD_REPLY):
    env.db.save_private_exchange(env.uid, text, reply, classes)


def test_mode_prive_garde_sa_memoire_courte_quand_les_categories_sont_couvertes(env, enforced):
    private_exchange(env, ["texte_libre"])
    turns, (classes, _), masked = history(env, level="standard", private=True)  # Standard + consentement
    assert masked == 0 and OLD in flat(turns) and "texte_libre" in classes


def test_mode_prive_meme_masquage_que_le_reste(env, enforced):
    private_exchange(env, ["metier"])
    assert history(env, level="standard", private=True)[2] == 1  # métier : autorisation nécessaire
    assert history(env, level="protege", private=True)[2] == 1
    env.store.create_grant(env.uid, "gemini", "metier", "message", operation_id="op1")
    turns, _, masked = history(env, level="protege", private=True, op="op1")
    assert masked == 0 and OLD in flat(turns)  # l'autorisation du message courant couvre sa mémoire courte
    assert history(env, level="protege", private=True, op="op2")[2] == 1


def test_mode_prive_strict_et_sans_etiquette_restent_masques(env, enforced):
    private_exchange(env, ["texte_libre"])
    assert history(env, level="strict", private=True)[2] == 1
    env.db.save_private_exchange(env.uid, "LEGACY-PRIVE", "LEGACY-REPONSE")  # sans étiquette (avant la migration 023)
    turns, _, masked = history(env, level="standard", private=True)
    assert "LEGACY-PRIVE" not in flat(turns) and masked == 1


def test_mode_prive_rien_n_est_garde_en_base_hors_du_contexte_temporaire(env, enforced):
    private_exchange(env, ["texte_libre"])
    with env.db.cursor() as cur:
        cur.execute("SELECT count(*) FROM conversations")
        assert cur.fetchone()[0] == 0
