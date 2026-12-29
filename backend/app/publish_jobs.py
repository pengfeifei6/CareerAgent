"""Apply an operator-reviewed publication manifest without widening future imports."""

import argparse
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.integrations.job_files import JobFiles
from app.services.job_publication import PublicationManifest, publish_reviewed_jobs


def main() -> None:
    parser = argparse.ArgumentParser(description="Publish a reviewed selection of private jobs")
    parser.add_argument("manifest", type=Path)
    parser.add_argument(
        "--apply", action="store_true", help="Commit; otherwise validate and roll back"
    )
    args = parser.parse_args()
    manifest = PublicationManifest.model_validate_json(
        args.manifest.read_text(encoding="utf-8-sig")
    )
    settings = Settings()
    if settings.database_url is None:
        raise SystemExit("Database is not configured")
    engine = create_engine(settings.database_url.get_secret_value())
    try:
        with Session(engine) as db:
            count = publish_reviewed_jobs(
                db, manifest, JobFiles(settings), validate_only=not args.apply
            )
            if args.apply:
                db.commit()
            else:
                db.rollback()
            print({"published" if args.apply else "validated": count})
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
