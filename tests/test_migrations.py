from alembic.config import Config
from alembic.script import ScriptDirectory


def test_alembic_history_has_single_expected_head():
    script = ScriptDirectory.from_config(Config("alembic.ini"))

    assert script.get_heads() == ["0002_alerts"]
    assert script.get_revision("0002_alerts").down_revision == "0001_transactions"
    assert script.get_revision("0001_transactions").down_revision is None
