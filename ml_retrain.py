import os
import datetime
from typing import Dict, Any, Optional
import numpy as np
import pandas as pd
from sklearn.preprocessing import StandardScaler, LabelEncoder
try:
    from sklearn.cluster import KMeans
except ImportError:
    from recommendation_engine import KMeans
from sklearn.tree import DecisionTreeClassifier
from sklearn.model_selection import train_test_split
from sklearn.metrics import accuracy_score, f1_score
try:
    from sklearn.metrics import silhouette_score
except ImportError:
    def silhouette_score(X, labels, **kwargs):
        return 0.0
import mlflow
import mlflow.sklearn

from database import (
    BASE_DIR,
    SessionLocal,
    StudentProfile,
    TrainingRun,
    profiles_to_engine_dataframe,
    save_student_prediction,
)

os.environ["MLFLOW_DISABLE_AGENT_HINT"] = "1"

FEATURE_COLS = [
    "cognitive_rating",
    "coding_technical_rating",
    "experiential_exposure",
    "communication_soft_skills",
    "self_learning_capability",
    "team_collaboration",
    "track_technical",
]


def run_retrain_pipeline(engine=None, force: bool = False) -> Dict[str, Any]:
    """
    End-to-end DB -> ML Retrain -> Update Results pipeline:
      1. Read all profiles from SQLite and compare new/untrained rows vs baseline.
      2. Retrain KMeans + RandomForestClassifier on the combined dataset & log to MLflow.
      3. Mark profiles as trained, save TrainingRun, refresh RecommendationEngine,
         and update StudentPrediction rows for user-submitted profiles.
    """
    with SessionLocal() as session:
        all_profiles = session.query(StudentProfile).all()
        if not all_profiles:
            return {"status": "skipped", "reason": "No student profiles found in database."}

        untrained_profiles = [p for p in all_profiles if not p.is_trained]
        new_count = len(untrained_profiles)
        total_count = len(all_profiles)
        baseline_count = total_count - new_count

        if new_count == 0 and not force:
            return {
                "status": "skipped",
                "reason": "No new untrained profiles to process. Pass force=True to retrain anyway.",
                "baseline_records": baseline_count,
                "new_records_count": 0,
                "total_records": total_count,
            }

        prev_run = session.query(TrainingRun).order_by(TrainingRun.id.desc()).first()
        prev_accuracy = prev_run.rf_accuracy if prev_run else None
        prev_f1 = prev_run.rf_f1 if prev_run else None

        df = profiles_to_engine_dataframe(all_profiles)
        user_ids = [p.student_id for p in all_profiles if p.is_user_submitted]

    # Step 2: Prepare features & train ML models
    X = df[FEATURE_COLS].fillna(df[FEATURE_COLS].median()).astype(float)

    scaler = StandardScaler()
    X_scaled = scaler.fit_transform(X)

    kmeans = KMeans(n_clusters=3, random_state=42, n_init=10)
    clusters = kmeans.fit_predict(X_scaled)
    sil = float(silhouette_score(X_scaled, clusters, sample_size=min(2000, len(X_scaled)), random_state=42))

    # Supervised classification on canonical_domain
    y_raw = df["canonical_domain"].fillna("Software & Web Development").astype(str)
    # Filter classes with at least 2 samples for stratified split
    counts = y_raw.value_counts()
    valid_classes = counts[counts >= 2].index
    mask = y_raw.isin(valid_classes)
    X_cls = X[mask]
    y_cls_raw = y_raw[mask]

    le = LabelEncoder()
    y_cls = le.fit_transform(y_cls_raw)

    X_train, X_test, y_train, y_test = train_test_split(
        X_cls, y_cls, test_size=0.20, random_state=42, stratify=y_cls
    )
    try:
        from sklearn.ensemble import RandomForestClassifier
        clf = RandomForestClassifier(n_estimators=100, max_depth=12, random_state=42)
        model_name = "RandomForestClassifier"
    except ImportError:
        clf = DecisionTreeClassifier(max_depth=12, random_state=42)
        model_name = "DecisionTreeClassifier"

    clf.fit(X_train, y_train)
    y_pred = clf.predict(X_test)

    acc = round(float(accuracy_score(y_test, y_pred)), 4)
    f1 = round(float(f1_score(y_test, y_pred, average="weighted", zero_division=0)), 4)
    sil_round = round(sil, 4)

    # Log to MLflow (mlflow.db)
    mlflow_run_id: Optional[str] = None
    try:
        mlflow_db_path = os.path.join(BASE_DIR, "mlflow.db")
        mlflow.set_tracking_uri(f"sqlite:///{mlflow_db_path}")
        mlflow.set_experiment("EduPathAI_Continuous_Retrain")
        with mlflow.start_run(run_name=f"Retrain_{datetime.datetime.utcnow().strftime('%Y%m%d_%H%M%S')}") as run:
            mlflow.log_params({
                "classifier": model_name,
                "max_depth": 12,
                "n_clusters": 3,
                "baseline_records": baseline_count,
                "new_records_count": new_count,
                "total_records": total_count,
            })
            mlflow.log_metrics({
                "rf_accuracy": acc,
                "rf_f1_weighted": f1,
                "kmeans_silhouette": sil_round,
            })
            mlflow.sklearn.log_model(clf, name="classifier_model", serialization_format="pickle")
            mlflow_run_id = run.info.run_id
    except Exception as exc:
        print(f"[ML Retrain] MLflow logging warning: {exc}")

    # Step 3: Mark all profiles as trained & record TrainingRun
    with SessionLocal() as session:
        session.query(StudentProfile).filter(StudentProfile.is_trained == False).update(
            {StudentProfile.is_trained: True, StudentProfile.updated_at: datetime.datetime.utcnow()},
            synchronize_session=False,
        )
        run_record = TrainingRun(
            mlflow_run_id=mlflow_run_id,
            baseline_records=baseline_count,
            new_records_count=new_count,
            total_records=total_count,
            rf_accuracy=acc,
            rf_f1=f1,
            silhouette_score=sil_round,
            status="completed",
            notes=f"Retrained on {total_count} profiles ({new_count} new).",
        )
        session.add(run_record)
        session.commit()
        session.refresh(run_record)
        run_id = run_record.id

    # Step 4: Refresh live RecommendationEngine & update StudentPredictions
    if engine is not None:
        # Preserve master skills from jobs/courses + all DB students
        engine.students_df = df.copy()
        all_skills = set(engine.master_skills)
        for col in ("Technical_Skills", "Soft_Skills"):
            if col in engine.students_df.columns:
                for row in engine.students_df[col].dropna():
                    all_skills.update([s.strip() for s in str(row).split(",") if s.strip()])
        engine.master_skills = sorted(list(all_skills))
        engine.build_vectors()
        engine.perform_clustering()

    # Predict domain & top job for all user-submitted profiles and persist to student_predictions
    df["__cluster_id"] = clusters
    user_df = df[df["Student_ID"].isin(user_ids)]
    updated_predictions = []

    cluster_names = {
        0: "High Engagement & Outstanding Performance",
        1: "Moderate Engagement & Steady Progress",
        2: "Low Engagement & Critical Academic Support Needed",
    }

    for _, row in user_df.iterrows():
        sid = str(row["Student_ID"])
        feat_row = pd.DataFrame([row[FEATURE_COLS].astype(float)])
        pred_idx = int(clf.predict(feat_row)[0])
        pred_domain = str(le.inverse_transform([pred_idx])[0])
        cid = int(row["__cluster_id"])
        cname = engine.get_student_cluster_name(sid) if engine is not None else cluster_names.get(cid, "Standard Learner")

        top_job_id, top_job_title, top_match_score = None, None, None
        if engine is not None:
            try:
                matches = engine.match_jobs(sid, top_n=1, country_filter="All")
                if matches:
                    top_job_id = str(matches[0].get("Job_ID", ""))
                    top_job_title = str(matches[0].get("Job_Title", ""))
                    top_match_score = float(matches[0].get("Match_Score", 0.0))
            except Exception:
                pass

        save_student_prediction(
            student_id=sid,
            cluster_id=cid,
            cluster_name=cname,
            predicted_domain=pred_domain,
            top_job_id=top_job_id,
            top_job_title=top_job_title,
            top_match_score=top_match_score,
            model_run_id=run_id,
        )
        updated_predictions.append({
            "student_id": sid,
            "predicted_domain": pred_domain,
            "cluster_name": cname,
            "top_job_title": top_job_title,
            "top_match_score": top_match_score,
        })

    return {
        "status": "completed",
        "training_run_id": run_id,
        "mlflow_run_id": mlflow_run_id,
        "comparison": {
            "baseline_records": baseline_count,
            "new_records_incorporated": new_count,
            "total_records": total_count,
            "previous_accuracy": prev_accuracy,
            "new_accuracy": acc,
            "accuracy_delta": round(acc - prev_accuracy, 4) if prev_accuracy is not None else None,
            "previous_f1": prev_f1,
            "new_f1": f1,
            "silhouette_score": sil_round,
        },
        "updated_predictions_count": len(updated_predictions),
        "updated_predictions": updated_predictions,
    }
