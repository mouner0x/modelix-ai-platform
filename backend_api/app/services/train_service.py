import os
import time
import logging
import math
import pandas as pd
import joblib
import shap  # ✅ ADD ONLY THIS
from datetime import datetime, timezone
from fastapi import HTTPException
from motor.motor_asyncio import AsyncIOMotorDatabase
from typing import Dict, Any

from sklearn.model_selection import train_test_split
from sklearn.linear_model import LinearRegression
from sklearn.ensemble import RandomForestRegressor
from sklearn.svm import SVR
from sklearn.neural_network import MLPRegressor
from xgboost import XGBRegressor
from sklearn.metrics import mean_squared_error, mean_absolute_error, r2_score
from sklearn.compose import ColumnTransformer
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler, OneHotEncoder

MODELS_STORAGE_DIR = "models"
logger = logging.getLogger(__name__)

async def train_model_service(model_id: str, current_user: Dict[str, Any], db: AsyncIOMotorDatabase) -> dict:
    from bson import ObjectId
    user_id = current_user["_id"]
    if isinstance(user_id, str):
        try:
            user_id = ObjectId(user_id)
        except:
            pass
            
    try:
        obj_model_id = ObjectId(model_id)
    except:
        raise HTTPException(status_code=400, detail="Invalid model ID format")

    model_doc = await db.models.find_one({"_id": obj_model_id, "user_id": user_id})
    if not model_doc:
        raise HTTPException(status_code=404, detail="Model not found or you don't have access")
        
    if model_doc.get("status") != "selected":
        raise HTTPException(status_code=400, detail="Model is not in 'selected' status and cannot be trained")

    dataset_id = model_doc.get("dataset_id")
    dataset_doc = await db.datasets.find_one({"_id": dataset_id, "user_id": user_id})
    
    if not dataset_doc:
        raise HTTPException(status_code=404, detail="Associated dataset not found")

    file_path = dataset_doc.get("file_path")
    if not file_path or not os.path.exists(file_path):
        raise HTTPException(status_code=500, detail="Dataset file missing on disk")

    df = pd.read_csv(file_path)

    rows_before, cols_before = df.shape
    start_time = time.time()

    try:
        target_column = model_doc.get("target_column", dataset_doc.get("target_column"))

        df = df.dropna()

        X = df.drop(columns=[target_column])
        training_features = X.columns.tolist()
        y = df[target_column]

        numeric_columns = X.select_dtypes(include=["int64", "float64"]).columns.tolist()
        categorical_columns = X.select_dtypes(include=["object", "category", "bool"]).columns.tolist()

        preprocessor = ColumnTransformer(
            transformers=[
                ("num", StandardScaler(), numeric_columns),
                ("cat", OneHotEncoder(handle_unknown="ignore"), categorical_columns),
            ]
        )

        model_type = model_doc.get("model_type")

        if model_type == "random_forest":
            estimator = RandomForestRegressor(n_estimators=100, max_depth=20, n_jobs=-1, random_state=42)
        elif model_type == "linear_regression":
            estimator = LinearRegression(n_jobs=-1)
        elif model_type == "svm":
            estimator = SVR()
        elif model_type == "neural_network":
            estimator = MLPRegressor(hidden_layer_sizes=(100,50), max_iter=500, random_state=42)
        elif model_type == "xgboost":
            estimator = XGBRegressor(n_estimators=50, max_depth=6, n_jobs=-1, random_state=42)
        else:
            raise HTTPException(status_code=400, detail=f"Unsupported model type: {model_type}")

        X_train, X_test, y_train, y_test = train_test_split(X, y, test_size=0.2, random_state=42)

        # =========================
        # 🔥 SHAP (ADDED ONLY)
        # =========================
        try:
            background_sample = shap.sample(X_train, min(100, len(X_train)))
            os.makedirs(MODELS_STORAGE_DIR, exist_ok=True)
            background_path = f"{MODELS_STORAGE_DIR}/{model_id}_background.pkl"
            joblib.dump(background_sample, background_path)
        except Exception:
            background_path = None
        # =========================

        pipeline_prep = Pipeline([("preprocessor", preprocessor)])
        X_train_prep = pipeline_prep.fit_transform(X_train)
        X_test_prep = pipeline_prep.transform(X_test)

        import scipy
        if scipy.sparse.issparse(X_train_prep):
            X_train_dense = X_train_prep.toarray()
            X_test_dense = X_test_prep.toarray()
        else:
            X_train_dense = X_train_prep
            X_test_dense = X_test_prep

        feature_count = X_train_dense.shape[1]

        if feature_count > 200:
            from sklearn.feature_selection import SelectKBest, f_regression
            selector = SelectKBest(score_func=f_regression, k=200)
            X_train_dense = selector.fit_transform(X_train_dense, y_train)
            X_test_dense = selector.transform(X_test_dense)

            pipeline = Pipeline([
                ("preprocessor", preprocessor),
                ("selector", selector),
                ("model", estimator)
            ])
        else:
            pipeline = Pipeline([
                ("preprocessor", preprocessor),
                ("model", estimator)
            ])

        pipeline.named_steps["model"].fit(X_train_dense, y_train)
        predictions = pipeline.named_steps["model"].predict(X_test_dense)

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    mse = float(mean_squared_error(y_test, predictions))
    mae = float(mean_absolute_error(y_test, predictions))
    r2 = float(r2_score(y_test, predictions))

    os.makedirs(MODELS_STORAGE_DIR, exist_ok=True)
    model_file_path = f"models/{model_id}.pkl"
    joblib.dump(pipeline, model_file_path)

    await db.models.update_one(
        {"_id": obj_model_id},
        {
            "$set": {
                "training_features": training_features,
                "status": "trained",
                "user_id": user_id,
                "metrics": {
                    "r2_score": r2,
                    "mae": mae,
                    "mse": mse
                },
                "model_path": model_file_path,
                "background_path": background_path,  # ✅ ADD ONLY
                "trained_at": datetime.now(timezone.utc)
            }
        }
    )

    return {
        "mse": mse,
        "mae": mae,
        "r2_score": r2,
        "status": "trained"
    }

    from app.utils.json_sanitizer import sanitize_for_json
    response = sanitize_for_json(response)
    
    return response