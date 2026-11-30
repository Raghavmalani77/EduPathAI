import os
import time
import uuid
from typing import List, Optional
import numpy as np
import pandas as pd
from fastapi import BackgroundTasks, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from recommendation_engine import RecommendationEngine
from database import (
    init_db,
    seed_from_csv_if_empty,
    upsert_student_profile,
    save_student_prediction,
    load_user_submitted_profiles_df,
    get_db_status,
    SessionLocal,
    StudentProfile,
    StudentPrediction,
    TrainingRun,
)
from ml_retrain import run_retrain_pipeline

app = FastAPI(title="EduPathAI API", version="2.0.0")

# Enable CORS for React frontend (Vite defaults to 5173, etc.)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
AUTO_RETRAIN_THRESHOLD = int(os.environ.get("EDUPATH_AUTO_RETRAIN_THRESHOLD", "5"))

print("Initializing EduPathAI Database & Engine...")
init_db()
seeded_count = seed_from_csv_if_empty(os.path.join(DATA_DIR, "unified_cumulative_dataset.csv"))
if seeded_count > 0:
    print(f"Seeded SQLite database with {seeded_count:,} baseline student profiles.")

engine = RecommendationEngine(data_dir=DATA_DIR, use_cumulative=True)
engine.load_data()

# Merge any previously persisted user-submitted profiles from SQLite
persisted_users_df = load_user_submitted_profiles_df()
if not persisted_users_df.empty:
    existing_ids = set(persisted_users_df["Student_ID"].astype(str))
    engine.students_df = engine.students_df[~engine.students_df["Student_ID"].astype(str).isin(existing_ids)]
    engine.students_df = pd.concat([engine.students_df, persisted_users_df], ignore_index=True)
    print(f"Loaded {len(persisted_users_df)} persisted user profile(s) from SQLite.")

engine.build_vectors()
engine.perform_clustering()
print(f"EduPathAI Engine ready with {len(engine.students_df):,} harmonized student profiles!")

class CustomProfileRequest(BaseModel):
    name: str = "Jane Doe"
    degree: str = "B.Tech"
    specialisation: str = "Computer Science"
    gpa: float = Field(default=7.5, ge=0.0, le=10.0, description="Academic GPA on a 10-point scale [0.0, 10.0]")
    career_interest: str = "Data Scientist"
    technical_skills: List[str] = []
    soft_skills: List[str] = []
    market: str = "All"
    session_id: Optional[str] = None
    student_id: Optional[str] = None
    auto_retrain: bool = False

@app.get("/api/health")
def health():
    return {
        "status": "ok",
        "version": "2.0.0",
        "active_students": len(engine.students_df),
        "dataset_mode": "Cumulative Harmonized (7,381 records)" if engine.use_cumulative else "Core (480 records)"
    }

@app.get("/api/stats")
def get_stats():
    core_count = int((engine.students_df['source_dataset'] == 'EduPathAI_Core').sum()) if 'source_dataset' in engine.students_df.columns else len(engine.students_df)
    ps2_count = int((engine.students_df['source_dataset'] == 'PS2_Benchmark').sum()) if 'source_dataset' in engine.students_df.columns else 0

    return {
        "students_count": len(engine.students_df),
        "jobs_count": len(engine.jobs_df),
        "courses_count": len(engine.courses_df),
        "skills_count": len(engine.master_skills),
        "dataset_mode": f"Harmonized Cumulative Enterprise Catalog ({len(engine.students_df):,} records)" if engine.use_cumulative else f"Production Primary ({len(engine.students_df)} records)",
        "edupathai_core_count": core_count,
        "ps2_benchmark_count": ps2_count,
        "cumulative_benchmark_records": 7381,
        "embedding_model": "Sentence-BERT (all-MiniLM-L6-v2)" if getattr(engine.semantic_matcher, "is_transformer_active", False) else "Domain Semantic Vector Fallback"
    }

@app.post("/api/dataset/toggle")
def toggle_dataset_mode(use_cumulative: bool = Query(...)):
    engine.set_dataset_mode(use_cumulative)
    return {
        "status": "ok",
        "dataset_mode": f"Harmonized Cumulative Catalog ({len(engine.students_df):,} records)" if engine.use_cumulative else f"Production Primary ({len(engine.students_df)} records)",
        "students_count": len(engine.students_df)
    }

@app.get("/api/filters")
def get_filters():
    interests = sorted([str(x) for x in engine.students_df['Career_Interest'].dropna().unique()])
    markets = sorted([str(x) for x in engine.jobs_df['Country'].dropna().unique()])
    degrees = sorted([str(x) for x in engine.students_df['Degree'].dropna().unique()])
    specialisations = sorted([str(x) for x in engine.students_df['Specialisation'].dropna().unique()]) if 'Specialisation' in engine.students_df.columns else []
    sources = ["All", "EduPathAI_Core", "PS2_Benchmark"] if "source_dataset" in engine.students_df.columns else ["All"]
    
    return {
        "career_interests": interests,
        "markets": markets,
        "degrees": degrees,
        "specialisations": specialisations,
        "source_datasets": sources,
        "master_skills": engine.master_skills
    }

@app.get("/api/students")
def get_students(
    career_interest: Optional[str] = Query(None),
    source_dataset: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    limit: Optional[int] = Query(None)
):
    df = engine.students_df
    if source_dataset and source_dataset != "All" and "source_dataset" in df.columns:
        df = df[df['source_dataset'] == source_dataset]
    if career_interest and career_interest != "All":
        df = df[df['Career_Interest'] == career_interest]
    if search and search.strip():
        q = search.strip().lower()
        mask = (
            df['Student_ID'].astype(str).str.lower().str.contains(q) |
            df['Name'].astype(str).str.lower().str.contains(q) |
            df['Career_Interest'].astype(str).str.lower().str.contains(q)
        )
        df = df[mask]
        
    if limit is not None and limit > 0:
        df = df.head(limit)
        
    results = []
    for _, row in df.iterrows():
        name_val = row.get("Name", "")
        if pd.isna(name_val) or not str(name_val).strip():
            name_val = row["Student_ID"]
        results.append({
            "student_id": str(row["Student_ID"]),
            "name": str(name_val),
            "degree": str(row.get("Degree", "N/A")) if pd.notna(row.get("Degree")) else "N/A",
            "specialisation": str(row.get("Specialisation", "N/A")) if pd.notna(row.get("Specialisation")) else "N/A",
            "education_level": str(row.get("Education_Level", "Undergraduate")) if pd.notna(row.get("Education_Level")) else "Undergraduate",
            "gpa": float(row.get("Assessment_Score", 0.0)) if pd.notna(row.get("Assessment_Score")) else 0.0,
            "career_interest": str(row.get("Career_Interest", "N/A")) if pd.notna(row.get("Career_Interest")) else "N/A",
            "source_dataset": str(row.get("source_dataset", "EduPathAI_Core"))
        })
    return results

def compute_radar_skills(student_id: str, job_id: str):
    s_rows = engine.students_df[engine.students_df['Student_ID'] == student_id]
    j_rows = engine.jobs_df[engine.jobs_df['Job_ID'] == job_id]
    if s_rows.empty or j_rows.empty:
        return []
        
    s_vec = np.array(s_rows.iloc[0]['Skill_Vector'])
    j_vec = np.array(j_rows.iloc[0]['Skill_Vector'])
    
    importance = s_vec + j_vec
    top_indices = np.argsort(importance)[::-1][:7]
    
    radar = []
    for idx in top_indices:
        skill_name = engine.master_skills[idx]
        radar.append({
            "skill": skill_name,
            "student_score": round(float(s_vec[idx] * 100), 1),
            "job_score": round(float(j_vec[idx] * 100), 1)
        })
    return radar

@app.get("/api/student/{student_id}")
def get_student_details(student_id: str):
    student_rows = engine.students_df[engine.students_df['Student_ID'] == student_id]
    if student_rows.empty:
        if student_id == 'CUSTOM_USER':
            # Graceful backward compatibility fallback to latest custom profile (BUG-STATE-01)
            custom_rows = engine.students_df[engine.students_df['Student_ID'].astype(str).str.startswith('CUSTOM_')]
            if not custom_rows.empty:
                row = custom_rows.iloc[-1]
            else:
                raise HTTPException(status_code=404, detail="Student profile not found")
        else:
            raise HTTPException(status_code=404, detail="Student profile not found")
    else:
        row = student_rows.iloc[0]
        
    actual_id = str(row['Student_ID'])
    
    # Calculate learning persona & willingness
    if actual_id.startswith('CUSTOM_') or student_id == 'CUSTOM_USER':
        cluster_name = "Custom Explorer"
        wtl = 85.0
    else:
        try:
            cluster_name = engine.get_student_cluster_name(student_id)
            wtl = engine.calculate_willingness_to_learn(student_id)
        except Exception:
            cluster_name = "Standard Learner"
            wtl = 50.0

    # Parse skills
    skills_list = []
    profs_str = str(row.get("Skill_Proficiencies", ""))
    if profs_str and pd.notna(profs_str):
        for s in profs_str.split(","):
            s = s.strip()
            if not s:
                continue
            if ":" in s:
                parts = s.split(":")
                name = parts[0].strip()
                try:
                    pct = float(parts[1].strip()) * 100
                except:
                    pct = 50.0
            else:
                name = s
                pct = 50.0
            skills_list.append({"name": name, "proficiency": round(pct, 1)})
            
    name_val = row.get("Name", row["Student_ID"])
    if pd.isna(name_val) or not str(name_val).strip():
        name_val = row["Student_ID"]
        
    return {
        "student_id": actual_id,
        "name": str(name_val),
        "degree": str(row.get("Degree", "N/A")) if pd.notna(row.get("Degree")) else "N/A",
        "specialisation": str(row.get("Specialisation", "N/A")) if pd.notna(row.get("Specialisation")) else "N/A",
        "education_level": str(row.get("Education_Level", "Undergraduate")) if pd.notna(row.get("Education_Level")) else "Undergraduate",
        "gpa": float(row.get("Assessment_Score", 0.0)) if pd.notna(row.get("Assessment_Score")) else 0.0,
        "career_interest": str(row.get("Career_Interest", "N/A")) if pd.notna(row.get("Career_Interest")) else "N/A",
        "cluster_name": cluster_name,
        "willingness_to_learn": wtl,
        "skills": skills_list
    }

@app.get("/api/qwen/status")
def get_qwen_status():
    available = engine.qwen_explainer.is_available()
    return {
        "available": available,
        "status": "online" if available else "offline",
        "model": engine.qwen_explainer.model_name,
        "host": engine.qwen_explainer.host,
        "cached_count": len(engine.qwen_explainer.cache)
    }

@app.get("/api/explain/qwen/{student_id}/{job_id}")
def get_qwen_explanation(student_id: str, job_id: str, force_regenerate: bool = False):
    student_rows = engine.students_df[engine.students_df['Student_ID'] == student_id]
    if student_rows.empty:
        raise HTTPException(status_code=404, detail="Student profile not found")
        
    gaps, courses = engine.get_skill_gap_and_courses(student_id, job_id)
    detail = engine.generate_explanation_detail(
        student_id, job_id, courses, use_qwen=True, force_regenerate=force_regenerate
    )
    return {
        "student_id": student_id,
        "job_id": job_id,
        "explanation": detail["explanation"],
        "provider": detail["provider"],
        "is_qwen": detail["is_qwen"],
        "model": detail["model"],
        "cached": detail.get("cached", False),
        "generation_time_s": detail.get("generation_time_s", 0.0)
    }

@app.get("/api/match/{student_id}")
def match_student(student_id: str, market: str = "All", top_n: int = 3):
    student_rows = engine.students_df[engine.students_df['Student_ID'] == student_id]
    if student_rows.empty:
        raise HTTPException(status_code=404, detail="Student profile not found")
        
    matches = engine.match_jobs(student_id, top_n=top_n, country_filter=market)
    
    enriched_matches = []
    for job in matches:
        job_id = job["Job_ID"]
        gaps, courses = engine.get_skill_gap_and_courses(student_id, job_id)
        # Check if Qwen explanation is already cached; otherwise render instant baseline
        detail = engine.generate_explanation_detail(student_id, job_id, courses, use_qwen=False)
        cache_key = f"{student_id}_{job_id}"
        if cache_key in engine.qwen_explainer.cache:
            detail = engine.qwen_explainer.cache[cache_key]

        radar = compute_radar_skills(student_id, job_id)
        
        enriched_matches.append({
            "job": job,
            "skill_gaps": gaps,
            "recommended_courses": courses[:3],
            "explanation": detail["explanation"],
            "explanation_provider": detail["provider"],
            "is_qwen": detail.get("is_qwen", False),
            "radar_skills": radar
        })
        
    return {
        "student_id": student_id,
        "market": market,
        "matches": enriched_matches
    }

@app.post("/api/custom-profile")
def create_custom_profile(req: CustomProfileRequest, background_tasks: BackgroundTasks):
    # Support session-scoped or unique ID generation to prevent concurrent overwrites (BUG-STATE-01)
    if req.student_id:
        custom_id = req.student_id
    elif req.session_id:
        custom_id = f"CUSTOM_{req.session_id}"
    else:
        custom_id = f"CUSTOM_{uuid.uuid4().hex[:8]}"
    
    tech_skills_clean = [s.strip() for s in req.technical_skills if s.strip()]
    soft_skills_clean = [s.strip() for s in req.soft_skills if s.strip()]
    
    # 0.85 for selected technical, 0.90 for soft
    prof_dict = {s.lower(): 0.85 for s in tech_skills_clean}
    prof_dict.update({s.lower(): 0.90 for s in soft_skills_clean})
    
    skill_profs_str = ", ".join([f"{s}:0.85" for s in tech_skills_clean] + [f"{s}:0.90" for s in soft_skills_clean])
    
    # Build vector
    vector = []
    for skill in engine.master_skills:
        s_lower = skill.lower()
        if s_lower in prof_dict:
            vector.append(prof_dict[s_lower])
        elif any(s_lower in ts.lower() for ts in tech_skills_clean):
            vector.append(0.70)
        else:
            vector.append(0.0)
            
    custom_row_dict = {
        'Student_ID': custom_id,
        'Name': req.name,
        'Gender': 'Not Specified',
        'Education_Level': 'Undergraduate',
        'Degree': req.degree,
        'Specialisation': req.specialisation,
        'Graduation_Year': 2025,
        'Technical_Skills': ', '.join(tech_skills_clean),
        'Soft_Skills': ', '.join(soft_skills_clean),
        'Skill_Proficiencies': skill_profs_str,
        'Projects': '',
        'Certifications': '',
        'Assessment_Score': req.gpa,
        'Career_Interest': req.career_interest,
        'Skill_Vector': vector
    }
    
    custom_row = pd.DataFrame([custom_row_dict])
    # Replace only if same custom_id was already present, preserving all other users (BUG-STATE-01)
    engine.students_df = engine.students_df[engine.students_df['Student_ID'] != custom_id]
    engine.students_df = pd.concat([engine.students_df, custom_row], ignore_index=True)

    # 1. Persist new profile to SQLite (is_trained=False)
    upsert_student_profile({
        "student_id": custom_id,
        "name": req.name,
        "degree": req.degree,
        "specialisation": req.specialisation,
        "technical_skills": ', '.join(tech_skills_clean),
        "soft_skills": ', '.join(soft_skills_clean),
        "skill_proficiencies": skill_profs_str,
        "assessment_score": req.gpa,
        "career_interest": req.career_interest,
    })

    # Run match
    match_response = match_student(custom_id, market=req.market, top_n=3)

    # Save initial top match to student_predictions
    top_matches = match_response.get("matches", [])
    if top_matches:
        top_job = top_matches[0]["job"]
        save_student_prediction(
            student_id=custom_id,
            cluster_name="Custom Explorer",
            top_job_id=str(top_job.get("Job_ID", "")),
            top_job_title=str(top_job.get("Job_Title", "")),
            top_match_score=float(top_job.get("Match_Score", 0.0)),
        )

    # Trigger retrain if explicitly requested (sync) or threshold reached (background)
    db_info = get_db_status()
    retrain_result = None
    if req.auto_retrain:
        retrain_result = run_retrain_pipeline(engine=engine)
        match_response = match_student(custom_id, market=req.market, top_n=3)
    elif AUTO_RETRAIN_THRESHOLD > 0 and db_info["untrained_pending"] >= AUTO_RETRAIN_THRESHOLD:
        background_tasks.add_task(run_retrain_pipeline, engine=engine, force=False)
        retrain_result = {"status": "scheduled_in_background", "untrained_pending": db_info["untrained_pending"]}

    match_response["persisted_to_db"] = True
    match_response["retrain_result"] = retrain_result
    return match_response


@app.get("/api/db/status")
def db_status():
    return get_db_status()


@app.get("/api/db/profiles")
def get_user_profiles(limit: int = Query(50, ge=1, le=500)):
    with SessionLocal() as session:
        rows = (
            session.query(StudentProfile)
            .filter(StudentProfile.is_user_submitted == True)
            .order_by(StudentProfile.updated_at.desc())
            .limit(limit)
            .all()
        )
        preds = {
            p.student_id: p
            for p in session.query(StudentPrediction).filter(
                StudentPrediction.student_id.in_([r.student_id for r in rows])
            ).all()
        } if rows else {}

        return [
            {
                "student_id": r.student_id,
                "name": r.name,
                "degree": r.degree,
                "specialisation": r.specialisation,
                "gpa": r.assessment_score,
                "career_interest": r.career_interest,
                "canonical_domain": r.canonical_domain,
                "technical_skills": r.technical_skills,
                "soft_skills": r.soft_skills,
                "is_trained": r.is_trained,
                "created_at": r.created_at.isoformat() if r.created_at else None,
                "prediction": {
                    "cluster_name": preds[r.student_id].cluster_name,
                    "predicted_domain": preds[r.student_id].predicted_domain,
                    "top_job_title": preds[r.student_id].top_job_title,
                    "top_match_score": preds[r.student_id].top_match_score,
                    "model_run_id": preds[r.student_id].model_run_id,
                } if r.student_id in preds else None,
            }
            for r in rows
        ]


@app.post("/api/ml/retrain")
def trigger_ml_retrain(force: bool = Query(False)):
    return run_retrain_pipeline(engine=engine, force=force)


@app.get("/api/ml/runs")
def get_training_runs(limit: int = Query(20, ge=1, le=100)):
    with SessionLocal() as session:
        runs = session.query(TrainingRun).order_by(TrainingRun.id.desc()).limit(limit).all()
        return [
            {
                "id": r.id,
                "mlflow_run_id": r.mlflow_run_id,
                "baseline_records": r.baseline_records,
                "new_records_count": r.new_records_count,
                "total_records": r.total_records,
                "rf_accuracy": r.rf_accuracy,
                "rf_f1": r.rf_f1,
                "silhouette_score": r.silhouette_score,
                "status": r.status,
                "notes": r.notes,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in runs
        ]

@app.get("/api/jobs")
def get_jobs(search: Optional[str] = None, country: Optional[str] = None, industry: Optional[str] = None):
    df = engine.jobs_df
    if country and country != "All":
        df = df[df["Country"].str.lower() == country.lower()]
    if industry and industry != "All":
        df = df[df["Industry"].str.lower() == industry.lower()]
    if search:
        mask = df.apply(lambda row: row.astype(str).str.contains(search, case=False).any(), axis=1)
        df = df[mask]
        
    records = []
    for _, r in df.head(100).iterrows():
        loc_val = r.get("Location", "Remote")
        if pd.isna(loc_val) or not str(loc_val).strip():
            loc_val = "Remote"
        comp_val = r.get("Company_Name", "Global Company")
        if pd.isna(comp_val) or not str(comp_val).strip():
            comp_val = "Global Company"
        ind_val = r.get("Industry", "Tech")
        if pd.isna(ind_val) or not str(ind_val).strip():
            ind_val = "Tech"
        cntry_val = r.get("Country", "Global")
        if pd.isna(cntry_val) or not str(cntry_val).strip():
            cntry_val = "Global"
        records.append({
            "job_id": str(r["Job_ID"]),
            "title": str(r["Job_Title"]),
            "company": str(comp_val),
            "industry": str(ind_val),
            "location": str(loc_val),
            "country": str(cntry_val),
            "experience": str(r.get("Experience_Required", "N/A")),
            "skills": [s.strip() for s in str(r.get("Skills_Required", "")).split(",") if s.strip()]
        })
    return records

@app.get("/api/courses")
def get_courses(search: Optional[str] = None, platform: Optional[str] = None):
    df = engine.courses_df
    if platform and platform != "All":
        df = df[df["Platform"].str.lower() == platform.lower()]
    if search:
        mask = df.apply(lambda row: row.astype(str).str.contains(search, case=False).any(), axis=1)
        df = df[mask]
        
    records = []
    for _, r in df.iterrows():
        records.append({
            "course_id": r["Course_ID"],
            "title": r["Course_Title"],
            "platform": r.get("Platform", "Online"),
            "duration_hours": r.get("Duration_Hours", 20),
            "description": r.get("Description", ""),
            "skills_developed": [s.strip() for s in str(r.get("Skills_Developed", "")).split(",") if s.strip()]
        })
    return records

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("api:app", host="127.0.0.1", port=8000, reload=True)
