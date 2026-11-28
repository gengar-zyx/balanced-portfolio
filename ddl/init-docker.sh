#!/usr/bin/env bash
# PostgreSQL runs this after schema.sql when initializing an empty volume.
set -euo pipefail

cd /opt/balanced-portfolio/ddl
for migration in {5[1-9],6[0-9],7[0-9],8[0-2]}_*.sql; do
    psql -X -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" --file "$migration"
done
