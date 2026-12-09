# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import os

import pytest
import sqlalchemy

from google.cloud.alloydbconnector import Connector


def create_sqlalchemy_engine(
    write_endpoint: str,
    allowed_target: str,
    user: str,
    password: str,
    db: str,
) -> tuple[sqlalchemy.engine.Engine, Connector]:
    """Creates a connection pool for the primary instance of an AlloyDB
    cluster, addressed by the DNS name of a write endpoint, and returns the
    pool and the connector. Callers are responsible for closing the pool and
    the connector.

    A sample invocation looks like:

        engine, connector = create_sqlalchemy_engine(
                write_endpoint,
                allowed_target,
                user,
                password,
                db,
        )
        with engine.connect() as conn:
            time = conn.execute(sqlalchemy.text("SELECT NOW()")).fetchone()
            conn.commit()
            curr_time = time[0]
            # do something with query result
            connector.close()

    Args:
        write_endpoint (str):
            The DNS name of a write endpoint of the cluster. For example:
            "my-endpoint.global.alloydb-psa.goog"
        allowed_target (str):
            The project, cluster, or instance URI that the write endpoint's
            TXT record may resolve to, using the project number. For example:
            "projects/123456789"
        user (str):
            The database user name, e.g., postgres
        password (str):
            The database user's password, e.g., secret-password
        db (str):
            The name of the database, e.g., mydb
    """
    # The write endpoint may point to an instance in any cluster of the
    # project, e.g. after a switchover to a secondary cluster, so the target
    # is typically a project URI using the project number.
    connector = Connector(dns_allowed_targets=[allowed_target])

    # create SQLAlchemy connection pool
    engine = sqlalchemy.create_engine(
        "postgresql+psycopg://",
        creator=lambda: connector.connect(
            write_endpoint,
            "psycopg",
            user=user,
            password=password,
            db=db,
        ),
    )
    return engine, connector


@pytest.mark.private_ip
def test_psycopg_write_endpoint() -> None:
    """Test that a write endpoint connects to an instance that accepts
    writes."""
    write_endpoint = os.environ["ALLOYDB_PSA_WRITE_ENDPOINT"]
    allowed_target = os.environ["ALLOYDB_PSA_WRITE_ENDPOINT_TARGET"]
    user = os.environ["ALLOYDB_USER"]
    password = os.environ["ALLOYDB_PASS"]
    db = os.environ["ALLOYDB_DB"]

    engine, connector = create_sqlalchemy_engine(
        write_endpoint, allowed_target, user, password, db
    )
    with engine.connect() as conn:
        # a temporary table is dropped when the connection closes
        conn.execute(
            sqlalchemy.text("CREATE TEMP TABLE write_endpoint_test (val TEXT NOT NULL)")
        )
        conn.execute(
            sqlalchemy.text("INSERT INTO write_endpoint_test (val) VALUES (:val)"),
            {"val": "hello-write-endpoint"},
        )
        val = conn.execute(
            sqlalchemy.text("SELECT val FROM write_endpoint_test")
        ).scalar_one()
        assert val == "hello-write-endpoint"
    connector.close()
