"""Synthetic seed data. All people, numbers and NPIs are made up.

Run with `python -m app.seed`. Idempotent: does nothing if the data is already there.
IDs are fixed so the README's examples work.
"""

import uuid
from datetime import date

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.db import SessionLocal
from app.models import (
    Clinician,
    ClinicianPractice,
    Coverage,
    Member,
    PatientPracticeLink,
    Practice,
    Role,
    User,
)


def _id(n: int) -> uuid.UUID:
    return uuid.UUID(f"00000000-0000-4000-8000-{n:012d}")


# Practices span time zones from Maine to Hawaii.
PORTLAND = _id(101)
HONOLULU = _id(102)
CHICAGO = _id(103)

ALEX = _id(201)
JORDAN = _id(202)
SAM = _id(203)
CASEY = _id(204)

DR_KEALOHA = _id(301)  # practices in Honolulu and also reviews for the plan
DR_BROOKS = _id(302)

USER_ALEX = _id(1001)
USER_JORDAN = _id(1002)
USER_PORTLAND_OFFICE = _id(1101)
USER_HONOLULU_OFFICE = _id(1102)
USER_CHICAGO_OFFICE = _id(1103)
USER_NURSE_CHEN = _id(1201)
USER_DR_KEALOHA = _id(1202)
USER_ADMIN = _id(1301)


SEED_LOCK_ID = 7_242_002


def seed(session: Session) -> bool:
    # Serialize concurrent seeders: without the lock, two could both see an empty database
    # and the second would crash on duplicate keys. Released when the transaction ends.
    session.execute(text("SELECT pg_advisory_xact_lock(:id)"), {"id": SEED_LOCK_ID})
    if session.scalar(select(Practice).limit(1)) is not None:
        session.rollback()
        return False

    session.add_all(
        [
            Practice(
                id=PORTLAND, name="Portland Family Medicine", npi="1000000001", timezone="America/New_York"
            ),
            Practice(
                id=HONOLULU, name="Honolulu Orthopedic Group", npi="1000000002", timezone="Pacific/Honolulu"
            ),
            Practice(
                id=CHICAGO, name="Lakeshore Imaging Chicago", npi="1000000003", timezone="America/Chicago"
            ),
        ]
    )
    session.add_all(
        [
            Member(
                id=ALEX,
                member_number="M100001",
                first_name="Alex",
                last_name="Rivera",
                date_of_birth=date(1980, 4, 12),
            ),
            Member(
                id=JORDAN,
                member_number="M100002",
                first_name="Jordan",
                last_name="Lee",
                date_of_birth=date(1975, 9, 3),
            ),
            Member(
                id=SAM,
                member_number="M100003",
                first_name="Sam",
                last_name="Patel",
                date_of_birth=date(1990, 1, 27),
            ),
            Member(
                id=CASEY,
                member_number="M100004",
                first_name="Casey",
                last_name="Nguyen",
                date_of_birth=date(1968, 11, 30),
            ),
        ]
    )
    session.flush()
    session.add_all(
        [
            Coverage(
                id=_id(401),
                member_id=ALEX,
                plan_name="Oxbridge Gold PPO",
                start_date=date(2024, 1, 1),
                end_date=None,
            ),
            Coverage(
                id=_id(402),
                member_id=JORDAN,
                plan_name="Oxbridge Silver HMO",
                start_date=date(2025, 6, 1),
                end_date=None,
            ),
            # Sam's coverage lapsed: submissions for Sam are rejected for no active coverage.
            Coverage(
                id=_id(403),
                member_id=SAM,
                plan_name="Oxbridge Bronze",
                start_date=date(2023, 1, 1),
                end_date=date(2024, 12, 31),
            ),
            Coverage(
                id=_id(404),
                member_id=CASEY,
                plan_name="Oxbridge Gold PPO",
                start_date=date(2024, 1, 1),
                end_date=None,
            ),
            PatientPracticeLink(member_id=ALEX, practice_id=PORTLAND),
            PatientPracticeLink(member_id=JORDAN, practice_id=HONOLULU),
            PatientPracticeLink(member_id=SAM, practice_id=PORTLAND),
            PatientPracticeLink(member_id=SAM, practice_id=HONOLULU),
            PatientPracticeLink(member_id=CASEY, practice_id=CHICAGO),
            Clinician(id=DR_KEALOHA, npi="2000000001", full_name="Dr. Morgan Kealoha"),
            Clinician(id=DR_BROOKS, npi="2000000002", full_name="Dr. Taylor Brooks"),
        ]
    )
    session.flush()
    session.add_all(
        [
            ClinicianPractice(clinician_id=DR_KEALOHA, practice_id=HONOLULU),
            ClinicianPractice(clinician_id=DR_BROOKS, practice_id=PORTLAND),
            User(id=USER_ALEX, role=Role.MEMBER, display_name="Alex Rivera", member_id=ALEX),
            User(id=USER_JORDAN, role=Role.MEMBER, display_name="Jordan Lee", member_id=JORDAN),
            User(
                id=USER_PORTLAND_OFFICE,
                role=Role.PROVIDER_OFFICE,
                display_name="Portland Family Medicine front desk",
                practice_id=PORTLAND,
            ),
            User(
                id=USER_HONOLULU_OFFICE,
                role=Role.PROVIDER_OFFICE,
                display_name="Honolulu Orthopedic Group office",
                practice_id=HONOLULU,
            ),
            User(
                id=USER_CHICAGO_OFFICE,
                role=Role.PROVIDER_OFFICE,
                display_name="Lakeshore Imaging integration",
                practice_id=CHICAGO,
            ),
            User(id=USER_NURSE_CHEN, role=Role.REVIEWER, display_name="Riley Chen, RN"),
            # Treats patients at the Honolulu practice: never sees Jordan's or Sam's requests.
            User(
                id=USER_DR_KEALOHA,
                role=Role.REVIEWER,
                display_name="Dr. Morgan Kealoha",
                clinician_id=DR_KEALOHA,
            ),
            User(id=USER_ADMIN, role=Role.ADMIN, display_name="Pat Quinn (UM Operations)"),
        ]
    )
    session.commit()
    return True


if __name__ == "__main__":
    with SessionLocal() as s:
        print("Seeded." if seed(s) else "Seed data already present; nothing to do.")
