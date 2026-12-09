"""Compatibility entry point for the reviewed-data NB/SVM training workflow.

Training requires an explicit CSV path and --confirm-human-reviewed. It does
not overwrite the existing legacy Logistic Regression artifact by default.
"""

from sentiment_models import main


if __name__ == "__main__":
    raise SystemExit(main())
