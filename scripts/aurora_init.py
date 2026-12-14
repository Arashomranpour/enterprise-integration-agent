"""One-time setup of the agent's database on an Aurora PostgreSQL cluster that uses IAM authentication.

Creates a login role that can only sign in with IAM tokens, and a database it owns. Nothing else on the
cluster is touched, so the cluster can be shared with other projects. Safe to run again.

    uv run python scripts/aurora_init.py <cluster-identifier> [--admin postgres] [--db eia] [--user eia_app]

Runs with your local AWS credentials, signing in as the cluster's admin user with an IAM token.
"""

from __future__ import annotations

import argparse
import time

import boto3
import psycopg
from psycopg import sql


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("cluster")
    p.add_argument("--region", default="us-east-1")
    p.add_argument("--admin", default="postgres")
    p.add_argument("--db", default="eia")
    p.add_argument("--user", default="eia_app")
    a = p.parse_args()

    rds = boto3.client("rds", region_name=a.region)
    host = rds.describe_db_clusters(DBClusterIdentifier=a.cluster)["DBClusters"][0]["Endpoint"]
    token = rds.generate_db_auth_token(DBHostname=host, Port=5432, DBUsername=a.admin, Region=a.region)

    started = time.time()
    with psycopg.connect(
        host=host,
        user=a.admin,
        password=token,
        dbname="postgres",
        sslmode="require",
        connect_timeout=60,
        autocommit=True,
    ) as conn:
        print(f"connected in {time.time() - started:.0f}s (a paused cluster resumes first)")
        if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (a.user,)).fetchone():
            conn.execute(sql.SQL("CREATE ROLE {} WITH LOGIN").format(sql.Identifier(a.user)))
            print(f"created role {a.user}")
        conn.execute(sql.SQL("GRANT rds_iam TO {}").format(sql.Identifier(a.user)))
        # PostgreSQL 16+: to create a database owned by a role, the creator must be able to act as it.
        conn.execute(sql.SQL("GRANT {} TO CURRENT_USER").format(sql.Identifier(a.user)))
        if not conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (a.db,)).fetchone():
            conn.execute(sql.SQL("CREATE DATABASE {} OWNER {}").format(sql.Identifier(a.db), sql.Identifier(a.user)))
            print(f"created database {a.db}")
    print(f"ready: {a.user} signs in to {a.db} with IAM tokens only")


if __name__ == "__main__":
    main()
