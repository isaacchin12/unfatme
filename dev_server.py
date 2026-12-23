"""Launch the Mini App API locally with disposable user data."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory

from dotenv import load_dotenv
from starlette.middleware.trustedhost import TrustedHostMiddleware
import uvicorn


def main() -> None:
    load_dotenv()
    try:
        user_id = int(os.environ.get("WEBAPP_DEV_USER", "1"))
        if user_id <= 0:
            raise ValueError
    except ValueError:
        raise SystemExit("WEBAPP_DEV_USER must be a positive Telegram user ID") from None

    with TemporaryDirectory(prefix="unfatme-dev-") as directory:
        os.environ["CALORIE_DB_PATH"] = str(Path(directory) / "calories.db")
        os.environ["MEAL_IMAGE_ROOT"] = str(Path(directory) / "meal_images")
        os.environ["DISABLE_BOT_POLLING"] = "1"
        os.environ["FOOD_REFERENCE_DB_PATH"] = str(Path(__file__).with_name("food_reference.db"))
        os.environ["OWNER_USER_ID"] = ""
        os.environ["ADMIN_TOKEN"] = ""

        from api import app

        app.state.local_dev_user = user_id
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
        uvicorn.run(app, host="127.0.0.1", port=8000, proxy_headers=False)


if __name__ == "__main__":
    main()
