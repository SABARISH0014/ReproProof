"""Change the database in a PostgreSQL connection string."""

import json
import sys

from psycopg2.extensions import make_dsn, parse_dsn


def with_database(dsn: str, database: str) -> dict[str, str]:
    return parse_dsn(make_dsn(dsn, dbname=database))


if __name__ == "__main__":
    print(json.dumps(with_database(**json.load(sys.stdin))))
