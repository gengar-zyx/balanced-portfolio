#!/usr/bin/env bash
# PostgreSQL runs this after schema.sql when initializing an empty volume.
set -euo pipefail

cd /opt/balanced-portfolio/ddl
shopt -s nullglob

psql -X -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<'SQL'
CREATE TABLE IF NOT EXISTS bp_schema_migration (
    filename   TEXT PRIMARY KEY,
    sha256     TEXT NOT NULL,
    note       TEXT NOT NULL DEFAULT 'applied',
    applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
SQL

record_migration() {
    local filename="$1"
    local digest
    digest="$(sha256sum "$filename" | awk '{print $1}')"
    psql -X -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
        -v fname="$filename" -v fhash="$digest" <<'SQL'
INSERT INTO bp_schema_migration (filename, sha256, note)
VALUES (:'fname', :'fhash', 'init_docker')
ON CONFLICT (filename) DO NOTHING;
SQL
}

# Apply numeric incremental migrations >= 51 in strict numeric order so future
# upstream migrations (83+, 100+) are picked up automatically.
migrations=()
for f in [0-9]*_*.sql; do
    prefix="${f%%_*}"
    if [[ "$prefix" =~ ^[0-9]+$ ]] && (( 10#$prefix >= 51 )); then
        migrations+=("$f")
    fi
done

if (( ${#migrations[@]} > 0 )); then
    while IFS= read -r migration; do
        [[ -n "$migration" ]] || continue
        echo "Applying migration: $migration"
        psql -X -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" --file "$migration"
        record_migration "$migration"
    done < <(printf '%s\n' "${migrations[@]}" | sort -t_ -k1,1n -k2,2)
fi

# Apply optional dev-branch extension migrations (idempotent).
for migration in dev_*.sql; do
    echo "Applying dev migration: $migration"
    psql -X -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" --file "$migration"
    record_migration "$migration"
done
