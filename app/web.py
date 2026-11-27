"""Общее для всех маршрутов: шаблоны и ответы для HTMX."""
from fastapi.responses import Response
from fastapi.templating import Jinja2Templates

from app.config import BASE_DIR
from app.http import static_version


templates = Jinja2Templates(directory=BASE_DIR / "templates")
templates.env.globals["static_version"] = static_version


def htmx_redirect(url: str) -> Response:
    """HTMX сам перейдёт на страницу, увидев заголовок HX-Redirect."""
    return Response(status_code=204, headers={"HX-Redirect": url})
