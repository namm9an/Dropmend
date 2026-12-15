import os
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.schema import CreateSchema, DropSchema


@pytest.fixture
def database():
    url = os.environ["DROPMEND_DATABASE_URL"]
    schema = "p1_" + uuid4().hex
    admin = create_engine(url)
    with admin.begin() as db:
        db.execute(CreateSchema(schema))
    engine = create_engine(url, connect_args={"options": "-csearch_path=" + schema})
    try:
        yield engine
    finally:
        engine.dispose()
        with admin.begin() as db:
            db.execute(DropSchema(schema, cascade=True))
        admin.dispose()
