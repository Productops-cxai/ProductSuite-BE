from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.core.config import settings


# connect_timeout keeps lifespan from hanging forever when Postgres is down.
engine = create_engine(
    settings.DATABASE_URL,
    pool_pre_ping=True,
    # Errors go to the log: without the values, which can be customers' data.
    hide_parameters=True,
    connect_args={"connect_timeout": 5},
)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


class Base(DeclarativeBase):
    pass


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
