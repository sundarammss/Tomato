from app.api import create_app
from app.core.config import APISettings

app = create_app(APISettings())
