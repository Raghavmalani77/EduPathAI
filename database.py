import os
import datetime
from typing import Dict, Any, Optional, List
import pandas as pd
from sqlalchemy import (
    create_engine,
    Column,
    String,
    Float,
    Integer,
    Boolean,
    DateTime,
    Text,
    event,
)
from sqlalchemy.orm import declarative_base, sessionmaker

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
DEFAULT_DB_PATH = os.path.join(DATA_DIR, "edupathai.db")
DATABASE_URL = os.environ.get("EDUPATH_DATABASE_URL", f"sqlite:///{DEFAULT_DB_PATH}")

connect_args = {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}
db_engine = create_engine(DATABASE_URL, connect_args=connect_args, future=True)

if DATABASE_URL.startswith("sqlite"):
    @event.listens_for(db_engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.execute("PRAGMA synchronous=NORMAL;")
        cursor.close()

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=db_engine)
Base = declarative_base()


class StudentProfile(Base):
    """Persisted student profiles (baseline catalog + user-submitted profiles)."""
    __tablename__ = "student_profiles"

    student_id = Column(String(64), primary_key=True, index=True)
    name = Column(String(255), nullable=False)
    gender = Column(String(64), default="Not Specified")
    education_level = Column(String(64), default="Undergraduate")
    degree = Column(String(128), default="B.Tech")
    specialisation = Column(String(128), default="Computer Science")
    graduation_year = Column(Integer, default=2025)
    technical_skills = Column(Text, default="")
    soft_skills = Column(Text, default="")
    skill_proficiencies = Column(Text, default="")
    projects = Column(Text, default="")
    certifications = Column(Text, default="")
    assessment_score = Column(Float, default=7.5)
    career_interest = Column(String(255), default="Data Scientist")
    canonical_domain = Column(String(255), default="Data Science & Analytics")
    source_dataset = Column(String(64), default="User_Submitted", index=True)

    # Harmonized ML features
    cognitive_rating = Column(Float, default=7.5)
    coding_technical_rating = Column(Float, default=7.5)
    experiential_exposure = Column(Float, default=5.0)
    communication_soft_skills = Column(Float, default=7.0)
    self_learning_capability = Column(Integer, default=1)
    team_collaboration = Column(Integer, default=1)
    track_technical = Column(Integer, default=1)

    # Pipeline tracking flags
    is_user_submitted = Column(Boolean, default=True, index=True)
    is_trained = Column(Boolean, default=False, index=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow)


class TrainingRun(Base):
    """Audit log of each ML retraining cycle."""
    __tablename__ = "training_runs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    mlflow_run_id = Column(String(128), nullable=True)
    baseline_records = Column(Integer, default=0)
    new_records_count = Column(Integer, default=0)
    total_records = Column(Integer, default=0)
    rf_accuracy = Column(Float, default=0.0)
    rf_f1 = Column(Float, default=0.0)
    silhouette_score = Column(Float, default=0.0)
    status = Column(String(32), default="completed")
    notes = Column(Text, default="")
    created_at = Column(DateTime, default=datetime.datetime.utcnow)


class StudentPrediction(Base):
    """Latest ML predictions and top recommendation per student."""
    __tablename__ = "student_predictions"

    student_id = Column(String(64), primary_key=True, index=True)
    cluster_id = Column(Integer, nullable=True)
    cluster_name = Column(String(255), nullable=True)
    predicted_domain = Column(String(255), nullable=True)
    top_job_id = Column(String(64), nullable=True)
    top_job_title = Column(String(255), nullable=True)
    top_match_score = Column(Float, nullable=True)
    model_run_id = Column(Integer, nullable=True)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow)


def init_db() -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    Base.metadata.create_all(bind=db_engine)


def map_career_to_domain(career_interest: str) -> str:
    """Map a career interest string to a canonical domain for ML classification."""
    c = (career_interest or "").lower()
    if any(k in c for k in ["data", "machine learning", "ai", "scientist", "analytics", "bi"]):
        return "Data Science & Analytics"
    if any(k in c for k in ["security", "cyber", "network"]):
        return "Cybersecurity & Networks"
    if any(k in c for k in ["cloud", "devops", "sre", "architect", "system"]):
        return "Cloud & Systems Engineering"
    if any(k in c for k in ["design", "ux", "ui", "product"]):
        return "Product & UX Design"
    if any(k in c for k in ["qa", "test", "quality"]):
        return "Quality Assurance & Testing"
    return "Software & Web Development"


def seed_from_csv_if_empty(csv_path: Optional[str] = None) -> int:
    """Seed student_profiles from unified_cumulative_dataset.csv on first run."""
    if csv_path is None:
        csv_path = os.path.join(DATA_DIR, "unified_cumulative_dataset.csv")
    if not os.path.exists(csv_path):
        return 0

    with SessionLocal() as session:
        existing_count = session.query(StudentProfile).count()
        if existing_count > 0:
            return 0

        df = pd.read_csv(csv_path)
        records = []
        now = datetime.datetime.utcnow()
        for _, row in df.iterrows():
            sid = str(row["Student_ID"])
            name_val = row.get("Name", sid)
            if pd.isna(name_val) or not str(name_val).strip():
                name_val = sid
            career = str(row.get("Career_Interest", "Software Developer"))
            domain = str(row.get("canonical_domain", "")) if pd.notna(row.get("canonical_domain")) else map_career_to_domain(career)

            records.append(StudentProfile(
                student_id=sid,
                name=str(name_val),
                gender=str(row.get("Gender", "Not Specified")) if pd.notna(row.get("Gender")) else "Not Specified",
                education_level=str(row.get("Education_Level", "Undergraduate")) if pd.notna(row.get("Education_Level")) else "Undergraduate",
                degree=str(row.get("Degree", "B.Tech")) if pd.notna(row.get("Degree")) else "B.Tech",
                specialisation=str(row.get("Specialisation", "Computer Science")) if pd.notna(row.get("Specialisation")) else "Computer Science",
                graduation_year=int(row.get("Graduation_Year", 2025)) if pd.notna(row.get("Graduation_Year")) else 2025,
                technical_skills=str(row.get("Technical_Skills", "")) if pd.notna(row.get("Technical_Skills")) else "",
                soft_skills=str(row.get("Soft_Skills", "")) if pd.notna(row.get("Soft_Skills")) else "",
                skill_proficiencies=str(row.get("Skill_Proficiencies", "")) if pd.notna(row.get("Skill_Proficiencies")) else "",
                projects=str(row.get("Projects", "")) if pd.notna(row.get("Projects")) else "",
                certifications=str(row.get("Certifications", "")) if pd.notna(row.get("Certifications")) else "",
                assessment_score=float(row.get("Assessment_Score", 7.5)) if pd.notna(row.get("Assessment_Score")) else 7.5,
                career_interest=career,
                canonical_domain=domain,
                source_dataset=str(row.get("source_dataset", "EduPathAI_Core")) if pd.notna(row.get("source_dataset")) else "EduPathAI_Core",
                cognitive_rating=float(row.get("cognitive_rating", 7.5)) if pd.notna(row.get("cognitive_rating")) else 7.5,
                coding_technical_rating=float(row.get("coding_technical_rating", 7.5)) if pd.notna(row.get("coding_technical_rating")) else 7.5,
                experiential_exposure=float(row.get("experiential_exposure", 5.0)) if pd.notna(row.get("experiential_exposure")) else 5.0,
                communication_soft_skills=float(row.get("communication_soft_skills", 7.0)) if pd.notna(row.get("communication_soft_skills")) else 7.0,
                self_learning_capability=int(row.get("self_learning_capability", 1)) if pd.notna(row.get("self_learning_capability")) else 1,
                team_collaboration=int(row.get("team_collaboration", 1)) if pd.notna(row.get("team_collaboration")) else 1,
                track_technical=int(row.get("track_technical", 1)) if pd.notna(row.get("track_technical")) else 1,
                is_user_submitted=False,
                is_trained=True,
                created_at=now,
                updated_at=now,
            ))

        session.bulk_save_objects(records)
        session.commit()
        return len(records)


def upsert_student_profile(profile_data: Dict[str, Any]) -> StudentProfile:
    """Insert or update a user-submitted profile, marking it untrained so the next ML cycle picks it up."""
    tech_skills = profile_data.get("technical_skills", "")
    soft_skills = profile_data.get("soft_skills", "")
    gpa = float(profile_data.get("assessment_score", 7.5))
    career = profile_data.get("career_interest", "Data Scientist")
    degree = profile_data.get("degree", "B.Tech")

    tech_count = len([s for s in tech_skills.split(",") if s.strip()])
    soft_count = len([s for s in soft_skills.split(",") if s.strip()])

    # Derive harmonized ML features from user input
    coding_rating = min(10.0, max(3.0, 5.0 + tech_count * 0.6))
    comm_rating = min(10.0, max(4.0, 5.5 + soft_count * 0.8))
    exp_exposure = min(10.0, max(2.0, 3.0 + tech_count * 0.5))
    team_collab = 1 if ("team" in soft_skills.lower() or soft_count >= 2) else 0
    track_tech = 1 if degree in ("B.Tech", "B.Sc", "M.Tech", "BCA", "MCA") else 0

    with SessionLocal() as session:
        existing = session.get(StudentProfile, profile_data["student_id"])
        if existing:
            existing.name = profile_data.get("name", existing.name)
            existing.degree = degree
            existing.specialisation = profile_data.get("specialisation", existing.specialisation)
            existing.technical_skills = tech_skills
            existing.soft_skills = soft_skills
            existing.skill_proficiencies = profile_data.get("skill_proficiencies", existing.skill_proficiencies)
            existing.assessment_score = gpa
            existing.career_interest = career
            existing.canonical_domain = map_career_to_domain(career)
            existing.cognitive_rating = gpa
            existing.coding_technical_rating = coding_rating
            existing.experiential_exposure = exp_exposure
            existing.communication_soft_skills = comm_rating
            existing.team_collaboration = team_collab
            existing.track_technical = track_tech
            existing.is_user_submitted = True
            existing.is_trained = False
            existing.updated_at = datetime.datetime.utcnow()
            session.commit()
            session.refresh(existing)
            return existing

        obj = StudentProfile(
            student_id=profile_data["student_id"],
            name=profile_data.get("name", profile_data["student_id"]),
            degree=degree,
            specialisation=profile_data.get("specialisation", "Computer Science"),
            technical_skills=tech_skills,
            soft_skills=soft_skills,
            skill_proficiencies=profile_data.get("skill_proficiencies", ""),
            assessment_score=gpa,
            career_interest=career,
            canonical_domain=map_career_to_domain(career),
            source_dataset="User_Submitted",
            cognitive_rating=gpa,
            coding_technical_rating=coding_rating,
            experiential_exposure=exp_exposure,
            communication_soft_skills=comm_rating,
            self_learning_capability=1,
            team_collaboration=team_collab,
            track_technical=track_tech,
            is_user_submitted=True,
            is_trained=False,
        )
        session.add(obj)
        session.commit()
        session.refresh(obj)
        return obj


def save_student_prediction(
    student_id: str,
    cluster_id: Optional[int] = None,
    cluster_name: Optional[str] = None,
    predicted_domain: Optional[str] = None,
    top_job_id: Optional[str] = None,
    top_job_title: Optional[str] = None,
    top_match_score: Optional[float] = None,
    model_run_id: Optional[int] = None,
) -> None:
    with SessionLocal() as session:
        pred = session.get(StudentPrediction, student_id)
        if pred:
            if cluster_id is not None:
                pred.cluster_id = cluster_id
            if cluster_name is not None:
                pred.cluster_name = cluster_name
            if predicted_domain is not None:
                pred.predicted_domain = predicted_domain
            if top_job_id is not None:
                pred.top_job_id = top_job_id
            if top_job_title is not None:
                pred.top_job_title = top_job_title
            if top_match_score is not None:
                pred.top_match_score = top_match_score
            if model_run_id is not None:
                pred.model_run_id = model_run_id
            pred.updated_at = datetime.datetime.utcnow()
        else:
            pred = StudentPrediction(
                student_id=student_id,
                cluster_id=cluster_id,
                cluster_name=cluster_name,
                predicted_domain=predicted_domain,
                top_job_id=top_job_id,
                top_job_title=top_job_title,
                top_match_score=top_match_score,
                model_run_id=model_run_id,
            )
            session.add(pred)
        session.commit()


def profiles_to_engine_dataframe(profiles: List[StudentProfile]) -> pd.DataFrame:
    """Convert ORM StudentProfile rows into the DataFrame schema expected by RecommendationEngine."""
    rows = []
    for p in profiles:
        rows.append({
            "Student_ID": p.student_id,
            "Name": p.name,
            "Gender": p.gender,
            "Education_Level": p.education_level,
            "Degree": p.degree,
            "Specialisation": p.specialisation,
            "Graduation_Year": p.graduation_year,
            "Technical_Skills": p.technical_skills,
            "Soft_Skills": p.soft_skills,
            "Skill_Proficiencies": p.skill_proficiencies,
            "Projects": p.projects,
            "Certifications": p.certifications,
            "Assessment_Score": p.assessment_score,
            "Career_Interest": p.career_interest,
            "canonical_domain": p.canonical_domain,
            "source_dataset": p.source_dataset,
            "cognitive_rating": p.cognitive_rating,
            "coding_technical_rating": p.coding_technical_rating,
            "experiential_exposure": p.experiential_exposure,
            "communication_soft_skills": p.communication_soft_skills,
            "self_learning_capability": p.self_learning_capability,
            "team_collaboration": p.team_collaboration,
            "track_technical": p.track_technical,
        })
    return pd.DataFrame(rows)


def load_user_submitted_profiles_df() -> pd.DataFrame:
    with SessionLocal() as session:
        rows = session.query(StudentProfile).filter(StudentProfile.is_user_submitted == True).all()
        if not rows:
            return pd.DataFrame()
        return profiles_to_engine_dataframe(rows)


def get_db_status() -> Dict[str, Any]:
    with SessionLocal() as session:
        total = session.query(StudentProfile).count()
        user_submitted = session.query(StudentProfile).filter(StudentProfile.is_user_submitted == True).count()
        untrained = session.query(StudentProfile).filter(StudentProfile.is_trained == False).count()
        predictions_count = session.query(StudentPrediction).count()
        latest_run = session.query(TrainingRun).order_by(TrainingRun.id.desc()).first()

        return {
            "database_url": DATABASE_URL.split("///")[0] + "///..." if "///" in DATABASE_URL else DATABASE_URL,
            "total_profiles": total,
            "baseline_profiles": total - user_submitted,
            "user_submitted_profiles": user_submitted,
            "untrained_pending": untrained,
            "predictions_count": predictions_count,
            "latest_training_run": {
                "id": latest_run.id,
                "mlflow_run_id": latest_run.mlflow_run_id,
                "new_records_count": latest_run.new_records_count,
                "total_records": latest_run.total_records,
                "rf_accuracy": latest_run.rf_accuracy,
                "rf_f1": latest_run.rf_f1,
                "silhouette_score": latest_run.silhouette_score,
                "created_at": latest_run.created_at.isoformat(),
            } if latest_run else None,
        }
