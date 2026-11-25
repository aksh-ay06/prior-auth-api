#!/bin/sh
# One-shot job: schema migrations, then synthetic seed data. Runs once per deploy, before
# any API replica starts, rather than inside every replica's startup.
# Set SEED_DEMO_DATA=false to skip the synthetic users/members (seeding is idempotent).
set -e
alembic upgrade head
if [ "${SEED_DEMO_DATA:-true}" = "true" ]; then
    python -m app.seed
fi
