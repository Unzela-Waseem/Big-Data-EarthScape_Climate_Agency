"""
EarthScape Climate Agency — ML Model Loader
Loads the ensemble models and metadata ONCE at import time.
"""

import os
import json
import pickle
import warnings

# Suppress sklearn version mismatch warnings from the pickle
warnings.filterwarnings("ignore")

# ---------------------------------------------------------------------------
# Paths (relative to this file's directory)
# ---------------------------------------------------------------------------
_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_PKL_PATH = os.path.join(_BASE_DIR, "model", "direct_models.pkl")
_META_PATH = os.path.join(_BASE_DIR, "model", "metadata.json")

# ---------------------------------------------------------------------------
# Public state — importers read these directly
# ---------------------------------------------------------------------------
MODEL_READY = False          # True when pickle loaded successfully
MODELS = {}                  # {h: {"Ridge": m, "RF": m, "GB": m}}
COLS = []                    # feature column names
PARAMS = {}                  # training hyper-params (informational)
HALFLIFE = None
HALF = {}                    # {h: half-width for prediction interval}
TRAINED_UNTIL = None         # last training date string
HS = []                      # list of horizons [1..12]

METADATA = {}                # contents of metadata.json
META_READY = False

# Feature set C_B+ENSO (canonical order)
FEATURE_COLS = [
    "dev_lag1", "dev_lag2", "dev_lag3", "dev_lag6", "dev_lag12",
    "dev_roll3", "dev_roll6", "vol12",
    "oni_l3", "oni_l4", "oni_l6", "oni_chg",
]

# ---------------------------------------------------------------------------
# Custom Unpickler to bridge sklearn version serialization
# ---------------------------------------------------------------------------
class StubCyHalfSquaredError:
    def __init__(self, *args, **kwargs):
        pass

class CompatibleUnpickler(pickle.Unpickler):
    def find_class(self, module, name):
        if name == "CyHalfSquaredError":
            return StubCyHalfSquaredError
        if module == "_loss":
            try:
                import sklearn._loss as sk_loss
                return getattr(sk_loss, name)
            except Exception:
                return StubCyHalfSquaredError
        return super().find_class(module, name)

def reload_models():
    """Reload the deployment pickle and metadata after an Admin retrain.

    The import-time load keeps normal requests fast.  Retraining calls this
    function only after the new files have been atomically written.
    """
    global MODELS, COLS, PARAMS, HALFLIFE, HALF, TRAINED_UNTIL, HS
    global MODEL_READY, METADATA, META_READY
    try:
        with open(_PKL_PATH, "rb") as fh:
            deployment = CompatibleUnpickler(fh).load()
        MODELS = deployment.get("models", {})
        COLS = deployment.get("cols", FEATURE_COLS)
        PARAMS = deployment.get("params", {})
        HALFLIFE = deployment.get("halflife", None)
        HALF = deployment.get("half", {})
        TRAINED_UNTIL = deployment.get("trained_until", None)
        HS = deployment.get("hs", list(range(1, 13)))
        MODEL_READY = True
        print("[model_loader] Pickle loaded — models ready for horizons", HS)
    except FileNotFoundError:
        MODEL_READY = False
        print("[model_loader] model/direct_models.pkl not found — predictions disabled.")
    except Exception as exc:  # noqa: BLE001
        MODEL_READY = False
        print(f"[model_loader] Error loading pickle: {exc}")

    try:
        with open(_META_PATH, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        METADATA = {
            "feature_set": raw.get("feature_set", "C_B+ENSO"),
            "target": raw.get("target", "temp_anomaly"),
            "horizons": raw.get("horizons", list(range(1, 13))),
            "champion": raw.get("champion", "Ensemble"),
            "metrics": raw.get("metrics", {}),
            "trained_until": raw.get("trained_until", TRAINED_UNTIL),
            "description": raw.get("description", ""),
        }
        META_READY = True
        print("[model_loader] metadata.json loaded.")
    except FileNotFoundError:
        META_READY = False
        print("[model_loader] model/metadata.json not found — metadata unavailable.")
    except Exception as exc:  # noqa: BLE001
        META_READY = False
        print(f"[model_loader] Error loading metadata: {exc}")


reload_models()
