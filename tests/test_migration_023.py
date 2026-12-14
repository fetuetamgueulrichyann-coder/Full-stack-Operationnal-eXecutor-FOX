"""Migration 023 (étiquettes du contexte du mode privé) : additive, lignes existantes inchangées, valeurs contrôlées."""
import shutil
import uuid

import psycopg2
import pytest

from conftest import DB_DIR, apply_init_scripts, drop_database, make_database


@pytest.fixture
def migrate():
    import migrate as module

    return module


@pytest.fixture
def before(tmp_path, migrate):
    name = "fox_test_023_" + uuid.uuid4().hex[:8]
    url = make_database(name)
    apply_init_scripts(url)
    old = tmp_path / "migrations"
    old.mkdir()
    for path in sorted((DB_DIR / "migrations").glob("*.sql")):
        if path.name < "023":
            shutil.copy(path, old / path.name)
    migrate.run(url, old)
    conn = psycopg2.connect(url)
    with conn, conn.cursor() as cur:
        cur.execute("INSERT INTO private_context (user_id, user_message, bot_reply) VALUES (7, 'bonjour', 'salut')")
    conn.close()
    yield url
    drop_database(name)


def sql(url, query, args=None):
    conn = psycopg2.connect(url)
    try:
        with conn, conn.cursor() as cur:
            cur.execute(query, args)
            return cur.fetchall() if cur.description else None
    finally:
        conn.close()


def test_023_ajoute_une_colonne_sans_toucher_aux_lignes_existantes(before, migrate):
    assert migrate.run(before, DB_DIR / "migrations") == ["023_contexte_prive_etiquettes.sql"]
    assert sql(before, "SELECT user_message, bot_reply, data_classes FROM private_context") == [("bonjour", "salut", None)]
    assert migrate.run(before, DB_DIR / "migrations") == []  # rejouable sans effet


def test_023_n_accepte_que_les_categories_connues(before, migrate):
    migrate.run(before, DB_DIR / "migrations")
    sql(before, "INSERT INTO private_context (user_id, user_message, bot_reply, data_classes) VALUES (7, 'a', 'b', ARRAY['metier'])")
    with pytest.raises(psycopg2.errors.CheckViolation):
        sql(before, "INSERT INTO private_context (user_id, user_message, bot_reply, data_classes) VALUES (7, 'a', 'b', ARRAY['inconnue'])")
