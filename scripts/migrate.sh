#!/bin/sh
# One-shot job: schema migrations, then synthetic seed data. Runs once per deploy, before
# any API replica starts, rather than inside every replica's startup.
set -e
alembic upgrade head
python -m app.seed
