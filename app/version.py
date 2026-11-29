from importlib.metadata import PackageNotFoundError, version as dist_version
from pathlib import Path
import tomllib

PYPROJECT_PATH = Path(__file__).resolve().parent.parent / "pyproject.toml"


def load_app_version(pyproject_path: Path = PYPROJECT_PATH) -> str:
    """Read the backend version from pyproject.toml, falling back to installed package metadata."""
    try:
        with pyproject_path.open("rb") as f:
            return str(tomllib.load(f)["project"]["version"])
    except (FileNotFoundError, KeyError, tomllib.TOMLDecodeError):
        try:
            return dist_version("carvet-backend")
        except PackageNotFoundError:
            return "0.0.0"


APP_VERSION = load_app_version()
