import importlib.util
from pathlib import Path
import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations


def test_upgrade_preserves_legacy_and_database_enforces_unique_and_rollback_protects(tmp_path):
    path=Path(__file__).parents[1]/'alembic/versions/20261118_0045_hook_installations.py'
    spec=importlib.util.spec_from_file_location('rdv_migration',path);migration=importlib.util.module_from_spec(spec);spec.loader.exec_module(migration)
    engine=sa.create_engine('sqlite:///'+str(tmp_path/'migration.db'))
    with engine.begin() as conn:
        conn.execute(sa.text('CREATE TABLE workers (id TEXT PRIMARY KEY, legacy TEXT)'))
        conn.execute(sa.text("INSERT INTO workers VALUES ('old','original-data')"))
        migration.op=Operations(MigrationContext.configure(conn))
        migration.upgrade()
        assert conn.execute(sa.text('SELECT legacy FROM workers')).scalar()=='original-data'
        migration.downgrade();migration.upgrade()
        insert=sa.text("INSERT INTO hook_installations (id,application_id,proof_hash,rdv,created_at) VALUES (:id,:app,:hash,:rdv,CURRENT_TIMESTAMP)")
        row={'id':'one','app':'app-a','hash':'a'*64,'rdv':'12345678'}
        conn.execute(insert,row)
        for patch in ({'id':'two','app':'app-b'},{'id':'two','rdv':'12345679'}):
            with pytest.raises(sa.exc.IntegrityError):
                with conn.begin_nested():conn.execute(insert,{**row,**patch})
        with pytest.raises(RuntimeError,match='Preserve'):migration.downgrade()
        assert conn.execute(sa.text('SELECT rdv FROM hook_installations')).scalar()=='12345678'
    engine.dispose()


def test_pending_reset_alone_prevents_destructive_downgrade(tmp_path):
    path=Path(__file__).parents[1]/'alembic/versions/20261118_0045_hook_installations.py'
    spec=importlib.util.spec_from_file_location('rdv_migration',path)
    migration=importlib.util.module_from_spec(spec);spec.loader.exec_module(migration)
    engine=sa.create_engine('sqlite:///'+str(tmp_path/'reset-migration.db'))
    with engine.begin() as conn:
        conn.execute(sa.text('CREATE TABLE workers (id TEXT PRIMARY KEY)'))
        conn.execute(sa.text("INSERT INTO workers VALUES ('original')"))
        migration.op=Operations(MigrationContext.configure(conn));migration.upgrade()
        conn.execute(sa.text("INSERT INTO hook_rdv_resets (worker_id,token_hash,client_instance_id,application_id,created_at) VALUES ('original','synthetic-hash','synthetic-instance','synthetic-application',CURRENT_TIMESTAMP)"))
        with pytest.raises(RuntimeError,match='pending reset'):
            migration.downgrade()
        assert conn.execute(sa.text('SELECT COUNT(*) FROM hook_rdv_resets')).scalar()==1
    engine.dispose()
