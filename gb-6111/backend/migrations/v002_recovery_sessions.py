from src.models import recovery  # Register the additive recovery_sessions table.
from src.models.base import metadata


def upgrade(connection):
    metadata.create_all(connection, tables=[recovery.recovery_sessions], checkfirst=True)
